//! The form panel (plan m3, lane R item 2; the drawing side of expected
//! behaviors 16 to 22) as the Python client's `rendering/form_panel.py`
//! draws it: the title with the cursor's place, the step rail, the filter
//! line, radio and checkbox rows with their marks, `current` and meta, a
//! scroll window with counts above and below, the instruction row of a
//! text step, an action's line, the footer keys and the frozen busy look.
//! Every row fits at every width with no server control text; with less
//! room the panel gives way in a stated order (D92).
//!
//! Failures are not persisted: a real regression becomes a named test.

mod transcript_support;

use nym_core::row::{Color, Row};
use nym_core::text;
use nym_render::RenderCaps;
use nym_render::footer::FooterCtx;
use nym_render::form_panel::{
    FormBody, FormFilter, FormList, FormOptionView, FormText, FormView, form_panel_rows,
};
use proptest::prelude::*;
use transcript_support::{ASCII, UNICODE, annotate, texts, theme};

fn draw(view: &FormView, width: usize, max_rows: usize) -> Vec<Row> {
    draw_with(view, width, max_rows, UNICODE)
}

fn draw_with(view: &FormView, width: usize, max_rows: usize, caps: RenderCaps) -> Vec<Row> {
    let theme = theme();
    let ctx = FooterCtx {
        width,
        theme: &theme,
        caps,
    };
    form_panel_rows(view, max_rows, &ctx)
}

fn option(label: &str, meta: &str) -> FormOptionView {
    FormOptionView {
        label: label.to_owned(),
        meta: meta.to_owned(),
        ..FormOptionView::default()
    }
}

fn tabs(labels: &[&str]) -> Vec<String> {
    labels.iter().map(|label| (*label).to_owned()).collect()
}

fn model_form() -> FormView {
    FormView {
        title: "Model".to_owned(),
        tabs: tabs(&["Provider", "Model", "Effort"]),
        active_tab: 1,
        body: FormBody::List(FormList {
            checkbox: false,
            filter: Some(FormFilter {
                text: "son".to_owned(),
                placeholder: String::new(),
            }),
            options: vec![
                FormOptionView {
                    current: true,
                    ..option("claude-opus-5", "deep")
                },
                option("claude-sonnet-5", "fast"),
                FormOptionView {
                    description: "used when meta is empty".to_owned(),
                    ..option("gpt-5", "")
                },
            ],
            cursor: 1,
        }),
        footer_hint: String::new(),
        busy: false,
        waiting_for: None,
    }
}

fn numbered(count: usize, cursor: usize) -> FormView {
    FormView {
        title: "Pick".to_owned(),
        tabs: tabs(&["One", "Two"]),
        active_tab: 0,
        body: FormBody::List(FormList {
            checkbox: false,
            filter: Some(FormFilter::default()),
            options: (0..count)
                .map(|index| option(&format!("item {index:02}"), ""))
                .collect(),
            cursor,
        }),
        footer_hint: String::new(),
        busy: false,
        waiting_for: None,
    }
}

fn text_step(typed_chars: usize, busy: bool, steps: usize) -> FormView {
    FormView {
        title: "Log in".to_owned(),
        tabs: tabs(&["Start", "Callback", "Done"][..steps]),
        active_tab: steps - 1,
        body: FormBody::Text(FormText {
            label: "Callback URL".to_owned(),
            placeholder: "http://localhost/cb?code=...".to_owned(),
            instruction: String::new(),
            secret: false,
            typed_chars,
        }),
        footer_hint: String::new(),
        busy,
        waiting_for: None,
    }
}

fn action(description: &str, busy: bool, steps: usize) -> FormView {
    FormView {
        title: "Token".to_owned(),
        tabs: tabs(&["Show", "Revoke"][..steps]),
        active_tab: steps - 1,
        body: FormBody::Action {
            description: description.to_owned(),
        },
        footer_hint: String::new(),
        busy,
        waiting_for: None,
    }
}

/// Whether a row is drawn on the selection color.
fn highlighted(row: &Row) -> bool {
    row.spans.iter().any(|span| span.style.bg != Color::Default)
}

