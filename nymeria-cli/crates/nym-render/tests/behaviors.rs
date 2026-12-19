//! Expected behaviors 15, 16, 17 and 20 of PLAN section 6, plus copy
//! fidelity for code and the highlighter wait.

mod support;

use nym_core::row::Row;
use nym_core::text;
use nym_render::{MarkdownStream, RenderCaps, RenderCtx, Theme};
use support::{FakeHighlighter, ctx, frame_texts, render_all, texts};

/// Pushes `source` one word at a time (each word with the space before it),
/// calling `check` after every commit with the rows committed so far and the
/// current tail.
fn stream_words(source: &str, ctx: &RenderCtx<'_>, mut check: impl FnMut(&str, &[Row], &[Row])) {
    let mut stream = MarkdownStream::new();
    let mut committed = Vec::new();
    let mut pushed = String::new();
    for (index, word) in source.split(' ').enumerate() {
        let chunk = if index == 0 {
            word.to_owned()
        } else {
            format!(" {word}")
        };
        stream.push(&chunk);
        pushed.push_str(&chunk);
        let (rows, tail) = stream.frame(ctx);
        committed.extend(rows);
        check(&pushed, &committed, &tail);
    }
}

const PLAIN: &str = "Plain prose streams in word by word, as one long line the model never \
                     breaks, and every wrapped row but the last should be committed while the \
                     line is still growing, because greedy wrapping cannot change an earlier row.";

#[test]
fn eb15_plain_paragraph_shows_at_most_one_provisional_row() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let mut most_committed = 0;
    stream_words(PLAIN, &ctx, |_, committed, tail| {
        assert!(
            tail.len() <= 1,
            "tail {:?} after committing {:?}",
            texts(tail),
            texts(committed)
        );
        most_committed = committed.len();
    });
    // The paragraph is five rows at 40 columns; four of them settle before
    // the line ever completes.
    assert_eq!(most_committed, render_all(PLAIN, &ctx).len() - 1);
}

/// The opener of `marker` (an open bold phrase, code span or link) keeps
/// every row from its own row onward provisional until the closer arrives;
/// rows before it settle.
fn eb15_open_markup_holds_rows_from_its_opener(opener: &str, closer: &str) {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let intro = "Settled words come first and fill a couple of rows before the markup starts";
    let held = "this phrase stays open for long enough to wrap over several rows of the terminal";
    let after = "and the rest of the paragraph follows the closer for a while";
    let source = format!("{intro} {opener}{held}{closer} {after}");
    let open_at = intro.len() + 1;
    let close_at = open_at + opener.len() + held.len();
    stream_words(&source, &ctx, |pushed, committed, tail| {
        let shown = texts(committed).join(" ");
        if pushed.len() > open_at && pushed.len() < close_at + closer.len() {
            // While open: nothing from the opener's row on is committed, so no
            // committed row contains a word of the held phrase.
            assert!(
                !shown.contains("phrase"),
                "committed {shown:?} while the markup was open"
            );
            assert!(!tail.is_empty());
        }
        if pushed.len() > open_at + 40 && pushed.len() < close_at {
            assert!(
                shown.contains("Settled words"),
                "rows before the opener should settle, committed {shown:?}"
            );
            assert!(
                tail.len() >= 2,
                "an open phrase over several rows shows them all"
            );
        }
        if pushed.ends_with("closer") || pushed.ends_with("while") {
            assert!(tail.len() <= 1, "after the closer: tail {:?}", texts(tail));
        }
    });
}

#[test]
fn eb15_open_bold_holds_its_rows() {
    eb15_open_markup_holds_rows_from_its_opener("**", "**");
}

#[test]
fn eb15_open_code_span_holds_its_rows() {
    eb15_open_markup_holds_rows_from_its_opener("`", "`");
}

#[test]
fn eb15_open_link_holds_its_rows() {
    eb15_open_markup_holds_rows_from_its_opener("[", "](https://example.com/x)");
}

