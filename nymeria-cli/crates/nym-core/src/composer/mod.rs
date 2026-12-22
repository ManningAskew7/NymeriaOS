//! The composer: the prompt's edit buffer, its key bindings, history,
//! `@path` completion and layout, as pure state.
//!
//! The app loop owns the terminal, the clock, the history file and the file
//! system. For each key it calls [`Composer::map`], intercepts the actions a
//! panel owns (slash panel and form list arrows, Tab, Enter on a panel row,
//! form step crossing at the buffer's edges), passes the rest to
//! [`Composer::apply`], and acts on the [`Outcome`]. Mapping every key, even
//! the intercepted ones, is what ends a Ctrl+X chord prefix; an app that
//! swallows a key without mapping it calls [`Composer::clear_chord`].
//! [`Composer::browsing_history`], [`Composer::caret`] and [`Composer::text`]
//! answer the conditions the panel bindings test. Each frame it draws
//! [`layout`] of [`Composer::layout_request`] into the footer.
//!
//! Two steps are split so the app can decide in between:
//! - [`Outcome::Submit`] leaves the text in place. The app routes it, and
//!   once it is accepted calls [`Composer::finish_submit`] with the submitted
//!   text, saying whether it may enter history (the secret rule is the
//!   app's). A rejected submit (an unreadable `@file`) keeps the draft, and
//!   anything typed while the app was deciding survives the finish.
//! - [`Outcome::Complete`] asks for `@path` candidates, which come back
//!   through [`Composer::show_completions`].
//!
//! Four ways to put text in, for four jobs: [`Composer::load`] swaps in a
//! new draft (a form step's value) and leaves nothing to undo, so a secret
//! cannot be recovered from a later step; [`Composer::take_back`] does the
//! same with the [`Draft`] a form put aside ([`Composer::draft`]: what the
//! user typed, never a history entry shown over it), caret included;
//! [`Composer::set_text`] is the external editor's result, undoable;
//! [`Composer::restore`] appends messages handed back by a stop or a recall
//! to the draft.
//!
//! A large paste is one element in the draft, drawn as a label (`paste.rs`,
//! D29). [`Composer::text`] and [`Composer::caret`] always read the full
//! text, so whatever leaves the composer (a submit, the editor, history, a
//! form's value) carries the paste in place. Text that comes back (the
//! editor's result, a message handed back or recalled, a history entry, a
//! draft a form put aside) comes back in full: only a paste is collapsed.
//! [`PasteBursts`] turns keys that arrive faster than anyone types into one
//! paste, for terminals that deliver no paste events (D139).

mod buffer;
mod burst;
mod clean;
mod completion;
mod draft;
mod history;
mod keymap;
mod layout;
mod paste;

#[cfg(test)]
mod proptests;
#[cfg(test)]
mod tests;

use std::mem;
use std::ops::Range;

pub use burst::{KEY_GAP, MIN_KEYS, PasteBursts, QUIET, Released, paste_text};
pub use completion::{CompletionMenu, CompletionRequest};
pub use draft::Draft;
pub use history::{History, SearchStatus};
pub use keymap::{Action, Key, KeyCode, Modifiers, WordCase};
pub use layout::{Layout, LayoutRequest, layout};
pub use paste::{MAX_CHARS as PASTE_MAX_CHARS, MAX_LINES as PASTE_MAX_LINES};

use buffer::{Buffer, KillRing, WordKind};
pub(crate) use clean::clean;
use draft::restorable;
use history::{Search, Walk};
use keymap::Keymap;

/// What the app knows that changes what a key does.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Context {
    /// A turn is running: Ctrl+C asks to interrupt instead of clearing.
    pub busy: bool,
    /// Up, Down, the page keys, Alt+< and Alt+> may walk history, Down past
    /// the newest entry may recall queued messages
    /// ([`Outcome::RecallQueued`]), and Ctrl+R may search.
    /// Off for a form's text step, where a pasted single-use value must not
    /// be swapped for an old prompt.
    pub history: bool,
    /// Right and End may accept the ghost suggestion, and
    /// [`Composer::layout_request`] includes it. Off while a slash usage hint
    /// is shown in its place.
    pub suggest: bool,
    /// The composer holds a secret (a form's secret text step). Implies no
    /// history walk or search and no ghost, whatever `history` and `suggest`
    /// say; kills stay out of the kill ring, so a key cleared with Ctrl+U
    /// cannot be yanked into a later message; [`Composer::layout_request`]
    /// masks the text; and Up and Down move through the masked rows on
    /// screen. Load the step's value with [`Composer::load`], which leaves
    /// nothing to undo, and pass `remember = false` to
    /// [`Composer::finish_submit`].
    pub secret: bool,
    /// The width the composer is laid out at, so Up and Down move through
    /// the rows on screen. 0 when unknown: they then move by logical lines.
    pub width: usize,
}

