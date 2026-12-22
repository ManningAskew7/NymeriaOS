//! The engine's real bytes, checked on a terminal emulator.
//!
//! Each test states an outcome a user could observe: what is on screen, what
//! scrolling back shows, and what selecting and copying returns.

use nym_core::row::{Attrs, Color, Row, Span, Style, soft_wrap_line};
use nym_term::caps::{Reflow, TerminalInfo};
use nym_term::engine::{Caret, Engine, Size, fresh_line};
use nym_testkit::emu::{Emu, trailing_space_before_break};
use proptest::prelude::*;

/// An engine and the terminal it writes to.
struct Rig {
    engine: Engine,
    emu: Emu,
}

impl Rig {
    fn new(columns: u16, rows: u16) -> Self {
        Self::with_info(columns, rows, TerminalInfo::modern())
    }

    fn with_info(columns: u16, rows: u16, info: TerminalInfo) -> Self {
        Self {
            engine: Engine::new(info, Size { columns, rows }),
            emu: Emu::new(usize::from(columns), usize::from(rows)),
        }
    }

    fn frame(&mut self, commits: &[Row], live: &[Row], caret: Option<Caret>) {
        let frame = self.engine.frame(commits, live, caret);
        self.emu.feed(&frame.bytes);
    }

    /// Resizes the terminal first and tells the engine afterwards, which is
    /// the order things happen in for a real window. The terminal is taken
    /// to have drawn every earlier frame before it resized.
    fn resize(&mut self, columns: u16, rows: u16) {
        self.resize_with(columns, rows, true);
    }

    fn resize_with(&mut self, columns: u16, rows: u16, settled: bool) {
        self.emu.resize(usize::from(columns), usize::from(rows));
        self.engine.resize(Size { columns, rows }, settled);
    }

    fn replay(&mut self, transcript: &[Row], live: &[Row], caret: Option<Caret>) {
        let frame = self.engine.replay(transcript, live, caret);
        self.emu.feed(&frame.bytes);
    }

    fn erase_live(&mut self) {
        let frame = self.engine.erase_live();
        self.emu.feed(&frame.bytes);
    }
}

fn rows(texts: &[&str]) -> Vec<Row> {
    texts.iter().map(|text| Row::plain(*text)).collect()
}

fn footer(tag: &str) -> Vec<Row> {
    rows(&[&format!("status {tag}"), ">", "hint"])
}

const CARET: Option<Caret> = Some(Caret { row: 1, column: 2 });

#[test]
fn first_frame_paints_the_live_region_at_the_cursor_and_places_the_caret() {
    let mut rig = Rig::new(20, 10);
    rig.emu.feed(b"$ nym\r\n");
    rig.frame(&[], &footer("a"), CARET);
    assert_eq!(rig.emu.all_text(), ["$ nym", "status a", ">", "hint"]);
    assert_eq!(rig.emu.cursor(), (2, 2));
    assert!(rig.emu.cursor_visible());
}

#[test]
fn commits_go_above_the_live_region_and_the_region_moves_down() {
    let mut rig = Rig::new(20, 10);
    rig.frame(&[], &footer("a"), CARET);
    rig.frame(&rows(&["hello", "world"]), &footer("b"), CARET);
    assert_eq!(
        rig.emu.all_text(),
        ["hello", "world", "status b", ">", "hint"]
    );
    assert_eq!(rig.emu.cursor(), (3, 2));
}

#[test]
fn commits_scroll_into_scrollback_once_the_screen_is_full() {
    let mut rig = Rig::new(20, 6);
    rig.frame(&[], &footer("a"), CARET);
    let lines: Vec<String> = (0..20).map(|n| format!("line {n}")).collect();
    let line_refs: Vec<&str> = lines.iter().map(String::as_str).collect();
    for chunk in line_refs.chunks(3) {
        rig.frame(&rows(chunk), &footer("b"), CARET);
    }
    let mut expected = lines.clone();
    expected.extend(["status b".to_string(), ">".to_string(), "hint".to_string()]);
    assert_eq!(rig.emu.all_text(), expected);
    assert_eq!(
        rig.emu.screen_text(),
        ["line 17", "line 18", "line 19", "status b", ">", "hint"]
    );
    assert_eq!(rig.emu.history_len(), 17);
}

#[test]
fn a_commit_taller_than_the_screen_lands_whole_in_scrollback() {
    let mut rig = Rig::new(20, 5);
    rig.frame(&[], &footer("a"), CARET);
    let lines: Vec<String> = (0..40).map(|n| format!("row {n}")).collect();
    let commit: Vec<Row> = lines.iter().map(Row::plain).collect();
    rig.frame(&commit, &footer("b"), CARET);
    let text = rig.emu.all_text();
    assert_eq!(text[..40], lines[..]);
    assert_eq!(text[40..], ["status b", ">", "hint"]);
}

#[test]
fn unchanged_live_rows_are_not_rewritten() {
    let mut rig = Rig::new(20, 10);
    rig.frame(&[], &rows(&["status", "> a", "hint"]), CARET);
    let before = rig.emu.raw().len();
    rig.frame(
        &[],
        &rows(&["status", "> ab", "hint"]),
        Some(Caret { row: 1, column: 4 }),
    );
    let delta = String::from_utf8_lossy(&rig.emu.raw()[before..]).into_owned();
    assert!(delta.contains("> ab"));
    assert!(
        !delta.contains("status") && !delta.contains("hint"),
        "only the changed row: {delta:?}"
    );
    assert_eq!(rig.emu.screen_text()[..3], ["status", "> ab", "hint"]);
    assert_eq!(rig.emu.cursor(), (1, 4));
}

