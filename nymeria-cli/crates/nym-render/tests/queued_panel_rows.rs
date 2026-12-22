//! The queued panel (plan m4, lane A2; behavior Q9 on the drawing side), as
//! the Python client's `rendering/queued_panel.py` draws it: up to three
//! rows `queued N: text`, oldest first, each one line cut to the width,
//! then `+K more queued`; the height the footer places it by; every row
//! fits, carries no trailing space and no control text. With less room it
//! lists fewer messages and keeps the count (D122).
//!
//! Failures are not persisted: a real regression becomes a named test.

mod transcript_support;

use nym_core::row::Row;
use nym_core::text;
use nym_render::footer::FooterCtx;
use nym_render::queued_panel::{MAX_ROWS, queued_panel_height, queued_panel_rows};
use proptest::prelude::*;
use transcript_support::{UNICODE, annotate, texts, theme};

fn panel(messages: &[&str], width: usize, max_rows: usize) -> Vec<Row> {
    panel_with(messages, true, width, max_rows)
}

fn panel_with(messages: &[&str], down_recalls: bool, width: usize, max_rows: usize) -> Vec<Row> {
    let theme = theme();
    let ctx = FooterCtx {
        width,
        theme: &theme,
        caps: UNICODE,
    };
    queued_panel_rows(messages, down_recalls, max_rows, &ctx)
}

#[test]
fn nothing_queued_draws_nothing() {
    assert_eq!(queued_panel_height(0), 0);
    assert!(panel(&[], 80, 10).is_empty());
}

#[test]
fn each_message_is_one_numbered_row_oldest_first() {
    let rows = panel(&["first message", "second message"], 80, 10);
    assert_eq!(
        texts(&rows),
        [
            "queued 1: first message",
            "queued 2: second message (Down takes them back)"
        ]
    );
    assert_eq!(
        annotate(&rows),
        concat!(
            "|[busy,b:queued 1: ][status:first message]\n",
            "|[busy,b:queued 2: ][status:second message][sep: (Down takes them back)]\n",
        ),
        "the number in the busy color, bold; the text in the status color; the key quiet"
    );
    assert_eq!(queued_panel_height(2), 2);
}

#[test]
fn past_three_messages_the_rest_are_counted_on_a_row_of_their_own() {
    let messages: Vec<String> = (1..=5).map(|n| format!("msg {n}")).collect();
    let messages: Vec<&str> = messages.iter().map(String::as_str).collect();
    let rows = panel(&messages, 80, 10);
    assert_eq!(
        texts(&rows),
        [
            "queued 1: msg 1",
            "queued 2: msg 2",
            "queued 3: msg 3",
            "+2 more queued (Down takes them back)"
        ]
    );
    assert_eq!(
        annotate(&rows[3..]),
        "|[sep:+2 more queued (Down takes them back)]\n"
    );
    assert_eq!(queued_panel_height(5), 4);
    assert_eq!(queued_panel_height(3), 3);
    assert_eq!(queued_panel_height(4), MAX_ROWS + 1);
    assert_eq!(
        texts(&panel(&messages[..4], 80, 10))[3],
        "+1 more queued (Down takes them back)"
    );
}

#[test]
fn a_long_or_multi_line_message_is_folded_to_one_row_and_cut_with_an_ellipsis() {
    let long = format!("line one\nline two\t{}", "x".repeat(200));
    let rows = panel(&[&long], 40, 10);
    assert_eq!(rows.len(), 1);
    assert_eq!(
        rows[0].text(),
        format!("queued 1: line one line two {}...", "x".repeat(9))
    );
    assert_eq!(rows[0].width(), 40);
}

#[test]
fn wide_characters_are_cut_by_the_columns_they_take() {
    // Each of these takes two columns: 10 label columns leave 11, so four
    // fit with the ellipsis after them (eleven would split the fifth).
    let rows = panel(&["日本語のテキストです"], 21, 10);
    assert_eq!(rows[0].text(), "queued 1: 日本語の...");
    assert!(rows[0].width() <= 21);
}

