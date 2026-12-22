//! The slash panel as the Python client's `rendering/slash_panel.py` draws
//! it: one row per spelling (the command and its argument hint in a name
//! column sized for every row, the tag for what Enter does, the
//! description, `→ target` on an alias row), at most ten rows in a window
//! that follows the selection, and a count of the rows not shown. The tag
//! tells a command that opens a form from one that needs arguments, by
//! glyph and by color, and outlasts the description and the name column
//! as the width shrinks. Every row fits at every width and carries no
//! server control text; with less room the rows narrow around the
//! selected one (D92).
//!
//! Failures are not persisted: a real regression becomes a named test.

mod transcript_support;

use nym_core::composer::{LayoutRequest, layout};
use nym_core::row::{Attrs, Color, Row};
use nym_core::text;
use nym_render::RenderCaps;
use nym_render::composer::{PromptState, composer_rows, composer_text_width};
use nym_render::footer::FooterCtx;
use nym_render::slash_panel::{
    MarkerKind, SlashPanelView, SlashRow, slash_panel_rows, usage_hint_ghost,
};
use proptest::prelude::*;
use transcript_support::{ASCII, UNICODE, annotate, texts, theme};

/// The Python panel's word for the catalog's `on_enter` and the tag's look:
/// what the snapshots here show. The session's own words are in `nym-cli`
/// `chat/model/panels.rs` (`tag`).
fn tag(on_enter: &str) -> (&'static str, MarkerKind) {
    match on_enter {
        "view" => ("shows", MarkerKind::Shows),
        "picker" => ("panel", MarkerKind::Form),
        "menu" => ("menu", MarkerKind::Form),
        "args" => ("input", MarkerKind::Args),
        "acts" => ("runs", MarkerKind::Runs),
        "confirm" => ("asks", MarkerKind::Confirm),
        _ => ("", MarkerKind::None),
    }
}

/// A row as the session builds it from a catalog entry.
fn row(command: &str, hint: &str, on_enter: &str, description: &str) -> SlashRow {
    let (marker, kind) = tag(on_enter);
    SlashRow {
        command: command.to_owned(),
        hint: hint.to_owned(),
        marker: marker.to_owned(),
        kind,
        description: description.to_owned(),
        alias_of: None,
    }
}

fn alias(command: &str, target: &str, on_enter: &str, description: &str) -> SlashRow {
    SlashRow {
        alias_of: Some(target.to_owned()),
        ..row(command, "", on_enter, description)
    }
}

fn catalog() -> Vec<SlashRow> {
    vec![
        row("/help", "", "view", "Show help for a command"),
        row("/model", "", "menu", "Model settings"),
        alias("/m", "/model", "menu", "Model settings"),
        row("/model set", " <model-id>", "args", "Set the model"),
        row("/clear", "", "acts", "Clear the screen"),
        row("/thread delete", " <id>", "confirm", "Delete a thread"),
    ]
}

fn panel(rows: Vec<SlashRow>, selected: usize, width: usize, max_rows: usize) -> Vec<Row> {
    panel_with(rows, selected, width, max_rows, UNICODE)
}

fn panel_with(
    rows: Vec<SlashRow>,
    selected: usize,
    width: usize,
    max_rows: usize,
    caps: RenderCaps,
) -> Vec<Row> {
    let theme = theme();
    let ctx = FooterCtx {
        width,
        theme: &theme,
        caps,
    };
    let view = SlashPanelView {
        rows,
        selected,
        keys: String::new(),
    };
    slash_panel_rows(&view, max_rows, &ctx)
}

const KEYS: &str = "Enter show · Tab complete · ↑↓ move · Esc close";

/// The panel as the session asks for it, with its row of keys.
fn panel_with_keys(
    rows: Vec<SlashRow>,
    selected: usize,
    width: usize,
    max_rows: usize,
    caps: RenderCaps,
) -> Vec<Row> {
    let theme = theme();
    let ctx = FooterCtx {
        width,
        theme: &theme,
        caps,
    };
    let view = SlashPanelView {
        rows,
        selected,
        keys: KEYS.to_owned(),
    };
    slash_panel_rows(&view, max_rows, &ctx)
}