impl Default for Context {
    fn default() -> Self {
        Self {
            busy: false,
            history: true,
            suggest: true,
            secret: false,
            width: 0,
        }
    }
}

impl Context {
    const fn walks_history(&self) -> bool {
        self.history && !self.secret
    }

    const fn suggests(&self) -> bool {
        self.suggest && !self.secret
    }
}

/// What the app should do after a key.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Outcome {
    /// Nothing beyond repainting the composer.
    None,
    /// Enter on text that is not blank. The text stays in the composer until
    /// [`Composer::finish_submit`].
    Submit(String),
    /// Ctrl+C while a turn runs, or on an empty idle buffer. The app stops
    /// the turn or does nothing; it never exits.
    Interrupt,
    /// Ctrl+D on an empty buffer.
    Exit,
    /// Ctrl+L.
    Redraw,
    /// Ctrl+X Ctrl+E. The app runs `$EDITOR` on [`Composer::text`] and
    /// passes the result to [`Composer::set_text`] (strip the one trailing
    /// line feed editors add).
    OpenEditor,
    /// Down on the last row with no newer history: take back what is
    /// queued, if anything is.
    RecallQueued,
    /// A lone Escape the composer did not consume: cancel a form or stop a
    /// running turn.
    Escape,
    /// Ctrl+G the composer did not consume: cancel a form.
    Abort,
    /// Tab on an `@path` token.
    Complete(CompletionRequest),
}

/// The previous action, for the two commands that depend on it.
#[derive(Clone, Debug)]
enum Last {
    Other,
    /// A kill: the next kill joins the same kill-ring entry.
    Kill,
    /// A yank of kill-ring entry `index` now at `range`: Alt+Y may cycle it.
    Yank {
        range: Range<usize>,
        index: usize,
    },
}

/// The composer's whole state.
#[derive(Clone)]
pub struct Composer {
    buffer: Buffer,
    kills: KillRing,
    keymap: Keymap,
    history: History,
    walk: Option<Walk>,
    search: Option<Search>,
    menu: Option<CompletionMenu>,
    /// The column Up and Down aim for, kept across consecutive presses so
    /// passing a short row does not lose it.
    goal: Option<usize>,
    last: Last,
}

impl Default for Composer {
    fn default() -> Self {
        Self::new(History::default())
    }
}

/// Never the text: the composer may hold a form's secret step.
impl std::fmt::Debug for Composer {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Composer")
            .field("chars", &self.buffer.full().chars().count())
            .field("caret", &self.buffer.caret())
            .finish_non_exhaustive()
    }
}

impl Composer {
    #[must_use]
    pub fn new(history: History) -> Self {
        Self {
            buffer: Buffer::new(),
            kills: KillRing::default(),
            keymap: Keymap::default(),
            history,
            walk: None,
            search: None,
            menu: None,
            goal: None,
            last: Last::Other,
        }
    }

    /// The draft, every large paste in full in its place.
    #[must_use]
    pub fn text(&self) -> &str {
        self.buffer.full()
    }

    /// The caret, as a byte offset into [`Self::text`]. Never inside a
    /// large paste: before or after it.
    #[must_use]
    pub fn caret(&self) -> usize {
        self.buffer.full_caret()
    }

    /// True while Up has moved into history. Panels that also use the arrow
    /// keys leave them to history then (inventory 4.3 rows 4, 5 and 11).
    #[must_use]
    pub const fn browsing_history(&self) -> bool {
        self.walk.is_some()
    }

