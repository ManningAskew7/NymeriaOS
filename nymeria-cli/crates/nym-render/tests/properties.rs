//! Property tests: chunking independence (EB14), print-once, row hygiene
//! and resume, over generated replies (the `grammar` module, ported from
//! review round 1's differential search) and over the fixture replies.
//!
//! Failures are not persisted: a real regression becomes a named test in
//! `regressions.rs`.

mod grammar;
mod support;

use grammar::Case;
use nym_core::row::Row;
use nym_core::text;
use nym_render::{MarkdownStream, RenderCtx, Theme};
use proptest::prelude::*;
use proptest::sample::Index;
use support::{FIXTURES, FakeHighlighter, ctx, render_all, render_chunked, render_live, split_at};

const WIDTHS: &[usize] = &[12, 20, 33, 40, 57, 80, 120];

fn fixture_and_width() -> impl Strategy<Value = (usize, usize)> {
    (0..FIXTURES.len(), 0..WIDTHS.len()).prop_map(|(fixture, width)| (fixture, WIDTHS[width]))
}

/// Pieces that open, close or reinterpret markdown constructs, appended after
/// a committed prefix to try to change rows that were already handed out.
const TRICKY: &[&str] = &[
    "**",
    "*",
    "_",
    "__",
    "~~",
    "~",
    "`",
    "``",
    "```",
    "\n```\n",
    "\n````\n",
    "[",
    "]",
    "](https://x.io/a)",
    "(",
    ")",
    "<b>",
    "<",
    ">",
    "</b>",
    "\n",
    "\n\n",
    "\n---\n",
    "\n===\n",
    "---",
    "===",
    "\n|---|---|\n",
    "| a | b |",
    "|",
    "\n- ",
    "- ",
    "\n1. ",
    "2. ",
    "\n# ",
    "#",
    "&amp;",
    "&",
    "\\",
    "  \n",
    "\n> ",
    " word",
    "word",
    "日本",
    "😀",
    " https://example.com/a/b/c/d/e ",
    "\t",
    "\n    code",
    "\n[x]: https://y.io\n",
    "\n~~~\n",
    " end.",
    "!",
    "![",
    "\n  ",
    "  - nested",
    "&#27;[2J",
    "&#x9b;",
    "&#x202E;",
    "&#x200B;",
    "&#7;",
    " [x](https://a.example/&#27;]8;;e&#x202E;)",
    "\n```&#27;[31m&#x9b;&#x202E;&#x200B;\n",
    "\u{FE0F}",
    "\u{FE0E}",
    "\u{20E3}",
    "1\u{FE0F}\u{20E3}",
    "\r\n",
];

fn tricky_tail() -> impl Strategy<Value = String> {
    prop::collection::vec(0..TRICKY.len(), 1..8)
        .prop_map(|picks| picks.into_iter().map(|pick| TRICKY[pick]).collect())
}