fn numbered(count: usize) -> Vec<SlashRow> {
    (0..count)
        .map(|index| {
            row(
                &format!("/c{index:02}"),
                "",
                "view",
                &format!("row {index}"),
            )
        })
        .collect()
}

/// A row laid out in columns `name` and `tag` wide (the tag's two-column
/// glyph slot included) with two-column gutters, as the panel draws it.
fn cols(name: usize, command: &str, tag: usize, marker: &str, description: &str) -> String {
    format!("{command:<name$}  {marker:<tag$}  {description}")
        .trim_end()
        .to_owned()
}

/// Whether a row is drawn on the selection color.
fn highlighted(row: &Row) -> bool {
    row.spans.iter().any(|span| span.style.bg != Color::Default)
}

#[test]
fn each_row_is_a_spelling_its_tag_and_its_description() {
    let rows = panel(catalog(), 1, 60, 10);
    // The name column fits the longest spelling and hint (21 columns), the
    // tag column a glyph slot and the longest word (7).
    assert_eq!(
        texts(&rows),
        [
            cols(21, "/help", 7, "  shows", "Show help for a command"),
            cols(21, "/model", 7, "◉ menu", "Model settings"),
            cols(21, "/m", 7, "◉ menu", "→ /model  Model settings"),
            cols(21, "/model set <model-id>", 7, "✎ input", "Set the model"),
            cols(21, "/clear", 7, "  runs", "Clear the screen"),
            cols(21, "/thread delete <id>", 7, "  asks", "Delete a thread"),
        ]
    );
    assert_eq!(
        annotate(&rows[2..4]),
        concat!(
            "|[accent,b:/m]                     [form,b:◉ ][form,b:menu]   [accent:→ /model  ][status:Model settings]\n",
            "|[accent,b:/model set][diag: <model-id>]  [args,b:✎ ][args,b:input]  [status:Set the model]\n",
        ),
        "an alias names what it runs; the hint follows the spelling"
    );
    assert_eq!(
        annotate(&rows[4..5]),
        "|[accent,b:/clear]                   [sep:runs]   [status:Clear the screen]\n",
        "the other kinds are dim"
    );
}

#[test]
fn a_form_tag_and_an_args_tag_differ_from_each_other_and_from_the_rest() {
    let rows = panel(catalog(), 2, 60, 10);
    let theme = theme();
    let tag_style = |row: &Row, word: &str| {
        row.spans
            .iter()
            .find(|span| span.text == word)
            .map(|span| span.style)
            .unwrap_or_else(|| panic!("no {word:?} in {:?}", row.text()))
    };
    let form = tag_style(&rows[1], "menu");
    let args = tag_style(&rows[3], "input");
    let shows = tag_style(&rows[0], "shows");
    let runs = tag_style(&rows[4], "runs");
    assert_eq!((form.fg, args.fg), (theme.tag_form, theme.tag_args));
    assert_ne!(form.fg, args.fg);
    assert!(form.attrs.contains(Attrs::BOLD) && args.attrs.contains(Attrs::BOLD));
    assert_eq!(shows, runs, "the other kinds look alike");
    assert_eq!(shows.fg, theme.separator);
    assert!(!shows.attrs.contains(Attrs::BOLD));
    // Without color the glyph still tells them apart.
    let ascii = texts(&panel_with(catalog(), 0, 60, 10, ASCII));
    assert!(ascii[1].contains("* menu"), "{:?}", ascii[1]);
    assert!(ascii[3].contains("~ input"), "{:?}", ascii[3]);
    assert!(ascii[0].contains("  shows"), "{:?}", ascii[0]);
}