#[test]
fn a_radio_list_shows_its_title_rail_filter_rows_and_keys() {
    let rows = draw(&model_form(), 60, 20);
    assert_eq!(
        annotate(&rows),
        concat!(
            "|[accent,b:Model  (2/3)]\n",
            "|[status: Provider ]  [accent,b,on border: Model ]  [status: Effort]\n",
            "|[status:Filter: ][status:son]\n",
            "|[accent,b:  ◉ claude-opus-5]    [status:deep]\n",
            "|[accent,b,on border:› ○ claude-sonnet-5][status,on border:  ][status,on border:fast]\n",
            "|[accent,b:  ○ gpt-5]            [status:used when meta is empty]\n",
            "|[sep:↑↓ move · Enter set · Esc close]\n",
        ),
        "the mark is the value set now, the caret the cursor; meta, else the description"
    );
}

#[test]
fn checkbox_rows_show_their_toggles_and_the_space_key() {
    let mut view = model_form();
    view.tabs.clear();
    view.body = FormBody::List(FormList {
        checkbox: true,
        filter: None,
        options: vec![
            FormOptionView {
                checked: true,
                current: false,
                ..option("bash", "")
            },
            FormOptionView {
                checked: false,
                current: true,
                ..option("web_search", "")
            },
        ],
        cursor: 0,
    });
    assert_eq!(
        texts(&draw(&view, 60, 20)),
        [
            "Model  (1/2)",
            "› [x] bash",
            "  [ ] web_search",
            "↑↓ move · Space toggle · Enter set · Esc close"
        ],
        "one tab: no rail; no search field: no filter line"
    );
}

/// A menu's rows as the server sends them: how a row is typed, and what it
/// does.
fn menu() -> FormView {
    let row = |label: &str, meta: &str, description: &str| FormOptionView {
        description: description.to_owned(),
        ..option(label, meta)
    };
    FormView {
        title: "/hooks".to_owned(),
        body: FormBody::List(FormList {
            options: vec![
                row("enable", "<id>", "Turn a hook on"),
                row("log", "[id] [--limit N]", "Show what the hooks did"),
                row("templates", "", "List the bundled templates"),
                row(
                    "edit",
                    "<id> [--matcher A|B] [--event EVENT]",
                    "Change a hook",
                ),
            ],
            ..FormList::default()
        }),
        footer_hint: "keys".to_owned(),
        ..FormView::default()
    }
}

#[test]
fn a_row_says_how_it_is_typed_and_what_it_does_when_there_is_room_for_both() {
    assert_eq!(
        texts(&draw(&menu(), 90, 20)),
        [
            "/hooks  (1/4)",
            "› ○ enable      <id>                      Turn a hook on",
            "  ○ log         [id] [--limit N]          Show what the hooks did",
            "  ○ templates                             List the bundled templates",
            "  ○ edit        <id> [--matcher A|B] [--event EVENT]  Change a hook",
            "keys"
        ],
        "one column for each; a longer usage pushes its own description only"
    );
    assert_eq!(
        texts(&draw(&menu(), 50, 20))[1..5],
        [
            "› ○ enable      <id>",
            "  ○ log         [id] [--limit N]",
            "  ○ templates   List the bundled templates",
            "  ○ edit        <id> [--matcher A|B] [--event E...",
        ],
        "no room for both: the usage, else the description"
    );
}

#[test]
fn the_active_tab_has_brackets_where_its_color_may_not_show() {
    let rail = |caps| draw_with(&model_form(), 60, 20, caps).remove(1).text();
    assert_eq!(rail(UNICODE), " Provider    Model    Effort");
    let no_color = RenderCaps {
        color: false,
        ..UNICODE
    };
    assert_eq!(rail(no_color), " Provider   [Model]   Effort");
    assert_eq!(rail(ASCII), " Provider   [Model]   Effort");
}

#[test]
fn a_search_field_shows_its_placeholder_until_something_is_typed() {
    let mut view = numbered(2, 0);
    let FormBody::List(list) = &mut view.body else {
        unreachable!()
    };
    list.filter = Some(FormFilter {
        text: String::new(),
        placeholder: "Filter models…".to_owned(),
    });
    assert_eq!(
        annotate(&draw(&view, 40, 20)[2..3]),
        "|[sep:Filter models…]\n",
        "alone: it says what the row is for itself"
    );
    let FormBody::List(list) = &mut view.body else {
        unreachable!()
    };
    list.filter = Some(FormFilter {
        text: "son".to_owned(),
        placeholder: "Filter models…".to_owned(),
    });
    assert_eq!(
        annotate(&draw(&view, 40, 20)[2..3]),
        "|[status:Filter: ][status:son]\n"
    );
    let FormBody::List(list) = &mut view.body else {
        unreachable!()
    };
    list.filter = Some(FormFilter::default());
    assert_eq!(
        annotate(&draw(&view, 40, 20)[2..3]),
        "|[sep:Type to filter]\n"
    );
}