#[test]
fn eb15_a_growing_last_word_that_can_shrink_holds_the_row_before_it() {
    // At 20 columns `&am` does not fit after the sixteen `a`s, but the `&`
    // that `&amp;` becomes does: the first row must wait for the entity.
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(20, &theme, &highlighter);
    let chunks = ["aaaaaaaaaaaaaaaa &am", "p; tail words\n"];
    assert_eq!(
        support::render_chunked(&chunks, &ctx),
        render_all(&chunks.concat(), &ctx)
    );
    assert_eq!(
        texts(&render_all(&chunks.concat(), &ctx))[0],
        "  aaaaaaaaaaaaaaaa &"
    );
}

#[test]
fn eb15_literal_asterisks_hold_nothing() {
    // `2 * 3` cannot open emphasis, so it must not hold rows back.
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(30, &theme, &highlighter);
    let source = "Arithmetic like 2 * 3 = 6 and snake_case_names are literal text, never emphasis, so rows settle.";
    stream_words(source, &ctx, |_, _, tail| {
        assert!(tail.len() <= 1, "tail {:?}", texts(tail));
    });
}

#[test]
fn eb16_code_lines_commit_before_the_fence_closes() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("Intro.\n\n```demo\nfirst()\nsecond()\nthi");
    let (committed, tail) = frame_texts(&mut stream, &ctx);
    assert_eq!(committed, ["  Intro.", "", "demo", "first()", "second()"]);
    assert_eq!(tail, ["thi"]);

    stream.push("rd()\n");
    assert_eq!(
        frame_texts(&mut stream, &ctx),
        (vec!["third()".to_owned()], vec![])
    );
    stream.push("```\n\nAfter.\n");
    stream.flush();
    assert_eq!(frame_texts(&mut stream, &ctx).0, ["", "  After."]);
}

#[test]
fn eb16_a_shorter_fence_does_not_close_a_longer_one() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("````\n```\nstill code\n");
    assert_eq!(
        frame_texts(&mut stream, &ctx).0,
        ["code", "```", "still code"]
    );
    stream.push("````\ntext\n");
    stream.flush();
    assert_eq!(frame_texts(&mut stream, &ctx).0, ["", "  text"]);
}

#[test]
fn eb16_a_fence_in_a_list_item_ends_with_the_item() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("- Run:\n  ```\n  make\n");
    assert_eq!(
        frame_texts(&mut stream, &ctx).0,
        ["   • Run:", "", "code", "make"]
    );
    // The unindented line ends the item and so the fence: it is prose.
    stream.push("Then rest.\n");
    stream.flush();
    assert_eq!(frame_texts(&mut stream, &ctx).0, ["", "  Then rest."]);
}

#[test]
fn eb16_code_waits_for_the_highlighter_then_commits_highlighted() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    highlighter.not_ready.set(true);
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("```demo\none\ntwo\n```\n");
    stream.flush();
    // The label is final; the lines wait (shown in the tail, plain).
    assert_eq!(
        frame_texts(&mut stream, &ctx),
        (
            vec!["demo".to_owned()],
            vec!["one".to_owned(), "two".to_owned()]
        )
    );
    assert!(stream.wants_highlighter());
    assert!(stream.is_flushed());
    assert!(!stream.is_finished());

    highlighter.not_ready.set(false);
    let (rows, tail) = stream.frame(&ctx);
    assert!(tail.is_empty());
    assert!(stream.is_finished());
    // Highlighted as a replay would be: by line index, from the first line.
    assert_eq!(rows, render_all("```demo\none\ntwo\n```\n", &ctx)[1..]);
    assert_ne!(rows[0].spans[0].style, rows[1].spans[0].style);
}

#[test]
fn eb16_unhighlighted_code_does_not_wait() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    highlighter.not_ready.set(true);
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("```\nplain\n");
    assert_eq!(frame_texts(&mut stream, &ctx).0, ["code", "plain"]);
    assert!(!stream.wants_highlighter());
}

