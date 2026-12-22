//! Named regression cases: inputs that once committed rows a later chunk
//! changed (`PLAN.md` behavior 14, print-once), minimized by a differential
//! search and by earlier proptest runs. Each is checked at its original
//! width and at every width up to 60, since a row break landing elsewhere
//! hides it.

mod support;

use nym_core::row::Row;
use nym_render::{MarkdownStream, Theme};
use support::{FakeHighlighter, ctx, render_all, render_live, texts};

/// Streams `chunks` with a frame after each, as the terminal engine would,
/// and checks that the rows committed along the way equal a one-shot render,
/// and that after every chunk the committed rows plus the tail equal what a
/// fresh stream shows for the same text.
fn streams_like_one_shot(chunks: &[&str], width: usize) {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(width, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    let mut committed: Vec<Row> = Vec::new();
    let mut so_far = String::new();
    for chunk in chunks {
        stream.push(chunk);
        so_far.push_str(chunk);
        let (rows, tail) = stream.frame(&ctx);
        committed.extend(rows);
        let mut shown = committed.clone();
        shown.extend(tail);
        assert_eq!(
            texts(&shown),
            texts(&render_live(&so_far, &ctx)),
            "live rows after {so_far:?} at width {width}"
        );
        assert_eq!(shown, render_live(&so_far, &ctx), "styles after {so_far:?}");
    }
    stream.flush();
    committed.extend(stream.frame(&ctx).0);
    let whole = chunks.concat();
    let one_shot = render_all(&whole, &ctx);
    assert_eq!(
        texts(&committed),
        texts(&one_shot),
        "{chunks:?} streamed at width {width}"
    );
    assert_eq!(committed, one_shot, "styles of {chunks:?} at width {width}");
}

fn at_every_width(chunks: &[&str], width: usize) {
    streams_like_one_shot(chunks, width);
    for width in 1..=60 {
        streams_like_one_shot(chunks, width);
    }
}

/// Finding 2: the incomplete first line of a paragraph settled rows, then a
/// `|` and a delimiter row turned it into a table header, and the table never
/// showed (the mark pointed past it). A header must start with `|` (D43).
#[test]
fn a_first_line_that_gains_a_pipe_late_never_becomes_a_table() {
    at_every_width(
        &["Alpha beta gamma delta epsilon zeta ", "| eta\n--|--\n"],
        20,
    );
    at_every_width(
        &[
            "Feature comparison Python client vs Rust ",
            "| Notes\n---|---\nA | B\n\nDone.\n",
        ],
        30,
    );
}

/// Finding 3: a trailing backslash is literal at the end of a paragraph and
/// a hard break once a line follows, which narrows the last word.
#[test]
fn a_trailing_backslash_holds_its_word_until_the_next_line() {
    at_every_width(&["aaa bbb ccc\\\n", "ddd\n"], 13);
}

/// Finding 4: comments, processing instructions and quoted attribute values
/// can hold a `>` and still close later, turning styled text back into raw
/// text.
#[test]
fn inline_html_holding_a_gt_can_still_close() {
    at_every_width(
        &["An <!-- note > with *em* text in a comment", " -->\n"],
        20,
    );
    at_every_width(
        &[
            "Some <a title=\"x > *y* and more words here and",
            " there\">ok\n",
        ],
        20,
    );
    at_every_width(&["<?<a@a> ]", "?>"], 8);
}

/// Finding 5: a resolved span straddling the incomplete-end cap or the `|`
/// cap was never pulled back, so its styling committed and then dissolved.
#[test]
fn a_span_straddling_any_cap_is_held() {
    at_every_width(
        &[
            "Note: _this phrase is emphasized for a while_",
            "s and more\n",
        ],
        20,
    );
    at_every_width(&["Use the _private thing_", "field now\n"], 14);
    at_every_width(&["*aaa bbb ccc\n| ddd*\n", "|-|\n"], 12);
}

/// Finding 6: the last grapheme of an incomplete line can re-cluster with
/// what follows (a variation selector, a keycap mark) or vanish into markup
/// (an image bracket), moving a row break that had already committed.
#[test]
fn a_last_grapheme_that_can_recluster_holds_its_word() {
    at_every_width(&["Status Done\u{2714}", "\u{FE0F} ok\n"], 13);
    at_every_width(&["Status Done1", "\u{FE0F}\u{20E3} ok\n"], 13);
    at_every_width(&["Status Done#", "\u{FE0F}\u{20E3} ok\n"], 13);
    at_every_width(&["Status Done!", "[](u) ok\n"], 13);
    at_every_width(&["Status Done\u{2705}", "\u{FE0E} ok\n"], 14);
}

/// Finding 6, the lossy form: a text-presentation selector merged the emoji
/// into the word before it and the emoji was never printed at all.
#[test]
fn a_merged_emoji_is_still_printed() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(14, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    let mut committed = Vec::new();
    for chunk in ["Status Done\u{2705}", "\u{FE0E} ok\n"] {
        stream.push(chunk);
        committed.extend(stream.frame(&ctx).0);
    }
    stream.flush();
    committed.extend(stream.frame(&ctx).0);
    let shown: String = committed.iter().map(Row::text).collect();
    assert!(shown.contains('\u{2705}'), "{shown:?}");
}

/// Finding 8: the hard break that keeps neutralized definitions one per row
/// was inserted between definitions in different containers, where it is a
/// literal backslash that appears only once the second definition completes.
#[test]
fn definitions_in_different_containers_get_no_hard_break() {
    at_every_width(&["[1]:'\n>[a]:", "\n", "a"], 8);
}

/// Found by the generated-reply property after the review fixes: a `]`
/// inside a resolved link's destination was taken as the match of an outer
/// `![`, so the outer image looked impossible and its `![` committed as text
/// before the image closed.
#[test]
fn a_bracket_inside_a_link_destination_matches_nothing() {
    at_every_width(&["![[t](https://a.example/]x) ](h", "ttps://x.io/p)"], 1);
    at_every_width(
        &[
            "- - - ![[t](https://a.example/&#27;]8;;e)  \n      ](h",
            "ttps://x.io/p)",
        ],
        1,
    );
}

/// Found by the generated-reply property after the review fixes: the
/// header escape for a pipe-less table was computed on a parse that a
/// pending lazy-row edit earlier in the reply would change, and the line it
/// escaped ended up inside an indented code block, showing the inserted
/// backslash.
#[test]
fn a_header_escape_never_lands_inside_code() {
    let reply = "> - 1) | [t](https://a.example/&#27;]8;;e)wwwwwwwwwwwwwwwwwwwwwww | wwwww | wwwwwwww lambda |\n\
     >      |---|---|---|\n\
     >      alpha\n\
     >    alphaalpha\n\
     >          alphaalpha\n\
     >   2) wwwwwwwwwwwwwwwwwww gamma wwwwww  alphaalphawwwwwwww gamma wwwwwwwwwww alphaalpha theta alpha\n\
     >      ```\n\
     >    alpha\n\
     >      alphawwwwwwwwwwwwww gamma\n\
     >      alphaalphaalphaalpha\n\
     >      alpha\n\
     >    ```\n\
     >   3)     alpha\n\
     >          theta\n\
     >\n\
     >    <div>\n\
     >      alpha\n\
     >      </div>\n\
     > -     wwwwwwwwwwwwwwwwww\n\
     >\n\
     >   alpha |\n\
     >   |---|";
    at_every_width(&[reply], 1);
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let shown = texts(&render_all(reply, &ctx(80, &theme, &highlighter)));
    assert!(!shown.iter().any(|row| row.contains('\\')), "{shown:#?}");
}

/// Earlier proptest seed (`rows_are_clean_and_fit`): a code line `- ` kept
/// its trailing space.
#[test]
fn a_code_line_keeps_no_trailing_space() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let rows = render_all("```\n- ", &ctx(12, &theme, &highlighter));
    assert_eq!(texts(&rows), ["code", "-"]);
}