/// Streams `case` the way the terminal engine would, a frame after every
/// chunk, with the highlighter becoming ready at `case.ready_at`. Every
/// frame's rows are clean and, with the rows committed before them, equal
/// what a fresh stream shows for the same text. At the end the committed
/// rows equal a one-shot render, and a replay at two other widths equals a
/// one-shot render at that width.
fn streams_like_one_shot(case: &Case) -> Result<(), TestCaseError> {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    highlighter.not_ready.set(case.ready_at.is_some());
    let ctx = RenderCtx {
        width: case.width,
        theme: &theme,
        caps: case.caps,
        highlighter: &highlighter,
    };
    let mut stream = MarkdownStream::new();
    let mut committed: Vec<Row> = Vec::new();
    let mut so_far = String::new();
    for (index, chunk) in case.chunks.iter().enumerate() {
        if case.ready_at == Some(index) {
            highlighter.not_ready.set(false);
        }
        stream.push(chunk);
        so_far.push_str(chunk);
        let (rows, tail) = stream.frame(&ctx);
        for row in rows.iter().chain(&tail) {
            check_row(row, case.width)?;
        }
        committed.extend(rows);
        let mut shown = committed.clone();
        shown.extend(tail);
        let fresh = render_live(&so_far, &ctx);
        prop_assert!(
            shown == fresh,
            "after {:?} the stream shows\n{:#?}\na fresh stream\n{:#?}",
            so_far,
            support::texts(&shown),
            support::texts(&fresh),
        );
    }
    highlighter.not_ready.set(false);
    stream.flush();
    let (rows, tail) = stream.frame(&ctx);
    for row in &rows {
        check_row(row, case.width)?;
    }
    committed.extend(rows);
    prop_assert!(tail.is_empty() && stream.is_finished());
    let whole = case.chunks.concat();
    let one_shot = render_all(&whole, &ctx);
    prop_assert!(
        committed == one_shot,
        "committed\n{:#?}\none-shot\n{:#?}",
        support::texts(&committed),
        support::texts(&one_shot),
    );
    for width in [case.width + 7, case.width.saturating_sub(3).max(1)] {
        let other = RenderCtx { width, ..ctx };
        prop_assert_eq!(stream.replay(&other), render_all(&whole, &other));
    }
    Ok(())
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 160,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// EB14 and print-once over generated replies: whatever the reply, the
    /// chunking, the width and when the highlighter becomes ready, streaming
    /// commits exactly the rows of a one-shot render, and the live rows
    /// always equal a fresh render of the text so far.
    #[test]
    fn generated_replies_stream_like_one_shot(case in grammar::case()) {
        streams_like_one_shot(&case)?;
    }

    /// A resize replay in the middle of a reply (before its flush), then
    /// streaming on at the new width, gives what a one-shot render at the
    /// new width gives.
    #[test]
    fn a_replay_mid_stream_continues_at_the_new_width(
        case in grammar::case(),
        new_width in 1usize..=80,
        at in any::<Index>(),
    ) {
        let theme = Theme::default();
        let highlighter = FakeHighlighter::default();
        let before = RenderCtx {
            width: case.width,
            theme: &theme,
            caps: case.caps,
            highlighter: &highlighter,
        };
        let after = RenderCtx { width: new_width, ..before };
        let replay_at = at.index(case.chunks.len());
        let mut stream = MarkdownStream::new();
        let mut rows = Vec::new();
        for (index, chunk) in case.chunks.iter().enumerate() {
            stream.push(chunk);
            if index < replay_at {
                let _ = stream.frame(&before);
            } else {
                if index == replay_at {
                    rows = stream.replay(&after);
                }
                rows.extend(stream.frame(&after).0);
            }
        }
        stream.flush();
        rows.extend(stream.frame(&after).0);
        prop_assert_eq!(rows, render_all(&case.chunks.concat(), &after));
    }
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 200,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// EB14: any chunking (cuts anywhere, including inside fences, tables
    /// and multi-byte characters) commits exactly the rows of the reply
    /// delivered at once.
    #[test]
    fn any_chunking_commits_the_same_rows(
        (fixture, width) in fixture_and_width(),
        cuts in prop::collection::vec(0usize..4000, 0..60),
    ) {
        let theme = Theme::default();
        let highlighter = FakeHighlighter::default();
        let ctx = ctx(width, &theme, &highlighter);
        let source = FIXTURES[fixture].1;
        let chunks = split_at(source, &cuts);
        prop_assert_eq!(render_chunked(&chunks, &ctx), render_all(source, &ctx));
    }

    /// Print-once: what is committed for a prefix of a reply stays a prefix
    /// of the final rows whatever follows, even continuations built to close
    /// openers, turn lines into tables, rules or headings, and so on.
    #[test]
    fn committed_rows_survive_any_continuation(
        (fixture, width) in fixture_and_width(),
        cut in 0usize..4000,
        tail in tricky_tail(),
    ) {
        let theme = Theme::default();
        let highlighter = FakeHighlighter::default();
        let ctx = ctx(width, &theme, &highlighter);
        let source = FIXTURES[fixture].1;
        let prefix = split_at(source, &[cut])[0];

        let mut stream = MarkdownStream::new();
        stream.push(prefix);
        let committed = stream.frame(&ctx).0;
        let finished = render_all(&format!("{prefix}{tail}"), &ctx);
        prop_assert!(
            finished.starts_with(&committed),
            "committed {:#?}\nbut the finished reply renders {:#?}",
            support::texts(&committed),
            support::texts(&finished),
        );
    }

    /// The tail starts exactly where the committed rows stop: committed rows
    /// plus the tail equal the tail of a stream that committed nothing.
    #[test]
    fn tail_continues_the_committed_rows(
        (fixture, width) in fixture_and_width(),
        cuts in prop::collection::vec(0usize..4000, 1..20),
    ) {
        let theme = Theme::default();
        let highlighter = FakeHighlighter::default();
        let ctx = ctx(width, &theme, &highlighter);
        let source = FIXTURES[fixture].1;
        let mut stream = MarkdownStream::new();
        let mut committed = Vec::new();
        let mut so_far = String::new();
        for chunk in split_at(source, &cuts) {
            stream.push(chunk);
            so_far.push_str(chunk);
            let (rows, tail) = stream.frame(&ctx);
            committed.extend(rows);
            let mut shown = committed.clone();
            shown.extend(tail);
            prop_assert_eq!(shown, support::render_live(&so_far, &ctx));
        }
    }

    /// Rows are clean whatever the input: no trailing whitespace, no line
    /// feeds, tabs or control characters, and never wider than the width (a
    /// soft-wrapped row fills it, or stops one short before a wide cell).
    #[test]
    fn rows_are_clean_and_fit(
        (fixture, width) in fixture_and_width(),
        cut in 0usize..4000,
        tail in tricky_tail(),
    ) {
        let theme = Theme::default();
        let highlighter = FakeHighlighter::default();
        let ctx = ctx(width, &theme, &highlighter);
        let source = format!("{}{tail}", split_at(FIXTURES[fixture].1, &[cut])[0]);
        let mut stream = MarkdownStream::new();
        stream.push(&source);
        let (mut rows, tail) = stream.frame(&ctx);
        rows.extend(tail);
        rows.extend(render_all(&source, &ctx));
        for row in &rows {
            check_row(row, width)?;
        }
    }

    /// Resume after a width change (the `keep` and `smart` resize policies
    /// keep committed rows and go on at the new width): nothing is lost or
    /// repeated, and new rows fit the new width. The table fixture is left
    /// out: a table commits whole at one width, and its cells interleave
    /// differently at another, so its characters are not comparable.
    #[test]
    fn width_change_mid_stream_loses_nothing(
        fixture in (0..FIXTURES.len()).prop_filter("table", |f| FIXTURES[*f].0 != "table"),
        cut in 0usize..4000,
        (before, after) in (0..WIDTHS.len(), 0..WIDTHS.len()),
    ) {
        let theme = Theme::default();
        let highlighter = FakeHighlighter::default();
        let (before, after) = (WIDTHS[before], WIDTHS[after]);
        let source = FIXTURES[fixture].1;
        let [head, rest] = split_at(source, &[cut])[..] else {
            return Ok(());
        };
        let mut stream = MarkdownStream::new();
        stream.push(head);
        let mut rows = stream.frame(&ctx(before, &theme, &highlighter)).0;
        let switched = rows.len();
        stream.push(rest);
        stream.flush();
        rows.extend(stream.frame(&ctx(after, &theme, &highlighter)).0);
        for row in &rows[switched..] {
            check_row(row, after)?;
        }
        prop_assert_eq!(
            content(&rows),
            content(&render_all(source, &ctx(after, &theme, &highlighter))),
        );
    }

    /// Replay at any width equals a fresh render at that width.
    #[test]
    fn replay_matches_a_fresh_render(
        (fixture, width) in fixture_and_width(),
        first_width in 0..WIDTHS.len(),
    ) {
        let theme = Theme::default();
        let highlighter = FakeHighlighter::default();
        let source = FIXTURES[fixture].1;
        let mut stream = MarkdownStream::new();
        stream.push(source);
        stream.flush();
        let _ = stream.frame(&ctx(WIDTHS[first_width], &theme, &highlighter));
        let ctx = ctx(width, &theme, &highlighter);
        prop_assert_eq!(stream.replay(&ctx), render_all(source, &ctx));
        prop_assert!(stream.is_finished());
    }
}

