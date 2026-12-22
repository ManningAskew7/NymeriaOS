//! Golden snapshots of the rendered look, per fixture, at 40 and 80 columns.
//!
//! Format (see `support::annotate`): `|` starts a hard row, `~` a row that
//! soft-wraps into the next; styled runs are `[style:text]` with style named
//! by theme slot (`heading`, `sep`, `code`, `diag`, `quote`, `link`) plus
//! attributes (`b` bold, `i` italic, `s` strike) and `->target` for an OSC 8
//! link.

mod support;

use nym_render::{RenderCaps, RenderCtx, Theme};
use support::{FIXTURES, FakeHighlighter, annotate, ctx, render_all};

#[test]
fn fixtures_render_as_reviewed() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    for (name, source) in FIXTURES {
        for width in [40, 80] {
            let rows = render_all(source, &ctx(width, &theme, &highlighter));
            insta::assert_snapshot!(format!("{name}_{width}"), annotate(&rows, &theme));
        }
    }
}

#[test]
fn ascii_glyphs_and_terminal_hyperlinks() {
    let theme = Theme::default();
    let highlighter = FakeHighlighter::default();
    let source = "- item\n\n> quoted\n\n---\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n\
                  A [safe link](https://example.com) and an [unsafe one](file:///etc/passwd).\n";
    let ascii = RenderCtx {
        caps: RenderCaps {
            unicode: false,
            hyperlinks: true,
            color: true,
        },
        ..ctx(40, &theme, &highlighter)
    };
    insta::assert_snapshot!(annotate(&render_all(source, &ascii), &theme));
}