#[test]
fn a_text_step_points_up_at_the_composer_and_says_only_how_much_was_typed() {
    assert_eq!(
        annotate(&draw(&text_step(0, false, 2), 60, 20)),
        concat!(
            "|[accent,b:Log in]\n",
            "|[status: Start ]  [accent,b,on border: Callback ]\n",
            "|[status:↑ ][sep:type or paste above · e.g. http://localhost/cb?code=...]\n",
            "|[sep:←→ move · Tab step · Enter submit · Esc close]\n",
        )
    );
    assert_eq!(
        texts(&draw(&text_step(1, false, 1), 60, 20)),
        ["Log in", "↑ 1 char entered", "Enter submit · Esc close"],
        "one step: nothing to step between"
    );
    assert_eq!(
        texts(&draw(&text_step(412, false, 1), 60, 20))[1],
        "↑ 412 chars entered"
    );
    // A question of this client's own says what is asked for.
    let mut own = text_step(0, false, 1);
    let FormBody::Text(text) = &mut own.body else {
        unreachable!()
    };
    text.instruction = "type or paste the address above · Enter alone keeps it".to_owned();
    assert_eq!(
        texts(&draw(&own, 60, 20))[1],
        "↑ type or paste the address above · Enter alone keeps it"
    );
    assert_eq!(
        texts(&draw_with(&own, 60, 20, ASCII))[1],
        "^ type or paste the address above - Enter alone keeps it"
    );
}

#[test]
fn a_submitted_step_is_frozen_and_says_it_is_working() {
    assert_eq!(
        texts(&draw(&text_step(12, true, 2), 60, 20)),
        [
            "Log in",
            " Start    Callback ",
            "↑ 12 chars entered · sent, working…",
            "Esc hide (it still finishes)"
        ]
    );
    assert_eq!(
        texts(&draw(&text_step(0, true, 2), 60, 20))[2],
        "↑ sent, working…"
    );
    let mut list = model_form();
    list.busy = true;
    list.footer_hint = "Server keys".to_owned();
    assert_eq!(
        texts(&draw(&list, 60, 20)).last().map(String::as_str),
        Some("Working… · Esc hide (it still finishes)"),
        "the busy footer wins over the server's"
    );
}

/// A step that was not sent never says it was, whatever it holds, and says
/// that Escape drops it (`hide` is for one that has left).
#[test]
fn a_step_waiting_behind_a_command_says_what_it_waits_for_and_that_esc_drops_it() {
    let waiting = |mut view: FormView| {
        view.busy = true;
        view.waiting_for = Some("/status".to_owned());
        view
    };
    assert_eq!(
        texts(&draw(&waiting(text_step(12, false, 2)), 60, 20)),
        [
            "Log in",
            " Start    Callback ",
            "↑ 12 chars entered · not sent yet",
            "waiting for /status · Esc drops it"
        ]
    );
    // Never `Press Enter to run`: Enter was pressed.
    assert_eq!(
        texts(&draw(&waiting(action("", false, 1)), 60, 20)),
        [
            "Token",
            "▸ not sent yet",
            "waiting for /status · Esc drops it"
        ]
    );
    let mut list = waiting(model_form());
    list.footer_hint = "Server keys".to_owned();
    assert_eq!(
        texts(&draw(&list, 60, 20)).last().map(String::as_str),
        Some("waiting for /status · Esc drops it"),
        "it wins over the server's footer too"
    );
    assert_eq!(
        texts(&draw_with(&list, 60, 20, ASCII))
            .last()
            .map(String::as_str),
        Some("waiting for /status - Esc drops it")
    );
}

#[test]
fn an_action_step_says_what_enter_runs() {
    assert_eq!(
        annotate(&draw(&action("Revoke the token now", false, 2), 60, 20)),
        concat!(
            "|[accent,b:Token]\n",
            "|[status: Show ]  [accent,b,on border: Revoke ]\n",
            "|[status:▸ ][sep:Revoke the token now]\n",
            "|[sep:←→ step · Enter run · Esc close]\n",
        )
    );
    assert_eq!(
        texts(&draw(&action("", false, 1), 60, 20)),
        ["Token", "▸ Press Enter to run", "Enter run · Esc close"]
    );
    assert_eq!(
        texts(&draw(&action("Revoke", true, 1), 60, 20))[1],
        "▸ sent, working…"
    );
}

