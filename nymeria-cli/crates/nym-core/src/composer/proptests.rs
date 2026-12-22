//! Property tests: grapheme safety and undo over random editing, the whole
//! composer driven the way the app drives it (large pastes included), the
//! full text against a model of what was typed and pasted, the cleaning
//! rule against a model, the layout's guarantees over random text, widths
//! and scroll positions, and Up and Down moving on every press.

use proptest::collection::vec;
use proptest::prelude::*;
use unicode_segmentation::UnicodeSegmentation;

use super::*;
use crate::row::Row;

/// Characters the composer may hold, chosen to form tricky clusters when
/// combined at random: combining marks, ZWJ and ZWNJ, emoji and their
/// variation selector, regional indicator halves, CJK, Hangul jamo (L, V,
/// T), a Prepend character, a spacing mark, a Devanagari conjunct with its
/// virama, a direction mark, punctuation, line feeds and tabs.
const HELD: &[char] = &[
    'a', 'z', '_', '.', ' ', '\n', 'e', '@', '/', '\\', '\u{301}', '\u{308}', '\u{200D}',
    '\u{200C}', '\u{200E}', '👨', '👩', '👧', '❤', '\u{FE0F}', '🇦', '🇨', '日', '本', '\u{1100}',
    '\u{1161}', '\u{11A8}', '\u{600}', '\u{903}', '\u{915}', '\u{94D}', '\u{937}',
];

/// Characters that must never reach the buffer, one or more of each kind,
/// plus the ASCII that turns an ESC into a sequence.
const RAW: &[char] = &[
    '\u{1b}',
    '[',
    '3',
    ';',
    'm',
    ']',
    '\u{7}',
    '\r',
    '\u{0}',
    '\u{7f}',
    '\u{85}',
    '\u{9b}',
    '\u{9c}',
    '\u{9d}',
    '\u{202E}',
    '\u{2067}',
    '\u{200B}',
    '\u{FEFF}',
    '\u{E0041}',
    '\u{2028}',
    '\u{2029}',
    '\u{AD}',
    '\u{61C}',
    '\u{FDD0}',
];

/// What the composer must never hold, written out from the cleaning rule's
/// documentation rather than from `clean` or `text::is_unsafe_char`.
fn forbidden(c: char) -> bool {
    (c.is_control() && !matches!(c, '\n' | '\t'))
        || matches!(
            c,
            '\u{AD}'
                | '\u{61C}'
                | '\u{200B}'
                | '\u{2028}'
                | '\u{2029}'
                | '\u{202A}'..='\u{202E}'
                | '\u{2060}'..='\u{2064}'
                | '\u{2066}'..='\u{2069}'
                | '\u{FEFF}'
                | '\u{FFF9}'..='\u{FFFB}'
                | '\u{E0000}'..='\u{E007F}'
                | '\u{FDD0}'..='\u{FDEF}'
        )
}

fn held_char(tabs: bool) -> BoxedStrategy<char> {
    let mut chars = HELD.to_vec();
    if tabs {
        chars.push('\t');
    }
    proptest::sample::select(chars).boxed()
}

fn held_text(tabs: bool, max: usize) -> impl Strategy<Value = String> {
    vec(held_char(tabs), 0..max).prop_map(|chars| chars.into_iter().collect())
}

/// Input as it may arrive: held characters, forbidden ones and escape
/// sequence material, about one in four raw.
fn raw_char() -> BoxedStrategy<char> {
    prop_oneof![
        3 => held_char(true),
        1 => proptest::sample::select(RAW),
    ]
    .boxed()
}

fn raw_text(max: usize) -> impl Strategy<Value = String> {
    vec(raw_char(), 0..max).prop_map(|chars| chars.into_iter().collect())
}

/// A paste past one threshold or the other, with raw text around a plain
/// middle, so its edges can be combining marks, joiners or escapes.
fn large_paste() -> impl Strategy<Value = String> {
    (raw_text(4), any::<bool>(), raw_text(4)).prop_map(|(head, by_lines, tail)| {
        let middle = if by_lines {
            "l\n".repeat(PASTE_MAX_LINES + 1)
        } else {
            "c".repeat(PASTE_MAX_CHARS + 1)
        };
        format!("{head}{middle}{tail}")
    })
}

