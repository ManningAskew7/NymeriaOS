//! Command exchanges in the transcript (plan m3, expected behaviors 13 to 15
//! and 27): the typed line echoed, the output in the command voice the
//! Python client's `rendering/command_output.py` draws (deviation D90 for
//! where it differs), the client's notes dim under it, one blank row
//! between it and what follows; no server text reaching the terminal raw,
//! and every row fitting at every width.
//!
//! The Python references below were taken by running the Python client's
//! `RichConsoleCommandOutputSink` on the same text at width 40.
//!
//! Failures are not persisted: a real regression becomes a named test.

mod transcript_support;

use std::time::Duration;

use nym_core::row::Row;
use nym_core::state::{CommandExchange, CommandLevel, Entry, Outcome, TurnSummary, UserMessage};
use nym_render::{RenderCaps, TranscriptOptions, render_transcript};
use proptest::prelude::*;
use serde_json::json;
use transcript_support::{ASCII, UNICODE, annotate, check_rows, texts, theme, transcript_ctx};

fn exchange(line: &str, output: &str, level: CommandLevel) -> Entry {
    Entry::Command(CommandExchange {
        line: line.to_owned(),
        output: output.to_owned(),
        level,
        notes: Vec::new(),
    })
}

fn output(text: &str, level: CommandLevel) -> Entry {
    exchange("", text, level)
}

/// The entries drawn from data at `width`, every row checked.
fn draw(entries: &[Entry], width: usize, caps: RenderCaps) -> Vec<Row> {
    let theme = theme();
    let options = TranscriptOptions::default();
    let ctx = transcript_ctx(width, &theme, caps, &options, None);
    let rows = render_transcript(entries, entries.len(), &ctx);
    check_rows(&rows, width, "exchange");
    rows
}

fn shown(entries: &[Entry], width: usize) -> Vec<String> {
    texts(&draw(entries, width, UNICODE))
}

#[test]
fn a_result_shows_the_typed_line_then_the_output_with_its_glyph() {
    let rows = draw(
        &[exchange(
            "/think high",
            "**Done.** Reasoning set to high.",
            CommandLevel::Success,
        )],
        40,
        UNICODE,
    );
    assert_eq!(
        annotate(&rows),
        "|[prompt:› ][user:/think high]\n|[success:✓ ]Reasoning set to high.\n"
    );
}

#[test]
fn aligned_rows_tables_fences_and_lists_are_drawn_as_the_python_client_draws_them() {
    use CommandLevel::Info;
    assert_eq!(
        shown(
            &[output(
                "Provider: anthropic\nModel:    claude-opus-5\nEffort    high",
                Info
            )],
            40
        ),
        [
            "  Provider: anthropic",
            "  Model:    claude-opus-5",
            "  Effort    high"
        ],
        "aligned rows kept as written"
    );
    assert_eq!(
        shown(
            &[output(
                "Intro line\n\n| Name | Value |\n| --- | --- |\n| a | 1 |\n| bb | 22 |\n\nAfter",
                Info
            )],
            40
        ),
        [
            "  Intro line",
            "",
            "  Name  Value",
            "  ───────────",
            "  a     1",
            "  bb    22",
            "",
            "  After"
        ]
    );
    assert_eq!(
        shown(
            &[output("Run this:\n\n```\nnym --help\n```\nend", Info)],
            40
        ),
        ["  Run this:", "", "  nym --help", "", "  end"],
        "a fence is its body, in the gutter, with no marker rows (D90)"
    );
    // A fence opened right under a line (this client's own `/doctor` and
    // `/details`), its body read as nothing but text.
    assert_eq!(
        shown(
            &[output(
                "Backend\n```\nurl    **x**  `y`\n# not a heading\n```",
                Info
            )],
            40
        ),
        ["  Backend", "  url    **x**  `y`", "  # not a heading"]
    );
    // A line of tildes or backticks with no closing fence after it is
    // text: an underline stays, and what follows is drawn as text.
    assert_eq!(
        shown(&[output("Name\n~~~~\nvalue **bold**", Info)], 40),
        ["  Name", "  ~~~~", "  value bold"]
    );
    assert_eq!(
        shown(&[output("~~~\nopen *x*\n~~~ rust", Info)], 40),
        ["  ~~~", "  open x", "  ~~~ rust"],
        "a closing fence takes no info string"
    );
    assert_eq!(
        shown(&[output("Options:\n\n- one\n- two\n\nTail", Info)], 40),
        ["  Options:", "", "   • one", "   • two", "", "  Tail"]
    );
    assert_eq!(
        shown(&[output("- alpha    first\n- beta     second", Info)], 40),
        ["  - alpha    first", "  - beta     second"],
        "a list holding aligned text is kept as written"
    );
    assert_eq!(
        shown(&[output("### Threads\n\nmain      12 messages", Info)], 40),
        ["  Threads", "", "  main      12 messages"]
    );
    assert_eq!(
        shown(&[output("Text\n\n---", Info)], 40),
        [
            "  Text".to_owned(),
            String::new(),
            format!("  {}", "─".repeat(38))
        ]
    );
    assert_eq!(
        shown(
            &[output(
                "Usage:\n    /model set <id>    Set the model\n    /model show        Show it",
                Info
            )],
            40
        ),
        [
            "  Usage:",
            "      /model set <id>    Set the model",
            "      /model show        Show it"
        ]
    );
    assert_eq!(
        shown(&[output("a\n\n\nb", Info)], 40),
        ["  a", "", "  b"],
        "blank lines between blocks fold to one row"
    );
    assert_eq!(
        shown(&[output("intro\n## Head\nbody", Info)], 40),
        ["  intro", "  ## Head", "  body"],
        "a heading inside a paragraph is the paragraph's text"
    );
}