#[test]
fn eb17_nothing_of_a_table_commits_before_it_is_complete() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(60, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("Before.\n\n");
    assert_eq!(frame_texts(&mut stream, &ctx).0, ["  Before."]);
    for line in [
        "| name | value |\n",
        "| --- | --- |\n",
        "| a | 1 |\n",
        "| a much longer name | 2 |\n",
    ] {
        stream.push(line);
        let (committed, tail) = frame_texts(&mut stream, &ctx);
        assert!(
            committed.is_empty(),
            "committed part of a table after {line:?}"
        );
        // A later row widens the first column: the tail shows the table as
        // it stands, and it all commits once a non-table line arrives.
        if line.contains("longer") {
            assert_eq!(tail[1], "  name                value");
        }
    }
    stream.push("After");
    assert!(
        frame_texts(&mut stream, &ctx).0.is_empty(),
        "an incomplete line might still be a row"
    );
    stream.push(".\n");
    let (rows, tail) = frame_texts(&mut stream, &ctx);
    assert_eq!(
        rows,
        [
            "",
            "  name                value",
            "  ─────────────────────────",
            "  a                   1",
            "  a much longer name  2",
        ]
    );
    // The paragraph after it is a single row that can still grow.
    assert_eq!(tail, ["", "  After."]);
}

#[test]
fn eb17_a_pipe_line_waits_for_the_next_line() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(20, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    // Long enough to wrap: without the hold, its first rows would settle and
    // then become a table header.
    stream.push("| left column | right column | third column |\n");
    assert!(frame_texts(&mut stream, &ctx).0.is_empty());
    stream.push("| --- | --- | --- |\n");
    assert!(frame_texts(&mut stream, &ctx).0.is_empty());
}

#[test]
fn eb17_a_header_without_a_leading_pipe_is_paragraph_text_in_any_chunking() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(30, &theme, &highlighter);
    let reply = "Feature comparison Python client vs Rust | Notes\n---|---\nA | B\n\nDone.\n";
    let one_shot = render_all(reply, &ctx);
    assert_eq!(
        texts(&one_shot),
        [
            "  Feature comparison Python",
            "  client vs Rust | Notes",
            "  ---|--- A | B",
            "",
            "  Done.",
        ]
    );
    // Split anywhere into two chunks, or word by word: the same rows.
    for (at, _) in reply.char_indices().skip(1) {
        let (head, rest) = reply.split_at(at);
        assert_eq!(
            support::render_chunked(&[head, rest], &ctx),
            one_shot,
            "split before byte {at}"
        );
    }
    stream_words(reply, &ctx, |pushed, committed, _| {
        assert!(
            one_shot.starts_with(committed),
            "after {pushed:?} committed {:?}",
            texts(committed)
        );
    });
    // With a leading pipe it is a table, held until complete.
    let table = render_all("| Feature | Notes |\n---|---\nA | B\n", &ctx);
    assert!(texts(&table).iter().any(|row| row.contains('\u{2500}')));
}