#[test]
fn a_frame_that_changes_nothing_writes_nothing() {
    // A console that paces its drawing would make the next frame wait for it.
    let size = Size {
        columns: 40,
        rows: 10,
    };
    let mut engine = Engine::new(TerminalInfo::modern(), size);
    let live = rows(&["status", "> hi"]);
    let caret = |column| Some(Caret { row: 1, column });
    let first = engine.frame(&[], &live, caret(4));
    assert!(!first.bytes.is_empty());
    let same = engine.frame(&[], &live, caret(4));
    assert!(same.bytes.is_empty(), "{same:?}");
    assert_eq!(same.cursor_row, first.cursor_row);
    // The caret alone is a change: where it is, and whether it shows.
    for change in [caret(3), None] {
        assert!(!engine.frame(&[], &live, change).bytes.is_empty());
        assert!(engine.frame(&[], &live, change).bytes.is_empty());
    }
    // So is a window of another size, a commit, and a terminal that another
    // program or a replay has had since.
    engine.resize(size, true);
    assert!(!engine.frame(&[], &live, None).bytes.is_empty());
    assert!(!engine.frame(&rows(&["said"]), &live, None).bytes.is_empty());
    assert!(!engine.replay(&[], &live, None).bytes.is_empty());
    let _ = engine.erase_live();
    engine.resume_after_handoff();
    assert!(!engine.frame(&[], &live, None).bytes.is_empty());
    let _ = engine.erase_live();
    assert!(
        !engine.frame(&[], &[], None).bytes.is_empty(),
        "nothing to show, but the caret is still to be hidden"
    );
}

#[test]
fn a_live_row_that_gets_shorter_leaves_no_leftover_characters() {
    let mut rig = Rig::new(20, 10);
    rig.frame(&[], &rows(&["a long status line", ">"]), CARET);
    rig.frame(&[], &rows(&["short", ">"]), CARET);
    assert_eq!(rig.emu.screen_text()[..2], ["short", ">"]);
}

#[test]
fn the_region_grows_at_the_bottom_of_the_screen_by_scrolling() {
    let mut rig = Rig::new(20, 6);
    rig.frame(
        &rows(&["one", "two", "three"]),
        &rows(&["status", ">"]),
        CARET,
    );
    // Fill the screen, then open a panel that needs three more rows.
    rig.frame(&rows(&["four"]), &rows(&["status", ">"]), CARET);
    assert_eq!(
        rig.emu.screen_text(),
        ["one", "two", "three", "four", "status", ">"]
    );
    rig.frame(
        &[],
        &rows(&["status", "> /", "panel 1", "panel 2", "panel 3"]),
        CARET,
    );
    assert_eq!(
        rig.emu.screen_text(),
        ["four", "status", "> /", "panel 1", "panel 2", "panel 3"]
    );
    assert_eq!(
        rig.emu.all_text()[..3],
        ["one", "two", "three"],
        "nothing was overwritten"
    );
    assert_eq!(rig.emu.cursor(), (2, 2));
}

#[test]
fn a_shrinking_footer_stays_at_the_bottom_and_commits_fill_the_gap() {
    let mut rig = Rig::new(20, 6);
    rig.frame(
        &rows(&["one", "two", "three", "four"]),
        &rows(&["status", ">"]),
        CARET,
    );
    rig.frame(&[], &rows(&["status", "> /", "panel 1", "panel 2"]), CARET);
    assert_eq!(
        rig.emu.screen_text(),
        ["three", "four", "status", "> /", "panel 1", "panel 2"]
    );

    // The panel closes: the footer does not jump, two blank rows appear above it.
    rig.frame(
        &[],
        &rows(&["status", ">"]),
        Some(Caret { row: 1, column: 2 }),
    );
    assert_eq!(
        rig.emu.screen_text(),
        ["three", "four", "", "", "status", ">"]
    );
    assert_eq!(rig.emu.cursor(), (5, 2));

    // A commit uses the blank rows before anything scrolls.
    let history = rig.emu.history_len();
    rig.frame(&rows(&["five"]), &rows(&["status", ">"]), CARET);
    assert_eq!(
        rig.emu.screen_text(),
        ["three", "four", "five", "", "status", ">"]
    );
    rig.frame(&rows(&["six", "seven"]), &rows(&["status", ">"]), CARET);
    assert_eq!(
        rig.emu.screen_text(),
        ["four", "five", "six", "seven", "status", ">"]
    );
    assert_eq!(rig.emu.history_len(), history + 1);
}

#[test]
fn tail_rows_turning_into_commits_do_not_move_the_footer() {
    let mut rig = Rig::new(30, 8);
    rig.frame(
        &rows(&["earlier"]),
        &rows(&["streaming one", "streaming two", "status", ">"]),
        None,
    );
    let before = rig.emu.screen_text();
    rig.frame(
        &rows(&["streaming one", "streaming two"]),
        &rows(&["status", ">"]),
        None,
    );
    assert_eq!(
        rig.emu.screen_text(),
        before,
        "same rows, now owned by the terminal"
    );
    assert_eq!(rig.emu.count("streaming one"), 1);
}

#[test]
fn a_soft_wrapped_commit_copies_as_one_line_and_reflows_when_widened() {
    let mut rig = Rig::new(10, 8);
    let code = "let answer = compute(41) + 1;";
    let mut commit = rows(&["before"]);
    commit.extend(soft_wrap_line(&[Span::plain(code)], 10));
    commit.push(Row::plain("after"));
    rig.frame(&commit, &footer("a"), CARET);

    assert_eq!(
        rig.emu.screen_text()[..4],
        ["before", "let answer", " = compute", "(41) + 1;"]
    );
    let copied = rig.emu.copy_text();
    assert!(
        copied.contains(&format!("before\n{code}\nafter\n")),
        "copied: {copied:?}"
    );

    rig.resize(40, 8);
    rig.frame(&[], &footer("b"), CARET);
    assert_eq!(
        rig.emu.all_text(),
        ["before", code, "after", "status b", ">", "hint"]
    );
}

