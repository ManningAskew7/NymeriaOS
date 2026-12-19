//! A reply's chunks are cleaned as one text: an escape sequence or a CRLF
//! cut between two pushes renders exactly as the uncut text does.

mod support;

use nym_render::{MarkdownStream, Theme};
use support::{FakeHighlighter, ctx, render_all, texts};

#[test]
fn an_escape_sequence_or_crlf_cut_anywhere_renders_as_uncut() {
    let source = "Before \u{1b}[1;31mred\u{1b}[0m and \u{1b}]8;;https://x.io\u{7}link\
                  \u{1b}]8;;\u{7} end.\r\nSame paragraph\r\n\r\nNext \u{9b}2J paragraph.\n";
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let uncut = render_all(source, &ctx);
    assert_eq!(
        texts(&uncut),
        [
            "  Before red and link end. Same",
            "  paragraph",
            "",
            "  Next  paragraph.",
        ],
        "sequences go whole and CRLF is one line break"
    );
    for (cut, _) in source.char_indices().skip(1) {
        let mut stream = MarkdownStream::new();
        stream.push(&source[..cut]);
        let mut rows = stream.frame(&ctx).0;
        stream.push(&source[cut..]);
        stream.flush();
        rows.extend(stream.frame(&ctx).0);
        assert_eq!(rows, uncut, "cut at byte {cut}: {:?}", &source[..cut]);
    }
}

#[test]
fn a_sequence_left_open_at_a_flush_does_not_swallow_the_next_document() {
    // An OSC string never terminated before the reply was flushed (at a
    // tool row, say) is dropped with that text; what is pushed afterwards
    // starts clean instead of being read as the rest of the string.
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let ctx = ctx(40, &theme, &highlighter);
    let mut stream = MarkdownStream::new();
    stream.push("Before \u{1b}]8;;https://x.io");
    stream.flush();
    let mut rows = stream.frame(&ctx).0;
    stream.push("After the tool.");
    stream.flush();
    rows.extend(stream.frame(&ctx).0);
    assert_eq!(texts(&rows), ["  Before", "", "  After the tool."]);
}