/// Every action, so the walk, search and menu paths are reached.
fn any_action() -> impl Strategy<Value = Action> {
    prop_oneof![
        4 => raw_char().prop_map(Action::Insert),
        1 => raw_text(8).prop_map(Action::Paste),
        1 => large_paste().prop_map(Action::Paste),
        3 => proptest::sample::select(vec![
            Action::None,
            Action::Newline,
            Action::Enter,
            Action::Left,
            Action::Right,
            Action::WordLeft,
            Action::WordRight,
            Action::LineStart,
            Action::LineEnd,
            Action::BufferStart,
            Action::BufferEnd,
            Action::Up,
            Action::Down,
            Action::HistoryOlder,
            Action::HistoryNewer,
            Action::HistoryOldest,
            Action::HistoryDraft,
            Action::Backspace,
            Action::Delete,
            Action::DeleteOrExit,
            Action::KillLineEnd,
            Action::KillLineStart,
            Action::KillBigWordBack,
            Action::KillWordBack,
            Action::KillWordForward,
            Action::Yank,
            Action::YankPop,
            Action::Transpose,
            Action::CaseWord(WordCase::Upper),
            Action::CaseWord(WordCase::Lower),
            Action::CaseWord(WordCase::Capital),
            Action::Undo,
            Action::Redo,
            Action::Interrupt,
            Action::Escape,
            Action::Abort,
            Action::Complete,
            Action::CompletePrev,
            Action::SearchBackward,
            Action::SearchForward,
            Action::Redraw,
            Action::OpenEditor,
        ]),
    ]
}

/// One thing the app does to the composer.
#[derive(Clone, Debug)]
enum Step {
    Act(Action),
    SetText(String),
    Load(String),
    /// A form opens and closes: the draft goes aside, takes what was still
    /// typed for it, and comes back.
    PutAside(String),
    Restore(Vec<String>),
    /// Candidates for the `@path` token under the caret, if any.
    Show(Vec<String>),
    /// Finishes the latest submit (or, with none pending, the current text).
    Finish(bool),
    Busy(bool),
    Width(usize),
    Secret(bool),
}

fn step() -> impl Strategy<Value = Step> {
    prop_oneof![
        12 => any_action().prop_map(Step::Act),
        1 => raw_text(6).prop_map(Step::SetText),
        1 => raw_text(6).prop_map(Step::Load),
        1 => raw_text(4).prop_map(Step::PutAside),
        1 => vec(raw_text(5), 0..3).prop_map(Step::Restore),
        1 => vec(raw_text(5), 0..4).prop_map(Step::Show),
        1 => any::<bool>().prop_map(Step::Finish),
        1 => any::<bool>().prop_map(Step::Busy),
        1 => (0usize..10).prop_map(Step::Width),
        1 => any::<bool>().prop_map(Step::Secret),
    ]
}

/// An edit the content model follows: one that adds, removes or moves
/// text. Characters are ones that are each a cluster of their own.
#[derive(Clone, Debug)]
enum Edit {
    Act(Action),
    Paste(String),
}

/// A typed character, or with `lines` a line feed too.
fn plain_char(lines: bool) -> impl Strategy<Value = char> {
    let mut chars = vec!['a', 'b', 'x', ' ', '.'];
    if lines {
        chars.push('\n');
    }
    proptest::sample::select(chars)
}

fn edit() -> impl Strategy<Value = Edit> {
    prop_oneof![
        4 => plain_char(false).prop_map(|c| Edit::Act(Action::Insert(c))),
        1 => Just(Edit::Act(Action::Newline)),
        1 => vec(plain_char(true), 0..8).prop_map(|chars| Edit::Paste(chars.into_iter().collect())),
        1 => (any::<bool>(), vec(plain_char(true), 0..4)).prop_map(|(by_lines, tail)| {
            let middle = if by_lines {
                "ab\n".repeat(PASTE_MAX_LINES + 1)
            } else {
                "xa".repeat(PASTE_MAX_CHARS / 2 + 1)
            };
            Edit::Paste(format!("{middle}{}", tail.into_iter().collect::<String>()))
        }),
        3 => proptest::sample::select(vec![
            Action::Left,
            Action::Right,
            Action::Backspace,
            Action::Delete,
            Action::BufferStart,
            Action::BufferEnd,
            Action::Transpose,
            Action::CaseWord(WordCase::Upper),
            Action::CaseWord(WordCase::Lower),
            Action::CaseWord(WordCase::Capital),
        ])
        .prop_map(Edit::Act),
    ]
}