#[test]
fn rows_that_exactly_fill_the_width_neither_join_nor_leave_blank_rows() {
    let mut rig = Rig::new(8, 8);
    rig.frame(
        &rows(&["12345678", "abcdefgh", "x"]),
        &rows(&["ABCDEFGH", ">"]),
        CARET,
    );
    assert_eq!(
        rig.emu.all_text(),
        ["12345678", "abcdefgh", "x", "ABCDEFGH", ">"]
    );
    assert_eq!(rig.emu.copy_text(), "12345678\nabcdefgh\nx\nABCDEFGH\n>");
    // Repainting the full-width live row in place must not disturb its neighbors.
    rig.frame(&[], &rows(&["HGFEDCBA", ">"]), CARET);
    assert_eq!(
        rig.emu.all_text(),
        ["12345678", "abcdefgh", "x", "HGFEDCBA", ">"]
    );
}

#[test]
fn a_soft_wrapped_run_that_ends_at_the_margin_stays_one_line() {
    let mut rig = Rig::new(8, 8);
    let mut commit = soft_wrap_line(&[Span::plain("0123456789abcdef")], 8);
    assert_eq!(commit.len(), 2);
    commit.push(Row::plain("next"));
    rig.frame(&commit, &rows(&[">"]), None);
    assert_eq!(rig.emu.copy_text(), "0123456789abcdef\nnext\n>");
}

#[test]
fn a_live_row_wider_than_the_screen_is_clipped_to_one_physical_row() {
    let mut rig = Rig::new(10, 6);
    rig.frame(&[], &rows(&["0123456789ABCDEF", ">"]), CARET);
    assert_eq!(rig.emu.screen_text()[..2], ["0123456789", ">"]);
    rig.frame(&rows(&["done"]), &rows(&["0123456789ABCDEF", ">"]), CARET);
    assert_eq!(rig.emu.all_text(), ["done", "0123456789", ">"]);
}

#[test]
fn wide_characters_at_the_margin_do_not_shift_the_region() {
    let mut rig = Rig::new(7, 6);
    rig.frame(&[], &rows(&["日本語日本語", ">"]), CARET);
    assert_eq!(
        rig.emu.screen_text()[..2],
        ["日本語", ">"],
        "the fourth cell pair does not fit"
    );
    rig.frame(&rows(&["ok"]), &rows(&["日本語日本語", "> x"]), CARET);
    assert_eq!(rig.emu.all_text(), ["ok", "日本語", "> x"]);
}

#[test]
fn more_live_rows_than_fit_keep_the_bottom_rows_and_the_caret() {
    let mut rig = Rig::new(10, 4);
    let live = rows(&["a", "b", "c", "d", "e"]);
    rig.frame(&[], &live, Some(Caret { row: 4, column: 1 }));
    assert_eq!(rig.emu.screen_text(), ["c", "d", "e", ""]);
    assert_eq!(rig.emu.cursor(), (2, 1));
    rig.frame(&rows(&["done"]), &live, Some(Caret { row: 4, column: 1 }));
    assert_eq!(rig.emu.all_text(), ["done", "c", "d", "e"]);
}

#[test]
fn styles_never_leak_into_rows_that_scroll_in() {
    let mut rig = Rig::new(12, 4);
    let loud = Style::fg(Color::Rgb(255, 255, 255))
        .on(Color::Rgb(200, 0, 0))
        .attr(Attrs::BOLD);
    let styled = |text: &str| Row::from_spans(vec![Span::styled(text, loud)]);
    rig.frame(
        &[styled("alert one"), styled("alert two")],
        &[styled("status"), Row::plain(">")],
        None,
    );
    rig.frame(
        &[styled("alert three")],
        &[styled("status"), Row::plain(">")],
        None,
    );
    // Every cell right of the text, and the whole blank part of the prompt
    // row, must have the default background.
    for (row, column) in [(0, 11), (1, 11), (2, 11), (3, 5)] {
        let (_, background) = rig.emu.cell_colors(row, column);
        assert_eq!(background, "Named(Background)", "cell {row},{column}");
    }
    let (_, text_background) = rig.emu.cell_colors(2, 0);
    assert_ne!(
        text_background, "Named(Background)",
        "the text itself keeps its style"
    );
}

#[test]
fn widening_and_height_changes_keep_the_transcript_and_leave_no_stale_footer() {
    let mut rig = Rig::new(20, 6);
    let lines: Vec<String> = (0..9).map(|n| format!("line {n}")).collect();
    let commit: Vec<Row> = lines.iter().map(Row::plain).collect();
    rig.frame(&commit, &footer("first"), CARET);

    for (columns, height, tag) in [(30, 6, "wider"), (30, 12, "taller"), (30, 7, "shorter")] {
        rig.resize(columns, height);
        rig.frame(&[], &footer(tag), CARET);
        let mut expected = lines.clone();
        expected.extend([format!("status {tag}"), ">".to_string(), "hint".to_string()]);
        assert_eq!(rig.emu.all_text(), expected, "after {tag}");
        assert_eq!(rig.emu.count("status"), 1, "after {tag}");
    }
}

#[test]
fn narrowing_on_a_rewrapping_terminal_finds_the_region_again() {
    let mut rig = Rig::new(20, 10);
    rig.frame(
        &rows(&["kept one", "kept two"]),
        &rows(&["status: twelve chars", "> typed"]),
        CARET,
    );
    // Narrow to 8 columns: the 20-column status row now takes three rows.
    rig.resize(8, 10);
    rig.frame(&[], &rows(&["status", "> typed"]), CARET);
    assert_eq!(
        rig.emu.all_text(),
        ["kept one", "kept two", "", "", "status", "> typed"]
    );
    assert_eq!(rig.emu.count("status"), 1);
}