#[test]
fn eb20_control_sequences_never_reach_a_span() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let hostile = "Red \u{1b}[31mtext\u{1b}[0m, a bell\u{7}, a C1 CSI \u{9b}2J, \
                   a title \u{1b}]0;pwned\u{7}, an OSC 8 \u{1b}]8;;https://evil\u{1b}\\link\u{1b}]8;;\u{1b}\\, \
                   bidi \u{202e}reversed\u{202c} and \u{2066}isolated\u{2069}.\n\n\
                   | cell \u{1b}[2J | b |\n|---|---|\n| \u{202e}x | y |\n\n\
                   ```demo\nprint(\"\u{1b}[31m\")\u{7}\n```\n\n\
                   [link](https://ok.example/\u{1b}[31m) and [other](javascript:\u{1b}x)\n\n\
                   Refs &#27;[2J&#27;]0;pwned&#7; &#x9b;2J &#x202E;evil&#x202C; zero&#x200B;width \
                   &#2; &#xE; &#x202a; and [x](https://a.example/&#27;]8;;evil&#x202E;&#x200B;) \
                   ![alt &#x9b;](u&#7;) end\n\n\
                   | &#27;[2J | &#x202E;b |\n|---|---|\n| c | d |\n\n\
                   ```&#27;[31m&#x9b;&#x202E;&#x200B;\ncode\n```\n";
    for caps in [
        RenderCaps::default(),
        RenderCaps {
            unicode: false,
            hyperlinks: true,
        },
    ] {
        let ctx = RenderCtx {
            caps,
            ..ctx(30, &theme, &highlighter)
        };
        let mut stream = MarkdownStream::new();
        stream.push(hostile);
        let (mut rows, tail) = stream.frame(&ctx);
        rows.extend(tail);
        rows.extend(render_all(hostile, &ctx));
        assert!(!rows.is_empty());
        for span in rows.iter().flat_map(|row| &row.spans) {
            assert!(
                !span
                    .text
                    .chars()
                    .any(|c| text::is_unsafe_char(c) || c == '\t' || c == '\n'),
                "unsafe character in span {:?}",
                span.text
            );
            if let Some(link) = &span.link {
                assert!(
                    text::is_safe_link_target(link),
                    "unsafe link target {link:?}"
                );
            }
        }
    }
}

/// What copying a code block gives back: every line byte for byte, except
/// that a tab comes back as spaces to the next multiple of four columns and
/// trailing whitespace is dropped (the engine's width accounting and its
/// no-trailing-space rule need both; the Python client expands tabs too).
#[test]
fn code_lines_copy_back_exactly_except_tabs_and_trailing_blanks() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let lines = [
        "fn main() { println!(\"a line that is much longer than the twenty-four columns\"); }",
        "\tlet tabbed = \"日本語のテキストも混ざった長い行\";",
        "short",
        "",
        "exactly-twenty-four-cols",
        "trailing blanks   ",
        "trailing tab\t",
        "a\tb",
    ];
    let source = format!("```demo\n{}\n```\n", lines.join("\n"));
    let rows = render_all(&source, &ctx(24, &theme, &highlighter));
    let mut copied = vec![String::new()];
    for row in &rows[1..] {
        if let Some(line) = copied.last_mut() {
            line.push_str(&row.text());
        }
        if !row.soft_wrap {
            copied.push(String::new());
        }
    }
    copied.pop();
    let expected = [
        lines[0],
        "    let tabbed = \"日本語のテキストも混ざった長い行\";",
        "short",
        "",
        "exactly-twenty-four-cols",
        "trailing blanks",
        "trailing tab",
        "a   b",
    ];
    assert_eq!(copied, expected);
    // The long line really was soft-wrapped, not cut.
    assert!(rows[1].soft_wrap);
}

#[test]
fn a_long_url_is_soft_wrapped_whole_and_short_words_never_break() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let url = "https://example.com/a/very/long/path/that/cannot/fit/in/thirty/columns";
    let source = format!("Open {url} now please.\n");
    let rows = render_all(&source, &ctx(30, &theme, &highlighter));
    // The URL starts its own row and its rows join back into it exactly.
    let start = rows
        .iter()
        .position(|row| row.soft_wrap)
        .expect("soft-wrapped rows");
    let mut joined = String::new();
    for row in &rows[start..] {
        joined.push_str(&row.text());
        if !row.soft_wrap {
            break;
        }
    }
    assert!(joined.trim_start().starts_with(url), "{joined:?}");
    assert_eq!(texts(&rows[..start]), ["  Open"]);
}

#[test]
fn flush_then_more_text_starts_a_new_document() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("Before the tool **call");
    stream.flush();
    assert_eq!(
        frame_texts(&mut stream, &ctx).0,
        ["  Before the tool **call"]
    );
    assert!(stream.is_finished());
    stream.push("after** it.\n");
    assert!(!stream.is_finished());
    stream.flush();
    assert_eq!(frame_texts(&mut stream, &ctx).0, ["", "  after** it."]);
}