#[test]
fn the_tag_outlasts_the_description_and_the_name_as_the_width_shrinks() {
    let at = |width: usize| texts(&panel(catalog(), 0, width, 10));
    assert_eq!(
        at(40)[0],
        cols(21, "/help", 7, "  shows", "Show..."),
        "the description is cut to the room the tag leaves, with an ellipsis"
    );
    // 21 + 2 + 7 + 2 + 1: one column of description left.
    assert_eq!(
        at(33)[3],
        cols(21, "/model set <model-id>", 7, "✎ input", "S")
    );
    assert_eq!(
        at(32)[3],
        cols(21, "/model set <model-id>", 7, "✎ input", ""),
        "the description goes first"
    );
    assert_eq!(
        at(20),
        [
            cols(11, "/help", 7, "  shows", ""),
            cols(11, "/model", 7, "◉ menu", ""),
            cols(11, "/m", 7, "◉ menu", ""),
            cols(11, "/model set", 7, "✎ input", ""),
            cols(11, "/clear", 7, "  runs", ""),
            cols(11, "/thread...", 7, "  asks", ""),
        ],
        "then the name column narrows, each part cut to the room left"
    );
    assert_eq!(
        at(10),
        [
            "/    shows",
            "/  ◉ menu",
            "/  ◉ menu",
            "/  ✎ input",
            "/    runs",
            "/    asks"
        ],
        "a one-column name and the whole tag"
    );
    assert_eq!(at(6)[3], "/  ✎ i", "narrower than that, the row is cut");
}

#[test]
fn a_wide_terminal_gives_long_usages_more_room_and_cuts_them_at_a_whole_argument() {
    let model = " [name] [--force] [glob...] [global|thread] [--provider <name ...>]";
    let name = |width: usize| {
        let row = panel(vec![row("/model", model, "acts", "d")], 0, width, 10).remove(0);
        let shown = row.text();
        shown.split("  ").next().unwrap_or_default().to_owned()
    };
    // Up to 71 columns the column stops at 32, then at 45 in a hundred.
    assert_eq!(name(71), "/model [name] [--force] ...");
    assert_eq!(name(80), "/model [name] [--force] ...", "36 columns");
    assert_eq!(name(100), "/model [name] [--force] [glob...] ...");
    assert_eq!(
        name(120),
        "/model [name] [--force] [glob...] [global|thread] ...",
        "54 columns: no argument is cut in two"
    );
    assert_eq!(name(170), format!("/model{model}"), "whole when it fits");
    // Not even the mark fits: the tag still says it takes arguments.
    let short = panel(vec![row("/model", model, "args", "d")], 0, 18, 10);
    assert_eq!(texts(&short), [cols(9, "/model", 7, "✎ input", "")]);
}

#[test]
fn the_keys_are_the_last_row_and_the_first_to_give_way() {
    let rows = panel_with_keys(numbered(15), 0, 60, 20, UNICODE);
    assert_eq!(rows.len(), 12);
    assert_eq!(
        annotate(&rows[10..]),
        format!("|[sep:+5 more, keep typing to filter]\n|[sep:{KEYS}]\n")
    );
    let at = |room: usize| texts(&panel_with_keys(numbered(3), 1, 60, room, UNICODE));
    assert_eq!(at(4).last().map(String::as_str), Some(KEYS));
    assert_eq!(
        at(3),
        texts(&panel(numbered(3), 1, 60, 3)),
        "a row less: every command, no keys"
    );
    assert_eq!(
        texts(&panel_with_keys(numbered(3), 1, 60, 20, ASCII))[3],
        "Enter show - Tab complete - Up/Down move - Esc close"
    );
    assert_eq!(
        texts(&panel_with_keys(Vec::new(), 0, 60, 20, UNICODE)),
        ["No matching commands"],
        "nothing to act on: no keys"
    );
}

#[test]
fn a_row_with_no_word_keeps_its_glyph_and_an_unknown_kind_shows_none() {
    let rows = panel(
        vec![
            SlashRow {
                kind: MarkerKind::Args,
                marker: String::new(),
                ..row("/remember", " <text>", "", "Save a note")
            },
            row("/new", "", "something-else", "From a newer server"),
        ],
        1,
        60,
        10,
    );
    assert_eq!(
        texts(&rows),
        [
            cols(16, "/remember <text>", 2, "✎", "Save a note"),
            cols(16, "/new", 2, "", "From a newer server"),
        ]
    );
    assert_eq!(
        texts(&panel(
            vec![row("/new", "", "?", "No tag column at all")],
            0,
            40,
            10
        )),
        [format!("{:<14}  No tag column at all", "/new")]
    );
}