#[test]
fn narrowing_on_an_unknown_terminal_never_erases_committed_text() {
    let info = TerminalInfo {
        reflow: Reflow::Truncates,
        ..TerminalInfo::modern()
    };
    let mut rig = Rig::with_info(20, 10, info);
    rig.frame(
        &rows(&["kept one", "kept two"]),
        &rows(&["status: twelve chars", "> typed"]),
        CARET,
    );
    // The emulator re-wraps, the engine was told the terminal does not: the
    // estimate is too low, so stale rows may remain, but nothing committed
    // may be lost.
    rig.resize(8, 10);
    rig.frame(&[], &rows(&["status", "> typed"]), CARET);
    let text = rig.emu.all_text();
    assert_eq!(text[..2], ["kept one", "kept two"]);
    assert_eq!(text[text.len() - 2..], ["status", "> typed"]);
}

#[test]
fn replay_clears_everything_and_reprints_once() {
    let mut rig = Rig::new(20, 6);
    rig.emu.feed(b"old shell output\r\n");
    let transcript = rows(&["one", "two", "three", "four", "five"]);
    rig.frame(&transcript, &footer("a"), CARET);
    rig.resize(12, 6);
    rig.replay(&transcript, &footer("b"), CARET);
    assert_eq!(
        rig.emu.all_text(),
        [
            "one", "two", "three", "four", "five", "status b", ">", "hint"
        ]
    );
    // And the engine keeps working from the new state.
    rig.frame(&rows(&["six"]), &footer("c"), CARET);
    assert_eq!(rig.emu.all_text()[5..], ["six", "status c", ">", "hint"]);
    assert_eq!(rig.emu.count("status"), 1);
}

#[test]
fn replay_on_a_terminal_that_keeps_its_scrollback_does_not_ask_it_to_clear() {
    let info = TerminalInfo {
        clears_scrollback: false,
        ..TerminalInfo::modern()
    };
    let mut rig = Rig::with_info(20, 6, info);
    let frame = rig.engine.replay(&rows(&["one"]), &footer("a"), CARET);
    assert!(!String::from_utf8_lossy(&frame.bytes).contains("\x1b[3J"));
    let mut rig = Rig::new(20, 6);
    let frame = rig.engine.replay(&rows(&["one"]), &footer("a"), CARET);
    assert!(String::from_utf8_lossy(&frame.bytes).contains("\x1b[3J"));
}

#[test]
fn erase_live_leaves_no_footer_and_the_cursor_where_output_continues() {
    let mut rig = Rig::new(20, 8);
    rig.frame(&rows(&["one", "two"]), &footer("a"), CARET);
    rig.erase_live();
    assert_eq!(rig.emu.all_text(), ["one", "two"]);
    assert_eq!(rig.emu.cursor(), (2, 0));
    // Something else prints (an editor's leftovers, the exit hint)...
    rig.emu.feed(b"from the editor\r\nand a partial line");
    // ...and the client carries on below it.
    rig.engine.resume_after_handoff();
    rig.emu.feed(&fresh_line(20));
    rig.frame(&rows(&["three"]), &footer("b"), CARET);
    // The partial line keeps its text. (It gains trailing blanks from the
    // fresh-line probe, the documented price of not asking for the cursor.)
    let text: Vec<String> = rig
        .emu
        .all_text()
        .iter()
        .map(|row| row.trim_end().to_string())
        .collect();
    assert_eq!(
        text,
        [
            "one",
            "two",
            "from the editor",
            "and a partial line",
            "three",
            "status b",
            ">",
            "hint"
        ]
    );
}

#[test]
fn fresh_line_keeps_a_partial_line_and_adds_nothing_on_an_empty_one() {
    let mut emu = Emu::new(10, 5);
    emu.feed(b"done\r\n");
    emu.feed(&fresh_line(10));
    assert_eq!(emu.cursor(), (1, 0), "already on an empty line: stay");
    emu.feed(b"partial");
    emu.feed(&fresh_line(10));
    assert_eq!(emu.cursor(), (2, 0));
    assert_eq!(
        emu.all_text(),
        ["done", "partial   "],
        "the partial line is kept"
    );
    // On the empty line the probe left nothing behind: no wrap mark, no text.
    let lines = emu.lines();
    assert!(!lines[0].wrapped);
    assert_eq!(lines[2].text, "");
}

#[test]
fn a_frame_leaves_autowrap_on_and_balances_the_synchronized_update() {
    let mut rig = Rig::new(20, 6);
    rig.frame(&rows(&["one"]), &footer("a"), CARET);
    rig.frame(&[], &footer("b"), None);
    assert!(
        rig.emu.autowrap(),
        "a client killed between frames must not leave wrapping off"
    );
    assert!(!rig.emu.cursor_visible(), "no caret was requested");
    let raw = String::from_utf8_lossy(rig.emu.raw()).into_owned();
    assert_eq!(raw.matches("\x1b[?2026h").count(), 2);
    assert_eq!(raw.matches("\x1b[?2026l").count(), 2);
    assert!(raw.ends_with("\x1b[?2026l"));
}

#[test]
fn live_rows_are_written_with_autowrap_off_and_commits_with_it_on() {
    // A live row must stay one physical row even if the terminal measures a
    // character wider than the client does, so live rows are written with
    // autowrap off. Committed soft-wrapped rows need it on.
    let mut rig = Rig::new(20, 8);
    for (commit, live) in [
        (vec!["COMMIT-1"], "LIVE-1"),
        (vec![], "LIVE-2"),
        (vec!["COMMIT-2"], "LIVE-3"),
    ] {
        let start = rig.emu.raw().len();
        rig.frame(&rows(&commit), &rows(&[live, ">"]), CARET);
        let frame = String::from_utf8_lossy(&rig.emu.raw()[start..]).into_owned();
        let off = frame
            .find("\x1b[?7l")
            .expect("autowrap is switched off in every frame");
        let on = frame.rfind("\x1b[?7h").expect("and back on");
        let live_at = frame.find(live).expect("the live row is written");
        assert!(
            off < live_at && live_at < on,
            "live row outside the autowrap-off span: {frame:?}"
        );
        for text in commit {
            assert!(
                frame.find(text).expect("the commit is written") < off,
                "commit after autowrap off"
            );
        }
    }
}