#[test]
fn lines_wrap_inside_the_gutter_and_tabs_expand() {
    use CommandLevel::Info;
    assert_eq!(
        shown(
            &[output(
                "This is a very long line of command output that will certainly need to wrap at forty columns wide",
                Info
            )],
            40
        ),
        [
            "  This is a very long line of command",
            "  output that will certainly need to",
            "  wrap at forty columns wide"
        ]
    );
    assert_eq!(
        shown(&[output("a\tb\tc", Info)], 40),
        ["  a       b       c"]
    );
    assert_eq!(
        shown(
            &[output(
                "日本語のテキストがとても長い行で折り返す必要があります日本語のテキスト",
                Info
            )],
            40
        ),
        [
            "  日本語のテキストがとても長い行で折り返",
            "  す必要があります日本語のテキスト"
        ]
    );
}

#[test]
fn an_error_result_shows_in_the_error_voice_and_the_level_is_the_fallback() {
    use CommandLevel::{Error, Info, Success, Warning};
    let first = |text: &str, level: CommandLevel, caps: RenderCaps| {
        annotate(&draw(&[output(text, level)], 40, caps)[..1])
    };
    assert_eq!(
        first("**Error:** Unknown command `/foo`.", Error, UNICODE),
        "|[error:✗ ][error:Unknown command ][error:/foo][error:.]\n"
    );
    assert_eq!(
        first("Nothing to undo.", Warning, UNICODE),
        "|[warning:! ][warning:Nothing to undo.]\n",
        "a warning level with no artifact"
    );
    assert_eq!(
        first("\n\nNo such thread.", Error, UNICODE),
        "|[error:✗ ][error:No such thread.]\n",
        "an error level with no artifact, leading blank lines skipped"
    );
    assert_eq!(
        first("**Done.** Saved.", Error, UNICODE),
        "|[success:✓ ]Saved.\n",
        "the artifact wins over the level"
    );
    assert_eq!(
        first("**Warning:** Careful.", Success, UNICODE),
        "|[warning:! ][warning:Careful.]\n"
    );
    assert_eq!(
        first("Just info", Success, UNICODE),
        "|  Just info\n",
        "a success level alone earns no glyph"
    );
    assert_eq!(first("Just info", Info, UNICODE), "|  Just info\n");
    for (text, level, glyph) in [
        ("**Done.** ok", Success, "+ ok"),
        ("**Error:** no", Error, "x no"),
        ("careful", Warning, "! careful"),
    ] {
        assert_eq!(
            texts(&draw(&[exchange("/x", text, level)], 40, ASCII)),
            ["> /x", glyph]
        );
    }
}