#[test]
fn the_selected_row_is_highlighted_to_its_last_character() {
    let rows = panel(catalog(), 1, 60, 10);
    assert_eq!(
        annotate(&rows[1..2]),
        "|[accent,b,on border:/model][status,on border:               ][status,on border:  ][form,b,on border:◉ ][form,b,on border:menu][status,on border: ][status,on border:  ][status,on border:Model settings]\n"
    );
    assert_eq!(
        rows.iter().map(highlighted).collect::<Vec<_>>(),
        [false, true, false, false, false, false]
    );
    assert!(
        !rows[1].text().ends_with(' '),
        "no padding past the text (D07, D92)"
    );
}

#[test]
fn at_most_ten_rows_show_and_a_last_row_counts_the_rest() {
    let rows = panel(numbered(15), 0, 40, 20);
    assert_eq!(rows.len(), 11);
    assert_eq!(rows[0].text(), cols(14, "/c00", 7, "  shows", "row 0"));
    assert_eq!(rows[9].text(), cols(14, "/c09", 7, "  shows", "row 9"));
    assert_eq!(
        annotate(&rows[10..]),
        "|[sep:+5 more, keep typing to filter]\n"
    );
}

#[test]
fn the_window_keeps_the_selection_in_view() {
    let rows = panel(numbered(15), 12, 40, 20);
    let names: Vec<String> = texts(&rows)
        .iter()
        .map(|row| row.split_whitespace().next().unwrap_or("").to_owned())
        .collect();
    assert_eq!(
        names,
        [
            "/c03", "/c04", "/c05", "/c06", "/c07", "/c08", "/c09", "/c10", "/c11", "/c12", "+5"
        ],
        "the selected row is the last one shown"
    );
    assert!(highlighted(&rows[9]));
    let rows = panel(numbered(15), 99, 40, 20);
    assert!(
        rows[9].text().starts_with("/c14"),
        "a selection past the end is the last row"
    );
}

#[test]
fn with_less_room_the_rows_narrow_around_the_selection() {
    let rows = panel(numbered(15), 7, 40, 4);
    assert_eq!(
        texts(&rows),
        [
            cols(14, "/c05", 7, "  shows", "row 5"),
            cols(14, "/c06", 7, "  shows", "row 6"),
            cols(14, "/c07", 7, "  shows", "row 7"),
            "+12 more, keep typing to filter".to_owned(),
        ]
    );
    assert!(highlighted(&rows[2]));
    let rows = panel(numbered(15), 7, 40, 1);
    assert_eq!(
        texts(&rows),
        [cols(14, "/c07", 7, "  shows", "row 7")],
        "one row: the selected one"
    );
    assert!(panel(numbered(15), 7, 40, 0).is_empty());
    assert_eq!(
        texts(&panel(numbered(3), 2, 40, 2)),
        [
            cols(14, "/c02", 7, "  shows", "row 2"),
            "+2 more, keep typing to filter".to_owned()
        ],
        "two rows of room: the selected row and the count"
    );
}

#[test]
fn nothing_matching_says_so() {
    assert_eq!(
        annotate(&panel(Vec::new(), 0, 40, 10)),
        "|[status:No matching commands]\n"
    );
    assert!(panel(Vec::new(), 0, 40, 0).is_empty());
}

#[test]
fn ascii_terminals_get_an_ascii_arrow() {
    let rows = panel_with(
        vec![alias("/m", "/model", "menu", "Model")],
        0,
        40,
        10,
        ASCII,
    );
    assert_eq!(
        texts(&rows),
        [cols(14, "/m", 6, "* menu", "-> /model  Model")]
    );
}