#[test]
fn synchronized_output_can_be_turned_off() {
    let info = TerminalInfo {
        synchronized_output: false,
        ..TerminalInfo::modern()
    };
    let mut rig = Rig::with_info(20, 6, info);
    rig.frame(&rows(&["one"]), &footer("a"), CARET);
    assert!(!String::from_utf8_lossy(rig.emu.raw()).contains("2026"));
    assert_eq!(rig.emu.all_text(), ["one", "status a", ">", "hint"]);
}

#[test]
fn the_engine_never_enters_the_alternate_screen_enables_the_mouse_or_asks_a_question() {
    let mut rig = Rig::new(20, 6);
    rig.frame(&rows(&["one", "two"]), &footer("a"), CARET);
    rig.resize(30, 9);
    rig.frame(&rows(&["three"]), &footer("b"), CARET);
    rig.replay(&rows(&["one", "two", "three"]), &footer("c"), CARET);
    rig.erase_live();
    assert!(!rig.emu.alt_screen() && !rig.emu.mouse_reporting());
    assert!(
        rig.emu.replies().is_empty(),
        "the terminal was asked: {:?}",
        rig.emu.replies()
    );
    let raw = String::from_utf8_lossy(rig.emu.raw()).into_owned();
    for forbidden in [
        "\x1b[?1049",
        "\x1b[?47",
        "\x1b[?1000",
        "\x1b[?1002",
        "\x1b[?1003",
        "\x1b[?1006",
    ] {
        assert!(!raw.contains(forbidden), "found {forbidden:?}");
    }
    // No scroll region is ever set (CSI top ; bottom r).
    assert!(!raw.contains(";6r") && !raw.contains(";9r") && !raw.contains("\x1b[r"));
}

#[test]
fn committed_output_has_no_trailing_spaces_in_bytes_or_in_the_copy() {
    let mut rig = Rig::new(12, 6);
    let dim = Style::default().attr(Attrs::DIM);
    let commit = vec![
        Row::plain("plain row"),
        Row::from_spans(vec![Span::styled("styled", dim)]),
        Row::blank(),
        Row::plain("twelve chars"),
    ];
    let before = rig.emu.raw().len();
    rig.frame(&commit, &rows(&[">"]), None);
    // Look at the commits only: a live row may end in a space by design.
    let raw = &rig.emu.raw()[before..];
    let commit_end = raw
        .windows(5)
        .position(|w| w == b"\x1b[?7l")
        .expect("autowrap off marks the live rows");
    assert_eq!(trailing_space_before_break(&raw[..commit_end]), None);
    for line in rig.emu.copy_text().lines().take(4) {
        assert_eq!(line, line.trim_end(), "{line:?}");
    }
}

#[test]
fn a_shrinking_footer_holds_its_place_on_an_empty_screen_too() {
    let mut rig = Rig::new(20, 12);
    rig.frame(&[], &rows(&["status", "> /", "panel 1", "panel 2"]), CARET);
    rig.frame(&[], &rows(&["status", ">"]), CARET);
    assert_eq!(rig.emu.all_text(), ["", "", "status", ">"]);
}

#[test]
fn frames_report_how_far_the_cursor_is_below_the_region_top() {
    let mut rig = Rig::new(20, 8);
    let frame = rig.engine.frame(&rows(&["one"]), &footer("a"), CARET);
    assert_eq!(frame.cursor_row, 1, "the caret is on the second live row");
    let frame = rig.engine.frame(&[], &footer("a"), None);
    assert_eq!(
        frame.cursor_row, 2,
        "no caret: the cursor rests on the last row"
    );
    assert_eq!(rig.engine.erase_live().cursor_row, 0);
}

#[test]
fn a_soft_wrapped_row_committed_last_still_ends_its_line() {
    // The renderer always ends a soft-wrapped run inside one frame. If it
    // ever does not, the live region must still start on its own line.
    let mut rig = Rig::new(8, 6);
    let wrapped = Row {
        soft_wrap: true,
        ..Row::plain("01234567")
    };
    rig.frame(&[wrapped], &rows(&["status", ">"]), None);
    assert_eq!(rig.emu.all_text(), ["01234567", "status", ">"]);
    rig.frame(&rows(&["next"]), &rows(&["status", ">"]), None);
    assert_eq!(rig.emu.all_text(), ["01234567", "next", "status", ">"]);
}

#[test]
fn fresh_line_keeps_a_one_character_partial_line() {
    let mut emu = Emu::new(10, 5);
    emu.feed(b"x");
    emu.feed(&fresh_line(10));
    assert_eq!(emu.cursor(), (1, 0));
    assert_eq!(emu.all_text()[0].trim_end(), "x");
}

#[test]
fn fresh_line_after_a_partial_line_joins_it_to_the_next_row_when_copied() {
    // The documented price of not asking the terminal where the cursor is:
    // the terminal saw the probe wrap, so it treats the partial line and the
    // client's first row as one line.
    let mut rig = Rig::new(20, 8);
    rig.emu.feed(b"partial");
    rig.emu.feed(&fresh_line(20));
    rig.frame(&rows(&["first commit"]), &rows(&["status", ">"]), None);
    assert_eq!(
        rig.emu.all_text()[..2],
        ["partial             ", "first commit"]
    );
    assert!(
        rig.emu
            .copy_text()
            .starts_with("partial             first commit\n")
    );
}

// ---------------------------------------------------------------------------
// Narrowing. The engine's promise here is one-sided: committed text is never
// erased. Stale footer rows may be left behind.
// ---------------------------------------------------------------------------