#[test]
fn a_glyph_line_wraps_inside_the_gutter_and_a_heading_keeps_its_look() {
    use CommandLevel::{Error, Success, Warning};
    assert_eq!(
        shown(
            &[output(
                "**Error:** The provider rejected the request because the key has expired and needs to be renewed.\nSecond line",
                Error
            )],
            40
        ),
        [
            "✗ The provider rejected the request",
            "  because the key has expired and needs",
            "  to be renewed.",
            "  Second line"
        ],
        "the Python client wraps this line to column 0 (D90)"
    );
    assert_eq!(
        shown(
            &[output(
                "**Warning:** First\nsecond line\n\nthird para",
                Warning
            )],
            40
        ),
        ["! First", "  second line", "", "  third para"]
    );
    assert_eq!(
        shown(&[output("**Error:** first\n\nsecond", Error)], 40),
        ["✗ first", "", "  second"],
        "a blank line after the glyph line is kept"
    );
    assert_eq!(
        shown(
            &[output(
                "**Done.** Saved.\n\n| a | b |\n| --- | --- |\n| 1 | 2 |",
                Success
            )],
            40
        ),
        ["✓ Saved.", "", "  a  b", "  ────", "  1  2"]
    );
    assert_eq!(
        annotate(&draw(
            &[output("**Done.**\n### Next", Success)],
            40,
            UNICODE
        )),
        "|[success:✓ ][heading,b:Next]\n"
    );
    assert_eq!(
        annotate(&draw(
            &[output("### Failed\nreason here", Error)],
            40,
            UNICODE
        )),
        "|[error:✗ ][heading,b:Failed]\n|  reason here\n"
    );
}

#[test]
fn an_outcome_with_nothing_else_to_say_still_shows_and_nothing_shows_nothing() {
    use CommandLevel::{Error, Info, Success};
    assert_eq!(
        shown(&[output("**Done.**", Success)], 40),
        ["✓ Done."],
        "the Python client prints nothing here (D90)"
    );
    assert_eq!(shown(&[output("   ", Error)], 40), ["✗ Error."]);
    assert_eq!(
        shown(&[exchange("/clear", "", Info)], 40),
        ["› /clear"],
        "the line alone"
    );
    assert!(
        shown(&[output(" \n ", Info)], 40).is_empty(),
        "an exchange with nothing to show draws nothing"
    );
    assert!(shown(&[output("", Success)], 40).is_empty());
}

#[test]
fn inline_markup_is_styled_and_a_link_shows_its_text() {
    let rows = draw(
        &[output(
            "Use **bold** and *it* and `code` and [link](http://x.y) <https://a.b>",
            CommandLevel::Info,
        )],
        40,
        UNICODE,
    );
    assert_eq!(
        annotate(&rows),
        "|  Use [b:bold] and [i:it] and [code:code] and link\n|  https://a.b\n",
        "the Python client shows `\\link` here (D90)"
    );
}

#[test]
fn notes_follow_the_output_dim_in_the_gutter() {
    let rows = draw(
        &[Entry::Command(CommandExchange {
            line: "/provider".to_owned(),
            output: "Provider:  anthropic".to_owned(),
            level: CommandLevel::Info,
            notes: vec![
                "Form closed, nothing sent.".to_owned(),
                "a long note that has to wrap".to_owned(),
            ],
        })],
        24,
        UNICODE,
    );
    assert_eq!(
        annotate(&rows),
        "|[prompt:› ][user:/provider]\n|  Provider:  anthropic\n|  [d:Form closed, nothing]\n|  [d:sent.]\n|  [d:a long note that has]\n|  [d:to wrap]\n"
    );
}

#[test]
fn a_long_or_multi_line_command_wraps_under_its_prompt() {
    assert_eq!(
        shown(
            &[exchange(
                "/remember  keep  this\nand this line too",
                "",
                CommandLevel::Info
            )],
            14
        ),
        ["› /remember", "  keep  this", "  and this", "  line too"]
    );
}