#[test]
fn the_servers_footer_is_drawn_instead_of_the_default_keys() {
    let mut view = model_form();
    view.footer_hint = "Enter picks · Esc keeps the current model".to_owned();
    assert_eq!(
        texts(&draw(&view, 60, 20)).last().map(String::as_str),
        Some("Enter picks · Esc keeps the current model")
    );
}

#[test]
fn more_than_ten_options_scroll_with_counts_above_and_below() {
    let rows = texts(&draw(&numbered(15, 12), 60, 20));
    assert_eq!(rows[0], "Pick  (13/15)");
    assert_eq!(rows[3], "  ○ item 03");
    assert_eq!(
        rows[12], "› ○ item 12",
        "the cursor's row is the last one shown"
    );
    assert_eq!(rows[13], "↑ 3 more above · ↓ 2 more below");
    let rows = texts(&draw(&numbered(15, 0), 60, 20));
    assert_eq!(rows[3], "› ○ item 00");
    assert_eq!(rows[13], "↓ 5 more below", "nothing above, so only below");
    assert_eq!(rows.len(), 15);
    let rows = texts(&draw(&numbered(15, 99), 60, 20));
    assert_eq!(
        rows[0], "Pick  (15/15)",
        "a cursor past the end is the last row"
    );
    assert_eq!(rows[13], "↑ 5 more above");
}

#[test]
fn a_filter_that_leaves_nothing_says_no_matches() {
    let rows = draw(&numbered(0, 0), 40, 20);
    assert_eq!(
        annotate(&rows),
        concat!(
            "|[accent,b:Pick  (0/0)]\n",
            "|[accent,b,on border: One ]  [status: Two]\n",
            "|[sep:Type to filter]\n",
            "|[sep:No matches]\n",
            "|[sep:↑↓ move · Enter set · Esc close]\n",
        )
    );
}

#[test]
fn with_less_room_the_panel_gives_way_in_its_order() {
    // The order: option rows narrow around the cursor's row, then the
    // footer, the rail, the counts, the filter line and the title go; the
    // cursor's row goes never (D92).
    let view = numbered(15, 7);
    let at = |room: usize| texts(&draw(&view, 60, room));
    assert_eq!(at(15).len(), 15, "room for all of it");
    assert_eq!(
        at(10),
        [
            "Pick  (8/15)",
            " One    Two",
            "Type to filter",
            "  ○ item 03",
            "  ○ item 04",
            "  ○ item 05",
            "  ○ item 06",
            "› ○ item 07",
            "↑ 3 more above · ↓ 7 more below",
            "↑↓ move · Enter set · Esc close",
        ]
    );
    assert_eq!(
        at(6),
        [
            "Pick  (8/15)",
            " One    Two",
            "Type to filter",
            "› ○ item 07",
            "↑ 7 more above · ↓ 7 more below",
            "↑↓ move · Enter set · Esc close",
        ]
    );
    assert_eq!(
        at(5),
        [
            "Pick  (8/15)",
            " One    Two",
            "Type to filter",
            "› ○ item 07",
            "↑ 7 more above · ↓ 7 more below",
        ],
        "the footer first"
    );
    assert_eq!(
        at(4),
        [
            "Pick  (8/15)",
            "Type to filter",
            "› ○ item 07",
            "↑ 7 more above · ↓ 7 more below",
        ],
        "then the rail"
    );
    assert_eq!(
        at(3),
        ["Pick  (8/15)", "Type to filter", "› ○ item 07"],
        "then the counts"
    );
    assert_eq!(at(2), ["Pick  (8/15)", "› ○ item 07"], "then the filter");
    assert_eq!(at(1), ["› ○ item 07"], "then the title");
    assert!(at(0).is_empty());

    let text = text_step(3, false, 2);
    assert_eq!(
        texts(&draw(&text, 60, 1)),
        ["↑ 3 chars entered"],
        "a text step's instruction goes last"
    );
    let run = action("Revoke", false, 2);
    assert_eq!(texts(&draw(&run, 60, 1)), ["▸ Revoke"]);
    assert_eq!(texts(&draw(&run, 60, 2)), ["Token", "▸ Revoke"]);
}