/// Asserts that every committed row is still there.
fn assert_kept(rig: &Rig, committed: &[&str]) {
    let text = rig.emu.all_text();
    for row in committed {
        assert!(
            text.iter().any(|line| line == row),
            "{row:?} was erased: {text:?}"
        );
    }
}

#[test]
fn narrowing_keeps_commits_when_a_wide_character_was_clipped_at_the_margin() {
    let mut rig = Rig::new(7, 10);
    rig.frame(&rows(&["k1", "k2"]), &rows(&["日本語日本語", "> x"]), CARET);
    rig.resize(6, 10);
    rig.frame(&[], &rows(&["status", "> x"]), CARET);
    assert_eq!(
        rig.emu.all_text(),
        ["k1", "k2", "status", "> x"],
        "the clipped row was 6 cells, one row"
    );
}

#[test]
fn narrowing_keeps_commits_when_a_live_row_ends_in_a_blank() {
    // An unfinished streaming line often ends in a space, which a terminal
    // may drop when it re-wraps.
    let mut rig = Rig::new(20, 10);
    rig.frame(
        &rows(&["kept one", "kept two"]),
        &rows(&["abcdefghijklmnop ", "> typed"]),
        CARET,
    );
    rig.resize(8, 10);
    rig.frame(&[], &rows(&["status", "> typed"]), CARET);
    assert_eq!(
        rig.emu.all_text(),
        ["kept one", "kept two", "", "status", "> typed"]
    );
}

#[test]
fn narrowing_keeps_commits_when_the_terminal_measures_an_emoji_narrower() {
    // The client counts this emoji as two columns, the emulator as one.
    let mut rig = Rig::new(10, 10);
    rig.frame(
        &rows(&["kept one", "kept two"]),
        &rows(&["abcdefgh\u{263A}\u{FE0F}", "> typed"]),
        CARET,
    );
    rig.resize(9, 10);
    rig.frame(&[], &rows(&["status", "> typed"]), CARET);
    assert_kept(&rig, &["kept one", "kept two"]);
    assert_eq!(rig.emu.count("status"), 1);
}

#[test]
fn narrowing_keeps_commits_when_a_frame_was_drawn_after_the_terminal_narrowed() {
    let mut rig = Rig::new(20, 10);
    let footer = rows(&["status: twelve chars", "> typed"]);
    rig.frame(&rows(&["kept one", "kept two"]), &footer, CARET);
    // The window narrows and the terminal re-wraps, then it processes a frame
    // the client had already written at the old width.
    rig.emu.resize(8, 10);
    let late = rig.engine.frame(&rows(&["new commit"]), &footer, CARET);
    rig.emu.feed(&late.bytes);
    // Only now does the client learn of the resize. A frame was in flight, so
    // it must not trust its picture of the screen.
    rig.engine.resize(
        Size {
            columns: 8,
            rows: 10,
        },
        false,
    );
    rig.frame(&[], &rows(&["status", "> typed"]), CARET);
    assert_kept(&rig, &["kept one", "kept two"]);
    assert_eq!(rig.emu.count("new commit"), 1);
    let text = rig.emu.all_text();
    assert_eq!(text[text.len() - 2..], ["status", "> typed"]);
}

#[test]
fn an_unsettled_narrowing_counts_every_live_row_as_one_row() {
    // The same screen as the settled case, but the engine is told a frame
    // may have been in flight: it must take the cautious offset, which here
    // leaves the old footer's re-wrapped rows behind instead of erasing them.
    let mut rig = Rig::new(20, 10);
    rig.frame(
        &rows(&["kept one", "kept two"]),
        &rows(&["status: twelve chars", "> typed"]),
        CARET,
    );
    rig.resize_with(8, 10, false);
    rig.frame(&[], &rows(&["status", "> typed"]), CARET);
    assert_kept(&rig, &["kept one", "kept two"]);
    let text = rig.emu.all_text();
    assert_eq!(text[text.len() - 2..], ["status", "> typed"]);
    assert!(
        text.len() > 5,
        "stale rows are the accepted price: {text:?}"
    );
}

#[test]
fn several_narrowings_before_a_frame_are_counted_once() {
    let mut rig = Rig::new(30, 10);
    let commits = ["c0", "c1", "c2", "c3", "c4", "c5", "kept one", "kept two"];
    rig.frame(
        &rows(&commits),
        &rows(&["ok", "> aaaaaaaaaaaaaaaaaaaaaaaaa|"]),
        Some(Caret { row: 1, column: 25 }),
    );
    rig.resize(20, 10);
    rig.resize(12, 10);
    rig.frame(
        &[],
        &rows(&["ok", "> a"]),
        Some(Caret { row: 1, column: 3 }),
    );
    let mut expected: Vec<&str> = commits.to_vec();
    expected.extend(["", "", "ok", "> a"]);
    assert_eq!(
        rig.emu.all_text(),
        expected,
        "exact: the composer row had become three rows"
    );
}

#[test]
fn narrowing_with_the_caret_beyond_the_text_does_not_overshoot_or_panic() {
    let mut rig = Rig::new(40, 10);
    rig.frame(
        &rows(&["kept"]),
        &rows(&["ok", ">"]),
        Some(Caret { row: 1, column: 30 }),
    );
    for columns in [20, 10, 5] {
        rig.resize(columns, 10);
    }
    rig.frame(&[], &rows(&["ok", ">"]), Some(Caret { row: 1, column: 1 }));
    // A terminal may keep the cursor's column by padding its line, which
    // then wraps. The engine cannot count on that, so it stays low: the old
    // rows are left behind, and nothing above them is touched.
    assert_kept(&rig, &["kept"]);
    let text = rig.emu.all_text();
    assert_eq!(text[text.len() - 2..], ["ok", ">"]);
}