fn check_row(row: &Row, width: usize) -> Result<(), TestCaseError> {
    let text = row.text();
    // A soft-wrapped row continues on the next one, so a space at its end
    // is the middle of the logical line, not trailing.
    if !row.soft_wrap {
        prop_assert_eq!(text.trim_end(), text.as_str(), "trailing whitespace");
    }
    prop_assert!(
        !text
            .chars()
            .any(|c| c == '\n' || c == '\t' || text::is_unsafe_char(c)),
        "a row holds a control character: {:?}",
        text
    );
    // A character wider than the terminal gets a row of its own.
    prop_assert!(
        row.width() <= width || text::graphemes(&text).count() == 1,
        "{} columns at width {width}: {:?}",
        row.width(),
        text
    );
    for span in &row.spans {
        if let Some(link) = &span.link {
            prop_assert!(text::is_safe_link_target(link), "link to {:?}", link);
        }
    }
    if row.soft_wrap {
        prop_assert!(
            row.width() + 1 >= width,
            "soft-wrapped row short of the margin: {:?}",
            text
        );
    }
    Ok(())
}

/// The visible characters of a rendering, in order, without whitespace and
/// without decoration whose amount depends on the width (a quote bar on
/// every row, rules as wide as the row). Where rows break is the only thing
/// a width changes, so this is width-independent for prose and code.
fn content(rows: &[Row]) -> String {
    rows.iter()
        .flat_map(|row| row.text().chars().collect::<Vec<_>>())
        .filter(|c| !c.is_whitespace() && *c != '▌' && *c != '─')
        .collect()
}