#[test]
fn ascii_terminals_get_ascii_marks_arrows_and_keys() {
    let rows = texts(&draw_with(&numbered(15, 12), 60, 20, ASCII));
    assert_eq!(rows[12], "> ( ) item 12");
    assert_eq!(rows[13], "^ 3 more above - v 2 more below");
    assert_eq!(rows[14], "Up/Down move - Enter set - Esc close");
    let rows = texts(&draw_with(&model_form(), 60, 20, ASCII));
    assert_eq!(rows[3], "  (*) claude-opus-5    deep");
    let rows = texts(&draw_with(&text_step(0, false, 2), 60, 20, ASCII));
    assert_eq!(
        rows[2],
        "^ type or paste above - e.g. http://localhost/cb?code=..."
    );
    assert_eq!(
        rows[3],
        "Left/Right move - Tab step - Enter submit - Esc close"
    );
    let rows = texts(&draw_with(&action("", true, 2), 60, 20, ASCII));
    assert_eq!(
        rows[2..],
        ["> sent, working...", "Esc hide (it still finishes)"]
    );
}

#[test]
fn a_footer_handed_over_in_unicode_is_spelled_out_on_an_ascii_terminal() {
    let footer = |hint: &str, caps| {
        let mut view = model_form();
        view.footer_hint = hint.to_owned();
        texts(&draw_with(&view, 80, 20, caps)).pop().unwrap()
    };
    let tabbed = "←→ tab · Enter apply · Esc cancel";
    assert_eq!(
        footer(tabbed, ASCII),
        "Left/Right tab - Enter apply - Esc cancel"
    );
    assert_eq!(footer(tabbed, UNICODE), tabbed);
    assert_eq!(
        footer("↑↓ move · wait… · Esc close", ASCII),
        "Up/Down move - wait... - Esc close"
    );
    // A character this panel has no word for.
    assert_eq!(
        footer("⏎ garder · Esc fermé", ASCII),
        "? garder - Esc ferm?"
    );
}