#[test]
fn a_window_shorter_than_the_region_keeps_commits() {
    let mut rig = Rig::new(20, 12);
    let live = rows(&["a", "b", "c", "d", "e", "f", "g"]);
    let caret = Some(Caret { row: 5, column: 0 });
    rig.frame(&rows(&["c1", "c2", "c3", "c4"]), &live, caret);
    rig.resize(20, 4);
    rig.frame(&[], &live, caret);
    assert_kept(&rig, &["c1", "c2", "c3", "c4"]);
}

#[test]
fn widening_with_a_frame_drawn_after_the_terminal_widened_is_exact() {
    let mut rig = Rig::new(12, 10);
    rig.frame(
        &rows(&["kept one", "kept two"]),
        &rows(&["status: twel", "> typed"]),
        CARET,
    );
    rig.emu.resize(30, 10);
    let late = rig.engine.frame(
        &rows(&["new commit"]),
        &rows(&["status: twel", "> typed"]),
        CARET,
    );
    rig.emu.feed(&late.bytes);
    rig.engine.resize(
        Size {
            columns: 30,
            rows: 10,
        },
        false,
    );
    rig.frame(&[], &rows(&["status", "> typed"]), CARET);
    assert_eq!(
        rig.emu.all_text(),
        ["kept one", "kept two", "new commit", "status", "> typed"]
    );
}

#[test]
fn erasing_after_an_unreported_narrowing_keeps_commits() {
    // Quitting inside the resize debounce: the engine hears of the new size
    // only as it erases.
    let mut rig = Rig::new(20, 10);
    rig.frame(
        &rows(&["kept one", "kept two"]),
        &rows(&["status: twelve chars", "> typed"]),
        CARET,
    );
    rig.resize_with(8, 10, false);
    rig.erase_live();
    assert_kept(&rig, &["kept one", "kept two"]);
}

// ---------------------------------------------------------------------------
// Model test: random sessions.
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
enum Op {
    /// Commit this many logical lines (each of the given width) and show a
    /// live region of the given height.
    Frame {
        commit_widths: Vec<usize>,
        live: usize,
        caret_row: usize,
    },
    /// Make the window wider and change its height.
    Resize { wider_by: u16, rows: u16 },
    /// Make the window narrower. `late_frame`: the terminal narrows, then
    /// draws a frame the client had already written, and only then does the
    /// client hear of the new size.
    Narrow {
        by: u16,
        late_frame: bool,
        settled: bool,
    },
    /// Clear and reprint.
    Replay,
}

fn op() -> impl Strategy<Value = Op> {
    prop_oneof![
        6 => (prop::collection::vec(0usize..45, 0..5), 0usize..9, 0usize..9).prop_map(
            |(commit_widths, live, caret_row)| Op::Frame { commit_widths, live, caret_row }
        ),
        2 => (0u16..9, 4u16..16).prop_map(|(wider_by, rows)| Op::Resize { wider_by, rows }),
        1 => Just(Op::Replay),
    ]
}

/// Like [`op`], with narrowing mixed in.
fn op_with_narrowing() -> impl Strategy<Value = Op> {
    prop_oneof![
        4 => op(),
        1 => (1u16..9, any::<bool>(), any::<bool>()).prop_map(|(by, late_frame, settled)| {
            // A frame that was in flight means the terminal was not settled.
            Op::Narrow { by, late_frame, settled: settled && !late_frame }
        }),
    ]
}

/// Live rows with the content that makes narrowing hard: full-width rows,
/// rows ending in a blank, wide characters clipped at the margin, emoji the
/// terminal measures differently, and background colors.
fn awkward_live_row(seed: usize, frame: usize, columns: u16) -> Row {
    let tag = format!("L{frame}.{seed}");
    match (seed + frame) % 6 {
        0 => Row::plain(tagged_line(&tag, usize::from(columns))),
        1 => Row::plain(format!("{tag} trailing ")),
        2 => Row::plain(format!("{tag}{}", "日本".repeat(usize::from(columns)))),
        3 => Row::plain(format!(
            "{tag} \u{263A}\u{FE0F} \u{1F468}\u{200D}\u{1F469}\u{200D}\u{1F467}"
        )),
        4 => Row::from_spans(vec![
            Span::plain(tag),
            Span::styled("   ", Style::default().on(Color::Indexed(4))),
        ]),
        _ => Row::plain(tag),
    }
}

/// A line of exactly `width` columns that starts with a unique token.
fn tagged_line(token: &str, width: usize) -> String {
    let mut line = token.to_string();
    while line.len() < width {
        line.push(char::from(b'a' + u8::try_from(line.len() % 26).unwrap()));
    }
    line
}