/// Earlier proptest seed (`width_change_mid_stream_loses_nothing`): CJK text
/// committed at 20 columns, then continued at 12, loses and repeats nothing.
#[test]
fn cjk_continued_at_another_width_loses_nothing() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let source = include_str!("fixtures/cjk_emoji.md");
    let [head, rest] = support::split_at(source, &[84])[..] else {
        panic!("the cut is inside the fixture");
    };
    let mut stream = MarkdownStream::new();
    stream.push(head);
    let mut rows = stream.frame(&ctx(20, &theme, &highlighter)).0;
    stream.push(rest);
    stream.flush();
    let narrow = ctx(12, &theme, &highlighter);
    rows.extend(stream.frame(&narrow).0);
    let visible = |rows: &[Row]| -> String {
        rows.iter()
            .flat_map(|row| row.text().chars().collect::<Vec<_>>())
            .filter(|c| !c.is_whitespace() && *c != '\u{258C}' && *c != '\u{2500}')
            .collect()
    };
    assert_eq!(visible(&rows), visible(&render_all(source, &narrow)));
}

/// Found by the replay property (about one case in 20,000): a `[` was judged
/// dead because a `]` followed by something other than `(` closed it, but
/// that `]` sat inside the unfinished destination of a link nested in the
/// bracket. The destination's `)` arrived, the inner link took the `]`, the
/// outer bracket closed further on as an image, and rows already printed as
/// literal `![` text were wrong.
#[test]
fn a_bracket_is_not_closed_by_what_an_unfinished_inner_link_may_still_take() {
    at_every_width(
        &[
            "![ one\ntwo three[t](https://a.example/x]8",
            ";;e) four](https://x.io/p)five six\n",
        ],
        1,
    );
    at_every_width(
        &[
            "see [the long words here and [t](https://a.example/x] more words after it",
            ") end](https://x.io/p) tail\n",
        ],
        12,
    );
}