    /// The reverse search in progress, for the prompt that replaces the
    /// glyph while it runs.
    #[must_use]
    pub fn search_status(&self) -> Option<SearchStatus<'_>> {
        self.search.as_ref().map(Search::status)
    }

    /// The open `@path` completion menu, for the panel that draws it.
    #[must_use]
    pub const fn completion_menu(&self) -> Option<&CompletionMenu> {
        self.menu.as_ref()
    }

    /// The ghost suggestion from history, when one applies: the caret is at
    /// the end of a single-line draft and no walk, search or menu is active.
    /// Whether it may be shown at all is [`Context::suggest`] and
    /// [`Context::secret`].
    #[must_use]
    pub fn suggestion(&self) -> Option<&str> {
        let at_end = self.buffer.caret() == self.buffer.text().len();
        if !at_end || self.walk.is_some() || self.search.is_some() || self.menu.is_some() {
            return None;
        }
        self.history.suggest(self.buffer.text())
    }

    /// A layout request for the current state at `ctx.width`, each large
    /// paste as its label: masked when `ctx.secret`, with the ghost when the
    /// context allows one. Set `max_rows`, `top` and the styles on it before
    /// calling [`layout`].
    #[must_use]
    pub fn layout_request(&self, ctx: &Context) -> LayoutRequest<'_> {
        LayoutRequest {
            mask: ctx.secret,
            ghost: if ctx.suggests() {
                self.suggestion()
            } else {
                None
            },
            ..LayoutRequest::new(self.buffer.shown(), self.buffer.shown_caret(), ctx.width)
        }
    }

    /// Ends a submit the app accepted. `submitted` is the text of the
    /// [`Outcome::Submit`] being finished: it is what enters history (when
    /// `remember` is true), and the composer is emptied only if it still
    /// holds exactly that text, so whatever was typed, recalled or searched
    /// while the app was deciding is left alone. Returns whether the line was
    /// recorded (it is not when blank or equal to the newest entry), so the
    /// app appends to the history file exactly when memory changed.
    pub fn finish_submit(&mut self, submitted: &str, remember: bool) -> bool {
        let recorded = remember && self.history.push(submitted.to_owned());
        if self.text() == submitted {
            self.load("");
        }
        recorded
    }

    /// Keeps `text` in the history as if submitted, the draft untouched:
    /// what came back and cannot be sent in this session, so Up finds it in
    /// the next. Not when any entry already holds it. Returns whether it was
    /// recorded, as [`Composer::finish_submit`] does.
    pub fn remember(&mut self, text: &str) -> bool {
        let text = clean(text);
        !self.history.contains(&text) && self.history.push(text)
    }

    /// Replaces the text as one undoable edit, caret at the end: for the
    /// external editor's result. The text is cleaned as a paste is. A history
    /// walk, search or completion menu ends, and the new text is the draft;
    /// undo leads back to the draft a walk or a search had set aside.
    pub fn set_text(&mut self, text: &str) {
        if let Some(search) = self.search.take() {
            search.cancel(&mut self.buffer);
        }
        if let Some(walk) = self.walk.take() {
            let shown = mem::replace(&mut self.buffer, walk.into_draft());
            self.buffer.replace_all(shown.full(), shown.full_caret());
        }
        self.end_modes();
        let text = clean(text);
        self.buffer.replace_all(&text, text.len());
    }

    /// The draft, to put aside while something else has the composer: what
    /// the user typed, also while a history walk or a search shows an entry
    /// over it.
    #[must_use]
    pub fn draft(&self) -> Draft {
        let typed = self.typed();
        Draft {
            caret: typed.full_caret(),
            text: typed.full().to_owned(),
        }
    }

    /// What the user typed, under a search and a history walk. An entry the
    /// walk shows is not the user's draft, but one the user changed is
    /// theirs too: it is the draft when there is no other, and goes below it
    /// when there is.
    fn typed(&self) -> Buffer {
        let shown = self.search.as_ref().map_or(&self.buffer, Search::saved);
        let Some(walk) = &self.walk else {
            return shown.clone();
        };
        let mut draft = walk.draft().clone();
        if self.history.is_entry(walk, shown) || shown.full().trim().is_empty() {
            return draft;
        }
        if draft.full().trim().is_empty() {
            return shown.clone();
        }
        let end = draft.text().len();
        draft.replace_range(end..end, &format!("\n---\n{}", shown.full()));
        draft
    }

    /// Installs a draft put aside, its caret where it was, as
    /// [`Self::load`] installs a text: nothing to undo, every mode ended.
    pub fn take_back(&mut self, draft: &Draft) {
        let mut buffer = Buffer::from_text(draft.text.as_str());
        buffer.set_caret(draft.caret);
        self.install(buffer);
    }

    /// Installs `text` as a fresh draft, caret at the end, with nothing to
    /// undo: a form step's value, or empty for a new step. Ends any walk,
    /// search or menu. The kill ring is kept.
    pub fn load(&mut self, text: &str) {
        self.install(Buffer::from_text(clean(text)));
    }

    fn install(&mut self, buffer: Buffer) {
        self.buffer = buffer;
        self.end_modes();
    }

    /// Appends messages handed back by a stop or a queue recall to the draft,
    /// as one undoable edit, caret at the end. Each is trimmed and blank ones
    /// are skipped; they are joined to each other and to a non-blank draft by
    /// a `---` line, as the Python client does. During a history walk or a
    /// search the texts join the draft under it ([`Self::draft`]), and the
    /// walk or search ends. The texts come back in full, and the draft's own
    /// large pastes stay as they are. Returns how many were restored.
    pub fn restore(&mut self, texts: &[String]) -> usize {
        let texts = restorable(texts);
        if texts.is_empty() {
            return 0;
        }
        self.buffer = self.typed();
        self.end_modes();
        let draft = self.buffer.text();
        let end = draft.len();
        if draft.trim().is_empty() {
            let text = texts.join("\n---\n");
            self.buffer.replace_all(&text, text.len());
        } else {
            // Added below the draft, which keeps its pastes whole; the
            // caret ends after it.
            self.buffer
                .replace_range(end..end, &format!("\n---\n{}", texts.join("\n---\n")));
        }
        texts.len()
    }

    /// Ends a history walk, search or completion menu, the buffer as it is.
    fn end_modes(&mut self) {
        self.walk = None;
        self.search = None;
        self.menu = None;
        self.goal = None;
        self.last = Last::Other;
    }

    /// Delivers `@path` candidates for an [`Outcome::Complete`]: paths as
    /// listed, a directory ending in its separator. `prefix` is the
    /// request's; if the token under the caret has changed since (the file
    /// system walk is slow and typing continued), nothing happens.
    ///
    /// Candidates are cleaned and written as the token's text: quoted when
    /// they hold white space or the token was typed quoted, a directory's
    /// quote left open. One that cannot be written so (a line break, a
    /// quote in a quoted path) is dropped, since it would not survive the
    /// trip to the submit-time parser. One candidate is accepted at once;
    /// several open the menu. Returns whether anything changed.
    pub fn show_completions(&mut self, prefix: &str, candidates: Vec<String>) -> bool {
        let Some(target) = completion::target(self.buffer.text(), self.buffer.caret()) else {
            return false;
        };
        if target.prefix != prefix || self.search.is_some() {
            return false;
        }
        let mut candidates: Vec<String> = candidates
            .iter()
            .filter_map(|candidate| completion::written(&clean(candidate), target.quoted))
            .collect();
        match candidates.len() {
            0 => false,
            1 => {
                let only = candidates.remove(0);
                self.buffer.replace_range(target.range, &only);
                true
            }
            // The same listing again (Tab pressed again before the first
            // answer came) keeps the menu where the user moved it.
            _ if self.menu.as_ref().is_some_and(|menu| {
                menu.candidates() == candidates.as_slice() && menu.range == target.range
            }) =>
            {
                false
            }
            _ => {
                self.menu = Some(CompletionMenu::new(candidates, target.range));
                true
            }
        }
    }

    /// Maps a key to its action without applying it, so the app can
    /// intercept panel actions (Up, Down, Tab, Enter in every spelling the
    /// key map knows) before calling [`Self::apply`]. Every key should pass
    /// through here, intercepted or not: that is what ends a Ctrl+X prefix.
    pub fn map(&mut self, key: Key) -> Action {
        self.keymap.map(key)
    }

    /// Forgets a pending Ctrl+X prefix, for a key the app consumed without
    /// calling [`Self::map`].
    pub fn clear_chord(&mut self) {
        self.keymap.clear();
    }

    /// Maps a key and applies it.
    pub fn handle(&mut self, key: Key, ctx: &Context) -> Outcome {
        let action = self.map(key);
        self.apply(action, ctx)
    }

    /// Applies an action.
    ///
    /// While a reverse search runs, typing, pasting and Backspace edit the query,
    /// Ctrl+R and Ctrl+S step to older and newer matches, Enter keeps the
    /// match (without submitting: a recalled prompt is read before it is
    /// sent), Escape and Ctrl+G restore the draft, Ctrl+C restores the draft
    /// and then acts as Ctrl+C, and any other action keeps the match and
    /// then applies (readline's behavior).
    ///
    /// While the completion menu is open, Tab and Down select the next
    /// candidate, Shift+Tab and Up the previous, Enter accepts, Escape and
    /// Ctrl+G close it, and any other action closes it and then applies.
    pub fn apply(&mut self, action: Action, ctx: &Context) -> Outcome {
        // A typed character passes the same rule as a paste; a typed line
        // separator is a newline.
        let action = match action {
            Action::Insert(c) => match clean::typed(c) {
                Some('\n') => Action::Newline,
                Some(c) => Action::Insert(c),
                None => return Outcome::None,
            },
            action => action,
        };
        if action == Action::None {
            return Outcome::None;
        }
        if let Some(outcome) = self.apply_in_search(&action) {
            return outcome;
        }
        if let Some(outcome) = self.apply_in_menu(&action) {
            return outcome;
        }
        if !matches!(action, Action::Up | Action::Down) {
            self.goal = None;
        }
        let last = mem::replace(&mut self.last, Last::Other);
        let at_end = self.buffer.caret() == self.buffer.text().len();
        match action {
            Action::None => {}
            Action::Insert(c) => self.buffer.type_char(c),
            Action::Paste(text) => {
                let text = clean(&text);
                // A secret stays text: masked, there is nothing to collapse.
                if !ctx.secret && paste::is_large(&text) {
                    self.buffer.insert_paste(text);
                } else {
                    self.buffer.insert(&text);
                }
            }
            Action::Newline => self.buffer.type_char('\n'),
            Action::Enter => return self.enter(),
            Action::Left => self.buffer.left(),
            Action::Right if at_end => {
                self.accept_suggestion(ctx);
            }
            Action::Right => self.buffer.right(),
            Action::WordLeft => self.buffer.word_left(),
            Action::WordRight => self.buffer.word_right(),
            Action::LineStart => self.buffer.line_start(),
            Action::LineEnd => {
                if !(at_end && self.accept_suggestion(ctx)) {
                    self.buffer.line_end();
                }
            }
            Action::BufferStart => self.buffer.set_caret(0),
            Action::BufferEnd => self.buffer.set_caret(self.buffer.text().len()),
            Action::Up => return self.vertical(true, ctx),
            Action::Down => return self.vertical(false, ctx),
            Action::HistoryOlder
            | Action::HistoryNewer
            | Action::HistoryOldest
            | Action::HistoryDraft
                if !ctx.walks_history() => {}
            Action::HistoryOlder => {
                self.history.older(&mut self.walk, &mut self.buffer);
            }
            Action::HistoryNewer => {
                self.history.newer(&mut self.walk, &mut self.buffer);
            }
            Action::HistoryOldest => self.history.oldest(&mut self.walk, &mut self.buffer),
            Action::HistoryDraft => {
                if let Some(walk) = self.walk.take() {
                    self.buffer = walk.into_draft();
                }
            }
            Action::Backspace => self.buffer.backspace(),
            Action::Delete => self.buffer.delete(),
            Action::DeleteOrExit if self.buffer.text().is_empty() => return Outcome::Exit,
            Action::DeleteOrExit => self.buffer.delete(),
            Action::KillLineEnd => {
                let caret = self.buffer.caret();
                let end = buffer::line_end(self.buffer.text(), caret);
                // At the end of a line, kill the line feed: lines join.
                let end = if end == caret && end < self.buffer.text().len() {
                    end + 1
                } else {
                    end
                };
                self.kill(caret..end, false, &last, ctx);
            }
            Action::KillLineStart => {
                let caret = self.buffer.caret();
                let start = buffer::line_start(self.buffer.text(), caret);
                let start = if start == caret {
                    caret.saturating_sub(1)
                } else {
                    start
                };
                self.kill(start..caret, true, &last, ctx);
            }
            Action::KillBigWordBack => self.kill_word_back(WordKind::Big, &last, ctx),
            Action::KillWordBack => self.kill_word_back(WordKind::Small, &last, ctx),
            Action::KillWordForward => {
                let caret = self.buffer.caret();
                let end = buffer::word_end_after(self.buffer.text(), caret);
                self.kill(caret..end, false, &last, ctx);
            }
            Action::Yank => {
                if let Some(cut) = self.kills.get(0) {
                    let range = self.buffer.insert_yank(cut);
                    self.last = Last::Yank { range, index: 0 };
                }
            }
            Action::YankPop => {
                if let Last::Yank { range, index } = last
                    && let Some(cut) = self.kills.get(index + 1)
                    && let Some(range) = self.buffer.replace_yank(range, cut)
                {
                    self.last = Last::Yank {
                        range,
                        index: index + 1,
                    };
                }
            }
            Action::Transpose => self.buffer.transpose(),
            Action::CaseWord(case) => self.buffer.case_word(case),
            Action::Undo => {
                self.buffer.undo();
            }
            Action::Redo => {
                self.buffer.redo();
            }
            Action::Interrupt => {
                if ctx.busy || self.buffer.text().is_empty() {
                    return Outcome::Interrupt;
                }
                // Clearing is an edit, so Ctrl+Z brings the text back. The
                // cleared buffer is the draft now, even mid-walk.
                self.buffer.replace_all("", 0);
                self.walk = None;
            }
            Action::Escape => return Outcome::Escape,
            Action::Abort => return Outcome::Abort,
            Action::Complete => {
                return completion::target(self.buffer.text(), self.buffer.caret()).map_or(
                    Outcome::None,
                    |target| {
                        Outcome::Complete(CompletionRequest {
                            prefix: target.prefix,
                        })
                    },
                );
            }
            Action::SearchBackward if ctx.walks_history() => {
                self.search = Some(Search::start(&self.buffer));
            }
            Action::CompletePrev | Action::SearchBackward | Action::SearchForward => {}
            Action::Redraw => return Outcome::Redraw,
            Action::OpenEditor => return Outcome::OpenEditor,
        }
        Outcome::None
    }

    /// Enter in the plain editing state.
    fn enter(&mut self) -> Outcome {
        // The buffer's own text: a backslash at the end of a large paste is
        // the paste's, not a line break asked for.
        let own = self.buffer.text();
        let caret = self.buffer.caret();
        let before = own[..caret].trim_end();
        let slashes = before.len() - before.trim_end_matches('\\').len();
        if slashes % 2 == 1 {
            // An unescaped backslash before the caret (spaces after it
            // allowed) becomes a line feed: the newline gesture for
            // terminals that report no modified Enter.
            let slash = before.len() - 1;
            self.buffer.replace_range(slash..caret, "\n");
            return Outcome::None;
        }
        let text = self.buffer.full();
        if text.trim().is_empty() {
            if !text.is_empty() {
                self.buffer.replace_all("", 0);
            }
            return Outcome::None;
        }
        Outcome::Submit(text.to_owned())
    }

    /// Whether Down, as things stand, asks for the queued messages
    /// ([`Outcome::RecallQueued`]): no menu, search or history walk has the
    /// key, and the caret is on the last row on screen. For what is drawn;
    /// the key itself goes through [`Self::apply`].
    #[must_use]
    pub fn down_recalls(&self, ctx: &Context) -> bool {
        let last_row = || {
            let text = self.buffer.shown();
            let capacity = layout::capacity(ctx.width);
            let lines = layout::wrap(text, capacity, None);
            let caret = self.buffer.shown_caret();
            let (row, _) = layout::caret_cell(text, &lines, caret, capacity, None);
            row + 1 >= lines.len()
        };
        self.menu.is_none()
            && self.search.is_none()
            && self.walk.is_none()
            && ctx.walks_history()
            && last_row()
    }

    /// Up and Down: a row up or down, history at the first or last row. The
    /// rows are the drawn ones; a move that lands in a large paste's label
    /// goes to the paste's start going up and its end going down, so every
    /// press moves.
    fn vertical(&mut self, up: bool, ctx: &Context) -> Outcome {
        let text = self.buffer.shown();
        let capacity = layout::capacity(ctx.width);
        // The rows on screen: in a secret field those are the masked rows.
        let reveal = ctx.secret.then(|| layout::reveal_from(text));
        let lines = layout::wrap(text, capacity, reveal);
        let caret = self.buffer.shown_caret();
        let (row, col) = layout::caret_cell(text, &lines, caret, capacity, reveal);
        let target = if up {
            row.checked_sub(1)
        } else {
            Some(row + 1).filter(|&next| next < lines.len())
        };
        if let Some(target) = target {
            let goal = *self.goal.get_or_insert(col);
            let pos = layout::pos_at_column(text, &lines[target], goal, capacity, reveal);
            let pos = self.buffer.own_at(pos, !up);
            self.buffer.set_caret(pos);
            return Outcome::None;
        }
        self.goal = None;
        if !ctx.walks_history() {
            return Outcome::None;
        }
        if up {
            self.history.older(&mut self.walk, &mut self.buffer);
        } else if !self.history.newer(&mut self.walk, &mut self.buffer) {
            return Outcome::RecallQueued;
        }
        Outcome::None
    }

    fn kill_word_back(&mut self, kind: WordKind, last: &Last, ctx: &Context) {
        let caret = self.buffer.caret();
        let start = buffer::word_start_before(self.buffer.text(), caret, kind);
        self.kill(start..caret, true, last, ctx);
    }

    /// Removes `range` into the kill ring, joining the previous kill's entry
    /// when the previous action was a kill. In a secret field the text is
    /// removed but never enters the ring.
    fn kill(&mut self, range: Range<usize>, backward: bool, last: &Last, ctx: &Context) {
        if range.is_empty() {
            return;
        }
        let killed = self.buffer.replace_range(range, "");
        if !ctx.secret {
            self.kills
                .push(killed, matches!(last, Last::Kill), backward);
            self.last = Last::Kill;
        }
    }

    /// Inserts the ghost suggestion, if allowed and present. The caller has
    /// checked that the caret is at the end.
    fn accept_suggestion(&mut self, ctx: &Context) -> bool {
        let Some(rest) = self.suggestion().filter(|_| ctx.suggests()) else {
            return false;
        };
        let rest = rest.to_owned();
        self.buffer.insert(&rest);
        true
    }

    /// The search's handling of an action. `None` means the search has
    /// ended and the action should now apply normally.
    fn apply_in_search(&mut self, action: &Action) -> Option<Outcome> {
        let search = self.search.as_mut()?;
        match action {
            Action::Insert(c) => {
                search.push(c.encode_utf8(&mut [0; 4]), &self.history, &mut self.buffer)
            }
            // A paste extends the query, as readline does; a query is one
            // line, so line feeds and tabs are dropped from it.
            Action::Paste(text) => {
                let query: String = clean(text).chars().filter(|c| !c.is_control()).collect();
                search.push(&query, &self.history, &mut self.buffer);
            }
            Action::Backspace => search.pop(&self.history, &mut self.buffer),
            Action::SearchBackward => search.older(&self.history, &mut self.buffer),
            Action::SearchForward => search.newer(&self.history, &mut self.buffer),
            Action::Enter => {
                if let Some(search) = self.search.take() {
                    search.accept(&mut self.buffer);
                }
            }
            Action::Escape | Action::Abort | Action::Interrupt => {
                if let Some(search) = self.search.take() {
                    search.cancel(&mut self.buffer);
                }
                if *action == Action::Interrupt {
                    return None;
                }
            }
            _ => {
                if let Some(search) = self.search.take() {
                    search.accept(&mut self.buffer);
                }
                return None;
            }
        }
        Some(Outcome::None)
    }

    /// The completion menu's handling of an action. `None` means the menu
    /// is closed and the action should now apply normally.
    fn apply_in_menu(&mut self, action: &Action) -> Option<Outcome> {
        let menu = self.menu.as_mut()?;
        match action {
            Action::Complete | Action::Down => menu.next(),
            Action::CompletePrev | Action::Up => menu.prev(),
            Action::Enter => {
                if let Some(menu) = self.menu.take() {
                    self.buffer.replace_range(menu.range.clone(), menu.chosen());
                }
            }
            Action::Escape | Action::Abort => self.menu = None,
            _ => {
                self.menu = None;
                return None;
            }
        }
        Some(Outcome::None)
    }
}