#[test]
fn server_text_in_a_row_is_cleaned_before_it_is_drawn() {
    let rows = panel(
        vec![SlashRow {
            command: "/x\u{1b}[2Jy".to_owned(),
            hint: " <a\u{1b}]8;;https://evil.example\u{7}b>\t".to_owned(),
            marker: "sh\u{1b}[5mows\u{202e}".to_owned(),
            kind: MarkerKind::Shows,
            description: "line\none\u{202e} \u{9b}31mtwo".to_owned(),
            alias_of: Some("/t\u{1b}[5marget".to_owned()),
        }],
        0,
        80,
        10,
    );
    assert_eq!(
        texts(&rows),
        [cols(
            14,
            "/xy <ab> ",
            7,
            "  shows",
            "→ /target  line one two"
        )]
    );
    for span in rows.iter().flat_map(|row| &row.spans) {
        assert!(
            !span
                .text
                .chars()
                .any(|c| text::is_unsafe_char(c) || c == '\n' || c == '\t'),
            "{:?}",
            span.text
        );
    }
}

#[test]
fn the_usage_hint_is_ghost_text_after_the_typed_command() {
    let theme = theme();
    let ghost = usage_hint_ghost(" <model-id>", &theme).expect("a hint");
    assert_eq!(ghost.text, " <model-id>", "its leading space kept");
    assert_eq!(ghost.style.fg, theme.separator);
    assert_eq!(
        usage_hint_ghost(" <a\u{1b}[31m>\n<b>\t", &theme).map(|ghost| ghost.text),
        Some(" <a> <b> ".to_owned()),
        "cleaned, one line"
    );
    assert_eq!(usage_hint_ghost(" \t ", &theme), None);
    assert_eq!(usage_hint_ghost("", &theme), None);

    // As the composer draws it, the layout given the ghost.
    let typed = "/model set";
    let laid_out = layout(&LayoutRequest {
        ghost: Some(&ghost.text),
        ghost_style: ghost.style,
        ..LayoutRequest::new(typed, typed.len(), composer_text_width(40))
    });
    let ctx = FooterCtx {
        width: 40,
        theme: &theme,
        caps: UNICODE,
    };
    let rows = composer_rows(&laid_out, PromptState::Idle, None, &ctx).rows();
    assert_eq!(
        annotate(&rows[1..2]),
        "|[prompt,b:› ]/model set[sep: <model-id>]\n"
    );
}

#[test]
fn panels_render_as_reviewed() {
    for (caps, name) in [(UNICODE, "unicode"), (ASCII, "ascii")] {
        let mut out = String::new();
        for width in [40, 80, 120] {
            out.push_str(&format!("== width {width}: catalog, fourth selected ==\n"));
            out.push_str(&annotate(&panel_with(catalog(), 3, width, 10, caps)));
            out.push_str(&format!(
                "== width {width}: fifteen, last but two selected ==\n"
            ));
            out.push_str(&annotate(&panel_with_keys(
                numbered(15),
                12,
                width,
                12,
                caps,
            )));
        }
        insta::assert_snapshot!(format!("slash_panel_{name}"), out);
    }
}

const ON_ENTER: [&str; 7] = ["view", "picker", "menu", "args", "acts", "confirm", "?"];

fn any_row() -> impl Strategy<Value = SlashRow> {
    let text = prop::sample::select(vec![
        "",
        "/help",
        "/a-very-long-command-name-that-goes-on",
        " <id>",
        "日本語のコマンド",
        "🙂",
        "\u{1b}[31m",
        "\u{202e}",
        "\t\n",
        "x",
    ]);
    (
        prop::collection::vec(text.clone(), 0..4),
        prop::collection::vec(text.clone(), 0..3),
        0..ON_ENTER.len(),
        prop::collection::vec(text.clone(), 0..5),
        prop::option::of(prop::collection::vec(text, 0..3)),
    )
        .prop_map(|(command, hint, on_enter, description, alias_of)| {
            let (marker, kind) = tag(ON_ENTER[on_enter]);
            SlashRow {
                command: format!("/{}", command.concat()),
                hint: hint.concat(),
                marker: marker.to_owned(),
                kind,
                description: description.concat(),
                alias_of: alias_of.map(|parts| parts.concat()),
            }
        })
}