proptest! {
    // No regression file: mutation runs would fill it with seeds that only
    // fail on deliberately broken code.
    #![proptest_config(ProptestConfig {
        cases: 300,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// Whatever the session does, scrolling back shows the shell's earlier
    /// output, then every committed line exactly once and in order, then the
    /// current live region and nothing else: no stale footer, no lost row.
    #[test]
    fn random_sessions_keep_scrollback_exact(ops in prop::collection::vec(op(), 1..40)) {
        let (mut columns, mut height) = (16u16, 8u16);
        let mut rig = Rig::new(columns, height);
        rig.emu.feed(b"before the client\r\n");
        let mut before_client = vec!["before the client".to_string()];
        let mut committed: Vec<String> = Vec::new();
        let mut transcript: Vec<Vec<Span>> = Vec::new();
        let mut live_rows: Vec<Row> = Vec::new();
        let mut caret = None;
        let mut frame_number = 0;

        for op in ops {
            match op {
                Op::Frame { commit_widths, live, caret_row } => {
                    frame_number += 1;
                    let mut commit = Vec::new();
                    for width in commit_widths {
                        let line = tagged_line(&format!("<c{}>", committed.len()), width);
                        commit.extend(soft_wrap_line(&[Span::plain(line.clone())], usize::from(columns)));
                        transcript.push(vec![Span::plain(line.clone())]);
                        committed.push(line);
                    }
                    live_rows = (0..live).map(|n| Row::plain(format!("L{frame_number}.{n}"))).collect();
                    caret = (live > 0).then(|| Caret { row: caret_row % live, column: 1 });
                    rig.frame(&commit, &live_rows, caret);
                },
                Op::Resize { wider_by, rows } => {
                    // The model covers what must be lossless under the "keep"
                    // policy: widening, and height changes that still fit the region.
                    let rows = rows.max(u16::try_from(rig.engine.live_height()).unwrap() + 2);
                    columns += wider_by;
                    height = rows;
                    rig.resize(columns, height);
                    rig.frame(&[], &live_rows, caret);
                },
                Op::Narrow { .. } => unreachable!("this model only widens"),
                Op::Replay => {
                    let rows: Vec<Row> = transcript
                        .iter()
                        .flat_map(|line| soft_wrap_line(line, usize::from(columns)))
                        .collect();
                    rig.replay(&rows, &live_rows, caret);
                    before_client.clear();
                },
            }

            // What copying everything returns: logical lines, soft wraps joined.
            let copied = rig.emu.copy_text();
            let mut lines: Vec<&str> = copied.split('\n').collect();
            let shown = live_rows.len().min(rig.engine.live_capacity());
            let visible_live: Vec<String> =
                live_rows[live_rows.len() - shown..].iter().map(Row::text).collect();

            // Bottom up: the live rows, then filler (blank), then the commits.
            let mut expected_tail = visible_live.clone();
            while expected_tail.last().is_some_and(String::is_empty) {
                expected_tail.pop();
            }
            for expected in expected_tail.iter().rev() {
                prop_assert_eq!(lines.pop(), Some(expected.as_str()), "live rows, copied: {:?}", copied);
            }
            while lines.last().is_some_and(|line| line.is_empty()) {
                lines.pop();
            }
            let expected_head: Vec<&str> =
                before_client.iter().chain(committed.iter()).map(String::as_str).collect();
            prop_assert_eq!(&lines, &expected_head, "committed lines");

            // The cursor is on the caret's row.
            if let Some(caret) = caret {
                let (cursor_row, cursor_column) = rig.emu.cursor();
                let screen = rig.emu.screen_text();
                let hidden = live_rows.len() - shown;
                if caret.row >= hidden {
                    prop_assert_eq!(&screen[cursor_row], &live_rows[caret.row].text());
                    prop_assert_eq!(cursor_column, 1);
                }
            }
            prop_assert!(rig.emu.autowrap());
        }
        prop_assert!(rig.emu.replies().is_empty());
        prop_assert!(!rig.emu.alt_screen());
    }

    /// With narrowing in the mix the promise is one-sided: every committed
    /// line is still there exactly once and in order, and the live region is
    /// at the bottom. Stale footer rows may sit in between.
    #[test]
    fn narrowing_sessions_never_lose_committed_text(
        ops in prop::collection::vec(op_with_narrowing(), 1..40),
    ) {
        let (mut columns, mut height) = (24u16, 9u16);
        let mut rig = Rig::new(columns, height);
        let mut committed: Vec<String> = Vec::new();
        let mut transcript: Vec<Vec<Span>> = Vec::new();
        let mut live_rows: Vec<Row> = Vec::new();
        let mut caret = None;
        let mut frame_number = 0;

        for op in ops {
            match op {
                Op::Frame { commit_widths, live, caret_row } => {
                    frame_number += 1;
                    let mut commit = Vec::new();
                    for width in commit_widths {
                        let line = tagged_line(&format!("<c{}>", committed.len()), width);
                        commit.extend(soft_wrap_line(&[Span::plain(line.clone())], usize::from(columns)));
                        transcript.push(vec![Span::plain(line.clone())]);
                        committed.push(line);
                    }
                    live_rows = (0..live).map(|n| awkward_live_row(n, frame_number, columns)).collect();
                    caret = (live > 0).then(|| Caret { row: caret_row % live, column: usize::from(columns) - 1 });
                    rig.frame(&commit, &live_rows, caret);
                },
                Op::Resize { wider_by, rows } => {
                    columns += wider_by;
                    height = rows;
                    rig.resize(columns, height);
                    rig.frame(&[], &live_rows, caret);
                },
                Op::Narrow { by, late_frame, settled } => {
                    columns = columns.saturating_sub(by).max(4);
                    if late_frame {
                        rig.emu.resize(usize::from(columns), usize::from(height));
                        let line = tagged_line(&format!("<c{}>", committed.len()), 10);
                        let late = rig.engine.frame(&[Row::plain(line.clone())], &live_rows, caret);
                        rig.emu.feed(&late.bytes);
                        transcript.push(vec![Span::plain(line.clone())]);
                        committed.push(line);
                        rig.engine.resize(Size { columns, rows: height }, false);
                    } else {
                        rig.resize_with(columns, height, settled);
                    }
                    rig.frame(&[], &live_rows, caret);
                },
                Op::Replay => {
                    let rows: Vec<Row> = transcript
                        .iter()
                        .flat_map(|line| soft_wrap_line(line, usize::from(columns)))
                        .collect();
                    rig.replay(&rows, &live_rows, caret);
                },
            }

            let copied = rig.emu.copy_text();
            let mut from = 0;
            for (index, _) in committed.iter().enumerate() {
                let token = format!("<c{index}>");
                prop_assert_eq!(copied.matches(&token).count(), 1, "{} in {:?}", token, copied);
                let at = copied.find(&token).expect("counted above");
                prop_assert!(at >= from, "{} out of order in {:?}", token, copied);
                from = at;
            }
            prop_assert!(rig.emu.autowrap());
        }
        prop_assert!(rig.emu.replies().is_empty());
    }
}
