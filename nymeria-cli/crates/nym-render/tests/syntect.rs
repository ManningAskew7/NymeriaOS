//! The syntect-backed highlighter (its own test binary: the syntax set is
//! loaded once per process, so "not ready yet" is only observable here).
#![cfg(feature = "syntect")]

mod support;

use std::collections::HashSet;

use nym_render::{Highlighter, MarkdownStream, SyntectHighlighter, Theme, highlight};
use support::{ctx, render_all, texts};

#[test]
fn loads_lazily_and_highlights_with_state_across_lines() {
    let highlighter = SyntectHighlighter;
    let theme = Theme::default();
    let ctx = ctx(60, &theme, &highlighter);
    let source = "```rust\n/* a comment\nstill the comment */\nfn main() { let x = 1; }\n```\n";

    // Before the load, the lines wait and the stream asks for the load.
    let mut stream = MarkdownStream::new();
    stream.push(source);
    stream.flush();
    assert!(!highlighter.ready());
    assert_eq!(texts(&stream.frame(&ctx).0), ["rust"]);
    assert!(stream.wants_highlighter());

    highlight::load_syntaxes();
    assert!(highlighter.ready());
    let rows = stream.frame(&ctx).0;
    assert_eq!(
        texts(&rows),
        [
            "/* a comment",
            "still the comment */",
            "fn main() { let x = 1; }"
        ]
    );
    // Line 2 is still inside the comment: same style as line 1, which only
    // holds if parser state carried across lines.
    assert_eq!(rows[0].spans[0].style, rows[1].spans[0].style);
    let code_styles: HashSet<_> = rows[2].spans.iter().map(|span| span.style).collect();
    assert!(
        code_styles.len() >= 3,
        "keywords, names and numbers differ: {code_styles:?}"
    );
    // Live equals a fresh render.
    assert_eq!(rows, render_all(source, &ctx)[1..]);

    // An unknown language is plain, and does not wait.
    assert!(highlighter.start("no-such-language").is_none());
}