/// The tag as a row shows it: glyph and word, or the word alone.
fn tag_text(row: &SlashRow, unicode: bool) -> String {
    let glyph = match (row.kind, unicode) {
        (MarkerKind::Form, true) => "◉ ",
        (MarkerKind::Form, false) => "* ",
        (MarkerKind::Args, true) => "✎ ",
        (MarkerKind::Args, false) => "~ ",
        _ => "",
    };
    format!("{glyph}{}", row.marker)
}

fn check(rows: &[Row], width: usize) -> Result<(), TestCaseError> {
    for row in rows {
        let shown = row.text();
        prop_assert!(
            row.width() <= width,
            "{} wide at {}: {:?}",
            row.width(),
            width,
            shown
        );
        prop_assert!(
            !shown.ends_with(char::is_whitespace),
            "trailing space: {:?}",
            shown
        );
        for span in &row.spans {
            prop_assert!(
                !span
                    .text
                    .chars()
                    .any(|c| text::is_unsafe_char(c) || c == '\n' || c == '\t'),
                "{:?}",
                span.text
            );
        }
    }
    Ok(())
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 1000,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// Any panel at any width from 1 to 200 and any room: never more rows
    /// than the room, each row one terminal row that fits with nothing
    /// unsafe and no trailing space, the selected row always among them
    /// (highlighted, the only one), the rows shown plus the count of the
    /// rest make up every match, and from ten columns up (a one-column
    /// name, a gutter and the widest tag) every row shows its whole tag.
    /// With a row of keys the same rows are drawn, and that row under them
    /// exactly when there is room.
    #[test]
    fn any_panel_fits_its_room_and_keeps_the_selected_row_and_the_tags(
        rows in prop::collection::vec(any_row(), 0..25),
        selected in 0usize..30,
        width in 1usize..=200,
        max_rows in 0usize..15,
        unicode in any::<bool>(),
    ) {
        let total = rows.len();
        let caps = if unicode { UNICODE } else { ASCII };
        let drawn = panel_with(rows.clone(), selected, width, max_rows, caps);
        prop_assert!(drawn.len() <= max_rows);
        check(&drawn, width)?;
        if max_rows == 0 {
            prop_assert!(drawn.is_empty());
            return Ok(());
        }
        prop_assert!(!drawn.is_empty());
        if total == 0 {
            let shown = drawn[0].text();
            prop_assert!(drawn.len() == 1 && "No matching commands".starts_with(shown.trim_end_matches('.')));
            return Ok(());
        }
        // Every spelling starts with `/`, the count with `+`.
        let keyed = panel_with_keys(rows.clone(), selected, width, max_rows, caps);
        check(&keyed, width)?;
        prop_assert_eq!(texts(&keyed[..drawn.len()]), texts(&drawn));
        prop_assert_eq!(keyed.len() - drawn.len(), usize::from(drawn.len() < max_rows));
        let option_rows = drawn.iter().filter(|row| !row.text().starts_with('+')).count();
        prop_assert!(option_rows <= 10);
        prop_assert_eq!(drawn.iter().filter(|row| highlighted(row)).count(), 1);
        let hidden = total - option_rows;
        let count = drawn.iter().find(|row| row.text().starts_with('+'));
        prop_assert!(count.is_none() || drawn.last().is_some_and(|row| row.text().starts_with('+')), "the count is last");
        if width >= 40 {
            match count {
                Some(row) => {
                    let expected = format!("+{hidden} more");
                    prop_assert!(row.text().starts_with(&expected), "{:?}", row.text());
                }
                None => prop_assert!(hidden == 0 || max_rows == 1, "{} hidden, not counted", hidden),
            }
        }
        if width >= 10 {
            let selected = selected.min(total - 1);
            let start = (selected + 1).saturating_sub(option_rows).min(total - option_rows);
            for (drawn, source) in drawn.iter().zip(&rows[start..start + option_rows]) {
                let tag = tag_text(source, unicode);
                prop_assert!(drawn.text().contains(&tag), "{:?} lost its tag {:?}", drawn.text(), tag);
            }
        }
    }
}