/// The draft as the user reads it, in pieces: one per press of Left,
/// Right, Backspace or Delete (a character, or a large paste whole), and
/// the caret between them.
#[derive(Debug, Default)]
struct Draft {
    pieces: Vec<String>,
    caret: usize,
}

impl Draft {
    fn apply(&mut self, edit: &Edit) {
        match edit {
            Edit::Paste(text)
                if text.chars().count() > PASTE_MAX_CHARS
                    || text.lines().count() > PASTE_MAX_LINES =>
            {
                self.insert(text.clone());
            }
            Edit::Paste(text) => text.chars().for_each(|c| self.insert(c.to_string())),
            Edit::Act(Action::Insert(c)) => self.insert(c.to_string()),
            Edit::Act(Action::Newline) => self.insert("\n".to_owned()),
            Edit::Act(Action::Left) => self.caret = self.caret.saturating_sub(1),
            Edit::Act(Action::Right) => self.caret = (self.caret + 1).min(self.pieces.len()),
            Edit::Act(Action::Backspace) if self.caret > 0 => {
                self.caret -= 1;
                self.pieces.remove(self.caret);
            }
            Edit::Act(Action::Delete) if self.caret < self.pieces.len() => {
                self.pieces.remove(self.caret);
            }
            Edit::Act(Action::BufferStart) => self.caret = 0,
            Edit::Act(Action::BufferEnd) => self.caret = self.pieces.len(),
            Edit::Act(Action::Transpose) => self.transpose(),
            Edit::Act(Action::CaseWord(case)) => self.case_word(*case),
            Edit::Act(_) => {}
        }
    }

    fn transpose(&mut self) {
        let at_line_end = self
            .pieces
            .get(self.caret)
            .is_none_or(|piece| piece == "\n");
        let second = self.caret - usize::from(at_line_end && self.caret > 0);
        if second > 0 {
            self.pieces.swap(second - 1, second);
            self.caret = second + 1;
        }
    }

    /// Over the white space, then one run of letters, one of full stops, or
    /// one large paste, which keeps its case.
    fn case_word(&mut self, case: WordCase) {
        let kind = |piece: &str| match piece {
            " " | "\n" => 0,
            "." => 1,
            piece if piece.len() == 1 => 2,
            _ => 3,
        };
        while self
            .pieces
            .get(self.caret)
            .is_some_and(|piece| kind(piece) == 0)
        {
            self.caret += 1;
        }
        let Some(run) = self.pieces.get(self.caret).map(|piece| kind(piece)) else {
            return;
        };
        let start = self.caret;
        while let Some(piece) = self
            .pieces
            .get_mut(self.caret)
            .filter(|piece| kind(piece) == run)
        {
            self.caret += 1;
            if run == 3 {
                break;
            }
            let upper =
                case == WordCase::Upper || (case == WordCase::Capital && self.caret == start + 1);
            *piece = if upper {
                piece.to_uppercase()
            } else {
                piece.to_lowercase()
            };
        }
    }

    fn insert(&mut self, piece: String) {
        self.pieces.insert(self.caret, piece);
        self.caret += 1;
    }

    fn text(&self) -> String {
        self.pieces.concat()
    }

    fn caret_byte(&self) -> usize {
        self.pieces[..self.caret].iter().map(String::len).sum()
    }
}