/// The same trap with a code span: the `]` that seemed to close the bracket
/// ends up inside code once the backtick run closes.
#[test]
fn a_bracket_is_not_closed_by_what_an_unfinished_code_span_may_still_take() {
    at_every_width(
        &[
            "see [the long words here `and] more words after it",
            " code` end](https://x.io/p) tail\n",
        ],
        12,
    );
}

/// And with inline HTML: the `]` ends up inside a tag's attribute once the
/// tag closes.
#[test]
fn a_bracket_is_not_closed_by_what_an_unfinished_tag_may_still_take() {
    at_every_width(
        &[
            "see [the long words here <a title=\"and] more words after it",
            " x\"> end](https://x.io/p) tail\n",
        ],
        12,
    );
}

/// Found by the replay property (about one case in 80,000): a `***` run
/// followed by a variation selector was judged unable to open emphasis
/// (the selector was taken for punctuation, which it is not), so the rows
/// after it were printed, and a later `*` then closed it and restyled them.
/// Next to a character whose class is not certain, a run is held.
#[test]
fn a_run_before_a_mark_character_can_still_open_emphasis() {
    let source = "- -     alphaalpha\n- - alpha***\u{fe0f}\n    alphaalphawwwwwwwwwwwwwwwww a*b";
    let pieces: Vec<String> = source.chars().map(String::from).collect();
    let chunks: Vec<&str> = pieces.iter().map(String::as_str).collect();
    at_every_width(&chunks, 1);
    at_every_width(
        &[
            "one two **\u{fe0f}three four five six seven",
            " eight** nine\n",
        ],
        8,
    );
    at_every_width(
        &[
            "one two *\u{2014}three four five six seven",
            " eight* nine\n",
        ],
        8,
    );
}

/// The character before the run decides here: after a dash (punctuation
/// outside ASCII), a run that is followed by punctuation can open; after a
/// letter it could not. A run next to such a character is held either way.
#[test]
fn a_run_after_a_dash_and_before_punctuation_can_still_open_emphasis() {
    at_every_width(
        &[
            "one two\u{2014}**.three four five six seven",
            " eight** nine\n",
        ],
        8,
    );
}

/// Found by the replay property (about one case in 12,000 at high counts):
/// inline HTML (here a processing instruction) that closes on a last line
/// holding `|`. That line can still leave the paragraph as a table header,
/// which reopens the HTML, so the rows inside it (shown raw, quote markers
/// included) were printed and then no longer existed. A code span or inline
/// HTML across the limit is held from its start, like any resolved span.
#[test]
fn inline_html_closing_on_a_possible_table_header_is_held() {
    let source = "> - alpha<?\n>   alpha\n>   alpha\n>   alpha\n>   | ?>\n>   |---|";
    at_every_width(&[source], 1);
    let pieces: Vec<String> = source.chars().map(String::from).collect();
    let chunks: Vec<&str> = pieces.iter().map(String::as_str).collect();
    at_every_width(&chunks, 1);
    at_every_width(&["one <!-- two three\n| four -->\n", "|-|\n"], 12);
}

/// The same with a code span: its closing backtick sits on the line that
/// becomes a header, and the code styling of the lines above dissolves.
#[test]
fn a_code_span_closing_on_a_possible_table_header_is_held() {
    at_every_width(&["`aaa bbb ccc\n| ddd`\n", "|-|\n"], 12);
    at_every_width(&["see `aaa bbb ccc\n| ddd` eee\n", "|-|\n"], 6);
}

/// And at the other cap: the closing backtick ends an incomplete last word,
/// and one more backtick makes a longer run that closes nothing.
#[test]
fn a_code_span_closed_by_a_run_that_can_still_grow_is_held() {
    at_every_width(&["one two `three four five six`", "` seven\n"], 8);
    at_every_width(&["one two ``three four five six``", "` seven\n"], 8);
}