#[test]
fn escape_sequences_in_command_text_never_reach_the_terminal() {
    let entries = [Entry::Command(CommandExchange {
        line: "/x\u{1b}[31m y\u{202e}z".to_owned(),
        output: concat!(
            "**Error:** bad\u{1b}[2J key\u{1b}]8;;https://evil.example\u{7}link\u{1b}]8;;\u{7}\n",
            "Name:   v\u{9b}31malue\u{7}\n\n",
            "| a\u{1b}[1m | b |\n|---|---|\n| 1\u{1b}P1;2q\u{1b}\\ | 2 |\n\n",
            "```\nco\u{1b}[5mde\n```"
        )
        .to_owned(),
        level: CommandLevel::Info,
        notes: vec!["no\u{1b}]0;title\u{7}te".to_owned()],
    })];
    // check_rows (in `draw`) rejects any control, bidi or other unsafe
    // character in any span; the words around each sequence survive.
    let rows = shown(&entries, 40);
    assert_eq!(
        rows,
        [
            "› /x yz",
            "✗ bad keylink",
            "  Name:   value",
            "",
            "  a  b",
            "  ────",
            "  1  2",
            "",
            "  code",
            "  note"
        ]
    );
}

#[test]
fn exchanges_sit_one_blank_row_apart_and_apart_from_a_summary_line() {
    let summary = Entry::TurnSummary(TurnSummary {
        duration: Some(Duration::from_millis(800)),
        outcome: Outcome::Complete,
        model: String::new(),
        context_stats: json!({"tokens_per_second": 42.0})
            .as_object()
            .cloned()
            .unwrap_or_default(),
        scripts: Vec::new(),
    });
    let user = Entry::User(UserMessage {
        text: "hello".to_owned(),
        attachments: Vec::new(),
        context_summary: String::new(),
        ..UserMessage::default()
    });
    let entries = [
        summary.clone(),
        exchange("/a", "one", CommandLevel::Info),
        exchange("/b", "two", CommandLevel::Info),
        user,
        exchange("/c", "three", CommandLevel::Info),
        summary,
    ];
    let rows = shown(&entries, 30);
    let rule = "─".repeat(30);
    assert_eq!(
        rows,
        [
            "",
            "❋ 0.8s · 42 t/s",
            "",
            "› /a",
            "  one",
            "",
            "› /b",
            "  two",
            "",
            &rule,
            "› hello",
            &rule,
            "",
            "› /c",
            "  three",
            "",
            "❋ 0.8s · 42 t/s"
        ]
    );
}

/// Command bodies: artifacts, aligned rows, tables, fences, lists and
/// headings, with hostile pieces mixed in.
const PIECES: &[&str] = &[
    "**Done.** ",
    "**Error:** ",
    "**Warning:**",
    "Provider:   anthropic",
    "    indented    row",
    "| a | b |\n|---|:---:|\n| 1 | 2 |",
    "```\ncode\tline\n```",
    "```rust\nfn main() {}\n```",
    "- item\n- other",
    "1. first",
    "### Heading",
    "---",
    "> quote",
    "**bold** *it* `code` [link](https://x.example)",
    "\n",
    "\n\n",
    "\t",
    " ",
    "日本語のテキスト",
    "🙂",
    "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "\u{1b}[31m",
    "\u{1b}]8;;https://evil.example\u{7}",
    "\u{9b}2J",
    "\u{202e}",
    "\r\n",
    "\u{7}",
];

fn body() -> impl Strategy<Value = String> {
    prop::collection::vec(0..PIECES.len(), 0..12)
        .prop_map(|picks| picks.into_iter().map(|pick| PIECES[pick]).collect())
}

fn level() -> impl Strategy<Value = CommandLevel> {
    prop_oneof![
        Just(CommandLevel::Info),
        Just(CommandLevel::Success),
        Just(CommandLevel::Warning),
        Just(CommandLevel::Error),
    ]
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 1000,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// Behavior 14 and 27: any exchange at any width from 1 to 200 draws
    /// rows no wider than the width, with no trailing space and nothing
    /// unsafe in a span (`check_rows`), and draws the same twice.
    #[test]
    fn any_exchange_fits_any_width_and_draws_the_same_twice(
        line in body(),
        out in body(),
        notes in prop::collection::vec(body(), 0..2),
        level in level(),
        width in 1usize..=200,
        unicode in any::<bool>(),
    ) {
        let caps = if unicode { UNICODE } else { ASCII };
        let entries = [Entry::Command(CommandExchange { line, output: out, level, notes })];
        let rows = draw(&entries, width, caps);
        prop_assert_eq!(rows, draw(&entries, width, caps));
    }
}