/// Input for the cleaning model: text with no line break or escape
/// introducer, a whole escape sequence, or a line break.
#[derive(Clone, Debug)]
enum Piece {
    Text(String),
    Sequence(String),
    Break(&'static str),
}

fn piece() -> impl Strategy<Value = Piece> {
    let text_char = prop_oneof![
        held_char(true),
        proptest::sample::select(vec![
            '[',
            ']',
            'm',
            '\u{0}',
            '\u{7f}',
            '\u{85}',
            '\u{9c}',
            '\u{202E}',
            '\u{2067}',
            '\u{200B}',
            '\u{FEFF}',
            '\u{E0041}',
            '\u{AD}',
            '\u{61C}',
        ]),
    ];
    let params = "[0-9;?]{0,6}";
    let payload = "[a-z0-9;:/.=]{0,8}";
    let terminator = proptest::sample::select(vec!["\u{7}", "\u{1b}\\", "\u{9c}"]);
    let sequence = prop_oneof![
        (params, "[mAHJK~]").prop_map(|(p, f)| format!("\u{1b}[{p}{f}")),
        (params, "[mAHJK~]").prop_map(|(p, f)| format!("\u{9b}{p}{f}")),
        (
            proptest::sample::select(vec![']', 'P', '_', '^', 'X']),
            payload,
            terminator.clone()
        )
            .prop_map(|(kind, body, end)| format!("\u{1b}{kind}{body}{end}")),
        (
            proptest::sample::select(vec!['\u{9d}', '\u{90}', '\u{9e}', '\u{9f}', '\u{98}']),
            payload,
            terminator
        )
            .prop_map(|(kind, body, end)| format!("{kind}{body}{end}")),
        proptest::sample::select(vec![
            "\u{1b}7", "\u{1b}8", "\u{1b}=", "\u{1b}(B", "\u{1b}#8", "\u{1b}OA", "\u{1b}NB",
        ])
        .prop_map(str::to_owned),
    ];
    prop_oneof![
        3 => vec(text_char, 0..8).prop_map(|chars| Piece::Text(chars.into_iter().collect())),
        2 => sequence.prop_map(Piece::Sequence),
        1 => proptest::sample::select(vec!["\r\n", "\n", "\u{2028}", "\u{2029}"]).prop_map(Piece::Break),
    ]
}

/// Boundaries computed through the iterator API, independently of the
/// cursor API the buffer uses.
fn on_grapheme_boundary(text: &str, pos: usize) -> bool {
    pos == text.len() || text.grapheme_indices(true).any(|(i, _)| i == pos)
}

/// The byte offset of the `n`th grapheme boundary (clamped to the end).
fn nth_boundary(text: &str, n: usize) -> usize {
    text.grapheme_indices(true)
        .map(|(i, _)| i)
        .nth(n)
        .unwrap_or(text.len())
}

/// Rows joined the way the terminal would join them for copy: no break
/// after a soft-wrapped row, a line feed after any other.
fn joined(rows: &[Row]) -> String {
    let mut out = String::new();
    for (i, row) in rows.iter().enumerate() {
        out.push_str(&row.text());
        if !row.soft_wrap && i + 1 < rows.len() {
            out.push('\n');
        }
    }
    out
}

/// Rows fit the width, except a row whose only cluster with any width is
/// wider than the caret leaves room for (see [`layout`]).
fn fits(row: &Row, width: usize) -> bool {
    let text = row.text();
    let visible = text
        .graphemes(true)
        .filter(|g| crate::text::width(g) > 0)
        .count();
    row.width() <= width || visible == 1
}

/// The checks every composer state must pass. The caret is on a cluster
/// boundary of the buffer's own text and of the drawn text; in the full
/// text it may sit next to a paste that starts with a combining mark, so
/// there it is only a char boundary.
fn check_state(
    composer: &Composer,
    ctx: &Context,
    after: &dyn std::fmt::Debug,
) -> Result<(), TestCaseError> {
    let text = composer.text();
    let caret = composer.caret();
    prop_assert!(caret <= text.len() && text.is_char_boundary(caret));
    let (own, own_caret) = (composer.buffer.text(), composer.buffer.caret());
    prop_assert!(
        on_grapheme_boundary(own, own_caret),
        "caret {own_caret} inside a cluster of {own:?} after {after:?}"
    );
    prop_assert!(
        !text.chars().any(forbidden),
        "forbidden character in {text:?} after {after:?}"
    );
    let request = composer.layout_request(ctx);
    prop_assert!(
        !request.text.contains(paste::MARK),
        "a mark with no paste behind it after {after:?}"
    );
    prop_assert!(
        on_grapheme_boundary(request.text, request.caret),
        "drawn caret {} inside a cluster of {:?} after {after:?}",
        request.caret,
        request.text
    );
    let mut probe = composer.clone();
    if probe.buffer.undo() {
        prop_assert!(probe.buffer.redo());
        prop_assert_eq!(probe.text(), text, "undo then redo changed the text");
        prop_assert_eq!(probe.caret(), caret, "undo then redo moved the caret");
    }
    // What is drawn about Down is what Down does. During a search it is
    // never promised.
    let recalls = composer.clone().apply(Action::Down, ctx) == Outcome::RecallQueued;
    prop_assert_eq!(
        composer.down_recalls(ctx),
        recalls && composer.search_status().is_none(),
        "Down after {:?}",
        after
    );
    for mask in [false, true] {
        let lay = layout(&LayoutRequest {
            max_rows: 3,
            mask: mask || ctx.secret,
            ..composer.layout_request(ctx)
        });
        prop_assert!(lay.caret.0 < lay.rows.len(), "caret row outside the rows");
    }
    // Labels wrap like text: every row fits, and the rows rejoin to what is
    // drawn.
    let lay = layout(&LayoutRequest {
        max_rows: usize::MAX,
        mask: false,
        ghost: None,
        ..composer.layout_request(ctx)
    });
    let width = if ctx.width == 0 {
        usize::MAX
    } else {
        ctx.width.max(3)
    };
    for row in &lay.rows {
        prop_assert!(fits(row, width), "row {:?} wider than {width}", row.text());
    }
    // A tab is drawn as spaces, so only text without one rejoins exactly.
    if !request.text.contains('\t') {
        prop_assert_eq!(joined(&lay.rows), request.text, "rows do not rejoin");
    }
    Ok(())
}

proptest! {
    // Persisted failures would land in a directory beside the crate root,
    // outside this module; failing inputs worth keeping become unit tests.
    // Case counts follow PROPTEST_CASES (default 256).
    #![proptest_config(ProptestConfig {
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    #[test]
    fn editing_keeps_the_caret_on_a_boundary_and_undo_exact(
        actions in vec(any_action(), 0..60),
        width in 0usize..12,
    ) {
        let ctx = Context { width, ..Context::default() };
        let mut composer = Composer::default();
        for action in actions {
            composer.apply(action.clone(), &ctx);
            check_state(&composer, &ctx, &action)?;
        }
        while composer.buffer.undo() {}
        prop_assert_eq!(composer.text(), "");
        prop_assert_eq!(composer.caret(), 0);
    }

    #[test]
    fn the_whole_composer_keeps_its_invariants_however_the_app_drives_it(
        lines in vec(raw_text(10), 0..6),
        steps in vec(step(), 0..60),
    ) {
        let mut composer = Composer::new(History::new(lines));
        let mut ctx = Context::default();
        let mut submitted: Option<String> = None;
        for step in steps {
            let walking = composer.browsing_history();
            let searching = composer.search_status().is_some();
            let ring = format!("{:?}", composer.kills);
            match step.clone() {
                Step::Act(action) => {
                    if let Outcome::Submit(text) = composer.apply(action, &ctx) {
                        submitted = Some(text);
                    }
                    if ctx.secret {
                        prop_assert!(walking || !composer.browsing_history(), "a secret walked");
                        prop_assert!(searching || composer.search_status().is_none(), "a secret searched");
                        prop_assert_eq!(format!("{:?}", composer.kills), ring, "a secret reached the ring");
                    }
                }
                Step::SetText(text) => {
                    composer.set_text(&text);
                    prop_assert_eq!(composer.text(), clean(&text));
                    prop_assert!(!composer.browsing_history() && composer.search_status().is_none());
                    prop_assert!(composer.completion_menu().is_none());
                }
                Step::Load(text) => {
                    composer.load(&text);
                    prop_assert_eq!(composer.text(), clean(&text));
                    prop_assert!(!composer.clone().buffer.undo(), "a load left something to undo");
                    prop_assert!(!composer.browsing_history() && composer.search_status().is_none());
                    prop_assert!(composer.completion_menu().is_none());
                }
                Step::PutAside(typed) => {
                    let mut draft = composer.draft();
                    if !walking && !searching {
                        prop_assert_eq!(&draft.text, composer.text());
                        prop_assert_eq!(draft.caret, composer.caret());
                    }
                    let (before, caret) = (draft.text.clone(), draft.caret);
                    composer.load("step");
                    draft.insert(&typed);
                    composer.take_back(&draft);
                    let (head, tail) = before.split_at(caret);
                    let typed = clean(&typed);
                    prop_assert_eq!(composer.text(), format!("{head}{typed}{tail}"));
                    // After what was typed, or after the cluster that text
                    // is part of now.
                    prop_assert!(composer.caret() >= caret + typed.len());
                    prop_assert!(!composer.clone().buffer.undo(), "taking back left something to undo");
                }
                Step::Restore(texts) => {
                    let before = composer.text().to_owned();
                    if composer.restore(&texts) > 0 {
                        prop_assert!(!composer.browsing_history() && composer.search_status().is_none());
                        prop_assert_eq!(composer.caret(), composer.text().len());
                    } else {
                        prop_assert_eq!(composer.text(), before);
                    }
                }
                Step::Show(candidates) => {
                    if let Some(target) = completion::target(composer.text(), composer.caret()) {
                        composer.show_completions(&target.prefix, candidates);
                    }
                }
                Step::Finish(remember) => {
                    let text = submitted.take().unwrap_or_else(|| composer.text().to_owned());
                    let held = composer.text() == text;
                    composer.finish_submit(&text, remember);
                    if held {
                        prop_assert_eq!(composer.text(), "");
                        prop_assert!(!composer.browsing_history());
                    }
                }
                Step::Busy(busy) => ctx.busy = busy,
                Step::Width(width) => ctx.width = width,
                Step::Secret(secret) => ctx.secret = secret,
            }
            if ctx.secret {
                let request = composer.layout_request(&ctx);
                prop_assert!(request.mask && request.ghost.is_none());
            }
            check_state(&composer, &ctx, &step)?;
        }
    }

    #[test]
    fn the_full_text_is_what_was_typed_and_pasted_where_it_was_put(
        edits in vec(edit(), 0..40),
        width in 0usize..12,
    ) {
        let ctx = Context { width, ..Context::default() };
        let mut composer = Composer::default();
        let mut draft = Draft::default();
        for edit in &edits {
            let action = match edit {
                Edit::Act(action) => action.clone(),
                Edit::Paste(text) => Action::Paste(text.clone()),
            };
            composer.apply(action, &ctx);
            draft.apply(edit);
            prop_assert_eq!(composer.text(), draft.text(), "after {:?}", edit);
            prop_assert_eq!(composer.caret(), draft.caret_byte(), "after {:?}", edit);
        }
    }

    #[test]
    fn up_and_down_move_on_every_press_while_a_row_is_left(
        actions in vec(any_action(), 0..40),
        width in 3usize..16,
        up in any::<bool>(),
    ) {
        let ctx = Context { width, ..Context::default() };
        let mut composer = Composer::default();
        for action in actions {
            composer.apply(action, &ctx);
        }
        // Back to plain editing: Escape ends a search, Enter's submit is
        // left unfinished.
        composer.apply(Action::Escape, &ctx);
        let lay = layout(&LayoutRequest {
            max_rows: usize::MAX,
            ..composer.layout_request(&ctx)
        });
        let row = lay.caret.0;
        let before = composer.caret();
        composer.apply(if up { Action::Up } else { Action::Down }, &ctx);
        let after = composer.caret();
        if up && row > 0 {
            prop_assert!(after < before, "Up from row {row} stayed at {before}");
        }
        if !up && row + 1 < lay.total_rows {
            prop_assert!(after > before, "Down from row {row} stayed at {before}");
        }
    }

    #[test]
    fn cleaning_drops_whole_sequences_and_forbidden_characters_only(
        pieces in vec(piece(), 0..12),
    ) {
        let mut input = String::new();
        let mut expected = String::new();
        for piece in &pieces {
            match piece {
                Piece::Text(text) => {
                    input.push_str(text);
                    expected.extend(text.chars().filter(|&c| !forbidden(c)));
                }
                Piece::Sequence(sequence) => input.push_str(sequence),
                Piece::Break(spelling) => {
                    input.push_str(spelling);
                    expected.push('\n');
                }
            }
        }
        prop_assert_eq!(clean(&input), expected, "from {:?}", input);
    }

    #[test]
    fn layout_rows_fit_hold_the_caret_and_rejoin_to_the_text(
        text in held_text(false, 60),
        caret_at in 0usize..61,
        width in 3usize..24,
        max_rows in 1usize..8,
        top in 0usize..30,
    ) {
        let caret = nth_boundary(&text, caret_at);
        let full = layout(&LayoutRequest {
            max_rows: usize::MAX,
            ..LayoutRequest::new(&text, caret, width)
        });
        prop_assert_eq!(joined(&full.rows), text.clone(), "rows do not rejoin to the text");
        prop_assert_eq!(full.rows.len(), full.total_rows);

        let view = layout(&LayoutRequest {
            max_rows,
            top,
            ..LayoutRequest::new(&text, caret, width)
        });
        prop_assert!(!view.rows.is_empty() && view.rows.len() <= max_rows);
        for row in &view.rows {
            prop_assert!(fits(row, width), "row {:?} wider than {width}", row.text());
        }
        prop_assert!(view.caret.0 < view.rows.len(), "caret row outside the rows");
        prop_assert!(view.caret.1 < width, "caret column at or past the edge");
        prop_assert!(view.caret.1 <= view.rows[view.caret.0].width());
        prop_assert_eq!(
            &full.rows[view.top..view.top + view.rows.len()],
            &view.rows[..],
            "the view is not a window onto the full rows"
        );
        prop_assert_eq!(
            (view.top + view.caret.0, view.caret.1),
            full.caret,
            "scrolling moved the caret's cell"
        );
    }

    #[test]
    fn tabs_and_ghosts_never_overflow_or_reach_a_span(
        text in held_text(true, 40),
        ghost in held_text(false, 30),
        width in 0usize..20,
    ) {
        let ghost: String = ghost.chars().filter(|c| *c != '\n').collect();
        let lay = layout(&LayoutRequest {
            ghost: Some(&ghost),
            max_rows: usize::MAX,
            ..LayoutRequest::new(&text, text.len(), width)
        });
        let width = width.max(3);
        for row in &lay.rows {
            prop_assert!(fits(row, width), "row {:?} wider than {width}", row.text());
            for span in &row.spans {
                prop_assert!(!span.text.contains(['\n', '\t']));
            }
        }
        prop_assert!(lay.caret.1 < width);
    }

    #[test]
    fn a_masked_layout_shows_bullets_and_at_most_the_last_four_graphemes(
        // No tabs: a revealed tab is drawn as spaces, which the model below
        // does not reproduce. Masked tabs are covered by the width property.
        text in held_text(false, 40),
        ghost in held_text(false, 10),
        width in 3usize..20,
    ) {
        let ghost: String = ghost.chars().filter(|c| *c != '\n').collect();
        let lay = layout(&LayoutRequest {
            mask: true,
            ghost: Some(&ghost),
            max_rows: usize::MAX,
            ..LayoutRequest::new(&text, text.len(), width)
        });
        // The expected screen, built from graphemes directly. The ghost is
        // never drawn next to a masked value.
        let graphemes: Vec<&str> = text.graphemes(true).collect();
        let last_line_start = graphemes.iter().rposition(|g| *g == "\n").map_or(0, |i| i + 1);
        let reveal_from = if graphemes.len() >= 9 {
            (graphemes.len() - 4).max(last_line_start)
        } else {
            graphemes.len()
        };
        let expected: String = graphemes
            .iter()
            .enumerate()
            .map(|(i, g)| if *g == "\n" || i >= reveal_from { *g } else { "\u{2022}" })
            .collect();
        prop_assert_eq!(joined(&lay.rows), expected);
        for row in &lay.rows {
            prop_assert!(fits(row, width));
        }
    }
}