#[test]
fn server_and_user_text_is_cleaned_before_it_is_drawn() {
    let hostile = "ok\u{1b}]52;c;AAAA\u{7}\u{1b}[2Jgone\u{202e}rtl\r\nnext";
    let rows = panel(&[hostile], 80, 10);
    let shown = rows[0].text();
    assert!(!shown.chars().any(text::is_unsafe_char), "{shown:?}");
    assert!(shown.starts_with("queued 1: ok"), "{shown:?}");
    assert!(
        shown.ends_with("gonertl next (Down takes it back)"),
        "{shown:?}"
    );
}

#[test]
fn short_of_room_fewer_messages_show_and_the_count_stays() {
    let messages = ["a", "b", "c", "d", "e"];
    assert_eq!(
        texts(&panel(&messages, 80, 3)),
        [
            "queued 1: a",
            "queued 2: b",
            "+3 more queued (Down takes them back)"
        ]
    );
    assert_eq!(
        texts(&panel(&messages, 80, 2)),
        ["queued 1: a", "+4 more queued (Down takes them back)"]
    );
    assert_eq!(
        texts(&panel(&messages, 80, 1)),
        ["queued 1: a (Down takes them back)"],
        "one row: the next message beats the count"
    );
    assert!(panel(&messages, 80, 0).is_empty());
    assert_eq!(
        texts(&panel(&messages[..3], 80, 2)),
        ["queued 1: a", "+2 more queued (Down takes them back)"]
    );
    assert_eq!(
        texts(&panel(&messages[..3], 80, 3)),
        [
            "queued 1: a",
            "queued 2: b",
            "queued 3: c (Down takes them back)"
        ],
        "three fit without a count"
    );
}

#[test]
fn the_key_that_takes_them_back_gives_way_to_the_message() {
    // Ten columns of label, sixteen for the message, 21 for the key.
    let one = ["also check the logs of the second host"];
    assert_eq!(
        texts(&panel(&one, 47, 10)),
        ["queued 1: also check th... (Down takes it back)"]
    );
    assert_eq!(
        texts(&panel(&one, 46, 10)),
        ["queued 1: also check the logs of the second..."],
        "one column less: the message has the row to itself"
    );
    let many = ["a", "b", "c", "d"];
    assert_eq!(
        texts(&panel(&many, 37, 10))[3],
        "+1 more queued (Down takes them back)"
    );
    assert_eq!(texts(&panel(&many, 36, 10))[3], "+1 more queued");
}

/// Down moves in the form or the slash panel below it, or through the
/// history: the same rows, with no key named.
#[test]
fn the_key_is_named_only_while_it_takes_them_back() {
    let drawn = |messages: &[&str]| texts(&panel_with(messages, false, 80, 10));
    assert_eq!(drawn(&["one"]), ["queued 1: one"]);
    assert_eq!(drawn(&["one", "two"]), ["queued 1: one", "queued 2: two"]);
    assert_eq!(
        drawn(&["a", "b", "c", "d"]),
        [
            "queued 1: a",
            "queued 2: b",
            "queued 3: c",
            "+1 more queued"
        ]
    );
}

#[test]
fn a_blank_message_still_takes_its_row() {
    assert_eq!(
        texts(&panel(&["  \n "], 80, 10)),
        ["queued 1:  (Down takes it back)"]
    );
}

proptest! {
    #![proptest_config(ProptestConfig {
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    #[test]
    fn every_row_fits_ends_clean_and_the_height_is_what_is_drawn(
        messages in prop::collection::vec(any::<String>(), 0..8),
        down_recalls in any::<bool>(),
        width in 1_usize..60,
        max_rows in 0_usize..6,
    ) {
        let messages: Vec<&str> = messages.iter().map(String::as_str).collect();
        let rows = panel_with(&messages, down_recalls, width, max_rows);
        prop_assert_eq!(rows.len(), queued_panel_height(messages.len()).min(max_rows));
        for row in &rows {
            let shown = row.text();
            prop_assert!(row.width() <= width, "{:?} wider than {}", shown, width);
            prop_assert!(!shown.ends_with(char::is_whitespace), "{:?}", shown);
            prop_assert!(!shown.chars().any(|c| text::is_unsafe_char(c) || c == '\n' || c == '\t'), "{:?}", shown);
        }
    }
}