#[test]
fn server_text_in_the_form_is_cleaned_before_it_is_drawn() {
    let dirty = |word: &str| format!("{word}\u{1b}[2J\u{202e}\u{1b}]8;;https://evil.example\u{7}");
    let view = FormView {
        title: dirty("Title"),
        tabs: vec![dirty("Tab"), "B\nC".to_owned()],
        active_tab: 0,
        body: FormBody::List(FormList {
            checkbox: false,
            filter: Some(FormFilter {
                text: dirty("find"),
                placeholder: String::new(),
            }),
            options: vec![FormOptionView {
                label: dirty("label"),
                meta: dirty("meta"),
                description: dirty("desc"),
                current: true,
                checked: false,
            }],
            cursor: 0,
        }),
        footer_hint: dirty("keys"),
        busy: false,
        waiting_for: None,
    };
    let rows = draw(&view, 60, 20);
    assert_eq!(
        texts(&rows),
        [
            "Title  (1/1)",
            " Tab    B C",
            "Filter: find",
            "› ◉ label       meta  desc",
            "keys"
        ]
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
fn panels_render_as_reviewed() {
    let mut checkbox = model_form();
    checkbox.body = FormBody::List(FormList {
        checkbox: true,
        filter: None,
        options: vec![
            FormOptionView {
                checked: true,
                ..option("bash", "run shell commands")
            },
            option("web_search", "search the web"),
        ],
        cursor: 1,
    });
    let cases = [
        ("radio list with a filter", model_form()),
        ("checkbox list", checkbox),
        ("scrolled list", numbered(15, 12)),
        ("text step", text_step(0, false, 2)),
        ("text step submitted", text_step(40, true, 2)),
        ("action", action("Revoke the token now", false, 2)),
    ];
    for (caps, name) in [(UNICODE, "unicode"), (ASCII, "ascii")] {
        let mut out = String::new();
        for width in [40, 80, 120] {
            for (case, view) in &cases {
                out.push_str(&format!("== width {width}: {case} ==\n"));
                out.push_str(&annotate(&draw_with(view, width, 20, caps)));
            }
        }
        insta::assert_snapshot!(format!("form_panel_{name}"), out);
    }
}

fn any_text() -> impl Strategy<Value = String> {
    prop::collection::vec(
        prop::sample::select(vec![
            "",
            "word",
            " ",
            "日本語のテキスト",
            "🙂",
            "\u{1b}[31m",
            "\u{202e}",
            "\t\n",
            "a-long-unbroken-label-that-keeps-going-and-going",
        ]),
        0..5,
    )
    .prop_map(|parts| parts.concat())
}

fn any_view() -> impl Strategy<Value = FormView> {
    let list = (
        any::<bool>(),
        prop::option::of((any_text(), any_text())),
        prop::collection::vec(
            (
                any_text(),
                any_text(),
                any_text(),
                any::<bool>(),
                any::<bool>(),
            ),
            0..16,
        ),
        0usize..20,
    )
        .prop_map(|(checkbox, filter, options, cursor)| {
            FormBody::List(FormList {
                checkbox,
                filter: filter.map(|(text, placeholder)| FormFilter { text, placeholder }),
                options: options
                    .into_iter()
                    .map(
                        |(label, meta, description, current, checked)| FormOptionView {
                            label,
                            meta,
                            description,
                            current,
                            checked,
                        },
                    )
                    .collect(),
                cursor,
            })
        });
    let words = (any_text(), any_text(), any_text());
    let text = (words, any::<bool>(), prop_oneof![Just(0), 0usize..5000]).prop_map(
        |((label, placeholder, instruction), secret, typed_chars)| {
            FormBody::Text(FormText {
                label,
                placeholder,
                instruction,
                secret,
                typed_chars,
            })
        },
    );
    let run = any_text().prop_map(|description| FormBody::Action { description });
    (
        any_text(),
        prop::collection::vec(any_text(), 0..6),
        0usize..8,
        prop_oneof![3 => list, 1 => text, 1 => run],
        any_text(),
        any::<bool>(),
        prop::option::of(any_text()),
    )
        .prop_map(
            |(title, tabs, active_tab, body, footer_hint, busy, waiting_for)| FormView {
                title,
                tabs,
                active_tab,
                body,
                footer_hint,
                busy,
                waiting_for,
            },
        )
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 1000,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// Any form at any width from 1 to 200 and any room: never more rows
    /// than the room, each one terminal row that fits with nothing unsafe,
    /// a trailing space only where it shows (a background), and the body's
    /// last row standing (the cursor's row, `No matches`, a text step's
    /// instruction or an action's line) whenever there is a row at all.
    #[test]
    fn any_form_fits_its_room_and_keeps_its_last_row(
        view in any_view(),
        width in 1usize..=200,
        room in 0usize..20,
        unicode in any::<bool>(),
    ) {
        let caps = if unicode { UNICODE } else { ASCII };
        let rows = draw_with(&view, width, room, caps);
        prop_assert!(rows.len() <= room);
        for row in &rows {
            let shown = row.text();
            prop_assert!(row.width() <= width, "{} wide at {}: {:?}", row.width(), width, shown);
            if shown.ends_with(char::is_whitespace) {
                prop_assert!(row.spans.last().is_some_and(|span| span.style.bg != Color::Default), "{:?}", shown);
            }
            for span in &row.spans {
                prop_assert!(
                    !span.text.chars().any(|c| text::is_unsafe_char(c) || c == '\n' || c == '\t'),
                    "{:?}", span.text
                );
            }
        }
        if room == 0 {
            prop_assert!(rows.is_empty());
            return Ok(());
        }
        prop_assert!(!rows.is_empty());
        let lead = |glyph: &str, ascii: &str| {
            let wanted = if unicode { glyph } else { ascii };
            // With no room for any of the body (a wide character in the one
            // column left), the row is the glyph alone, its space dropped.
            rows.iter().any(|row| {
                let shown = row.text();
                shown.starts_with(wanted)
                    || shown == wanted.trim_end()
                    || (width < wanted.len() + 1 && !shown.is_empty())
            })
        };
        match &view.body {
            FormBody::List(list) if list.options.is_empty() => {
                prop_assert!(rows.iter().any(|row| "No matches".starts_with(row.text().trim_end_matches('.'))));
            }
            FormBody::List(_) => {
                let selected = rows.iter().filter(|row| highlighted(row) && (row.text().starts_with("›") || row.text().starts_with('>'))).count();
                prop_assert_eq!(selected, 1, "the cursor's row: {:?}", texts(&rows));
            }
            FormBody::Text(_) => prop_assert!(lead("↑ ", "^ ")),
            FormBody::Action { .. } => prop_assert!(lead("▸ ", "> ")),
        }
    }
}