#[test]
fn a_dash_line_after_a_paragraph_is_a_rule_and_changes_nothing_above_it() {
    // Setext headings are off (D24): the `---` under a paragraph ends it
    // with a rule instead of turning it into a heading, so the paragraph's
    // row is final once the next line shows it is not continued.
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("Not a heading.\n");
    assert_eq!(frame_texts(&mut stream, &ctx).0, Vec::<String>::new());
    stream.push("---\n");
    assert_eq!(
        frame_texts(&mut stream, &ctx).0,
        [
            "  Not a heading.",
            "",
            &format!("  {}", "\u{2500}".repeat(38))
        ]
    );
    stream.push("Next.\n");
    stream.flush();
    assert_eq!(frame_texts(&mut stream, &ctx).0, ["", "  Next."]);
}

#[test]
fn tight_and_loose_lists_look_the_same() {
    // A blank line arriving between items must not restyle the items above.
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let tight = render_all("- one\n- two\n- three\n", &ctx);
    let loose = render_all("- one\n\n- two\n\n- three\n", &ctx);
    assert_eq!(
        texts(&tight),
        [" \u{2022} one", " \u{2022} two", " \u{2022} three"].map(|row| format!("  {row}"))
    );
    assert_eq!(tight, loose);
}

#[test]
fn nothing_is_wider_than_the_terminal_even_when_it_cannot_fit() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(12, &theme, &highlighter);
    // Nine columns need more than twelve cells of gaps alone, and four
    // levels of nesting plus a quote eat the width before any text.
    let wide_table = "| a | b | c | d | e | f | g | h | i |\n|---|---|---|---|---|---|---|---|---|\n\
                      | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 |\n";
    let deep = "- a\n  - b\n    - c\n      - d\n        > quoted\n";
    for (source, values) in [
        (wide_table, &["a", "i", "1", "5", "9"][..]),
        (deep, &["d", "quoted"][..]),
    ] {
        let rows = render_all(source, &ctx);
        for row in &rows {
            assert!(
                row.width() <= 12,
                "{:?} is {} columns",
                row.text(),
                row.width()
            );
        }
        // Wrapped, not cut: every value is still on screen.
        let shown: String = rows.iter().map(Row::text).collect();
        for value in values {
            assert!(shown.contains(value), "{value} lost from {shown:?}");
        }
    }
}

#[test]
fn width_zero_renders_as_width_one() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let source = "Some words here.\n\n- an item\n\n```\n\u{65e5}\u{672c}\n```\n";
    let zero = render_all(source, &ctx(0, &theme, &highlighter));
    assert_eq!(zero, render_all(source, &ctx(1, &theme, &highlighter)));
    for row in zero.iter().filter(|row| !row.soft_wrap) {
        let text = row.text();
        assert_eq!(text.trim_end(), text, "trailing whitespace");
    }
}

#[test]
fn a_character_too_wide_for_the_terminal_keeps_its_line_joined() {
    // At one column each wide character gets a row of its own, but the rows
    // of one code line still soft-wrap into each other, so a copy returns
    // the line whole.
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let rows = render_all(
        "```\n\u{65e5}\u{672c}\u{8a9e}\n```\n",
        &ctx(1, &theme, &highlighter),
    );
    assert_eq!(texts(&rows[1..]), ["\u{65e5}", "\u{672c}", "\u{8a9e}"]);
    assert_eq!(
        rows[1..]
            .iter()
            .map(|row| row.soft_wrap)
            .collect::<Vec<_>>(),
        [true, true, false]
    );
}

#[test]
fn the_highlighter_request_clears_once_it_is_ready() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    highlighter.not_ready.set(true);
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("```demo\nx\n");
    let _ = stream.frame(&ctx);
    assert!(stream.wants_highlighter());
    highlighter.not_ready.set(false);
    let _ = stream.frame(&ctx);
    assert!(!stream.wants_highlighter());
}
