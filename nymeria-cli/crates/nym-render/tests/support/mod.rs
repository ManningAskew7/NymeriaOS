//! Helpers shared by the markdown stream tests.
#![allow(dead_code)]

use std::cell::Cell;
use std::fmt::Write as _;

use nym_core::row::{Attrs, Color, Row, Span, Style};
use nym_render::{Highlighter, LineHighlighter, MarkdownStream, RenderCaps, RenderCtx, Theme};

pub const FIXTURES: &[(&str, &str)] = &[
    ("paragraphs", include_str!("../fixtures/paragraphs.md")),
    ("lists", include_str!("../fixtures/lists.md")),
    ("code_in_list", include_str!("../fixtures/code_in_list.md")),
    ("table", include_str!("../fixtures/table.md")),
    ("links", include_str!("../fixtures/links.md")),
    ("late_bold", include_str!("../fixtures/late_bold.md")),
    ("fences", include_str!("../fixtures/fences.md")),
    ("cjk_emoji", include_str!("../fixtures/cjk_emoji.md")),
    ("long_url", include_str!("../fixtures/long_url.md")),
    ("exact_width", include_str!("../fixtures/exact_width.md")),
    ("mixed", include_str!("../fixtures/mixed.md")),
];

/// A highlighter for tests: ready when told, knows the language `demo`, and
/// colors each line by its index in the block, so highlighting that loses
/// its place (state not carried, a line highlighted twice) shows up as a
/// different color.
#[derive(Default)]
pub struct FakeHighlighter {
    pub not_ready: Cell<bool>,
}

struct FakeLines {
    line: u8,
}

impl LineHighlighter for FakeLines {
    fn line(&mut self, line: &str) -> Vec<Span> {
        let style = Style::fg(Color::Indexed(16 + self.line));
        self.line = self.line.wrapping_add(1);
        vec![Span::styled(line, style)]
    }
}

impl Highlighter for FakeHighlighter {
    fn ready(&self) -> bool {
        !self.not_ready.get()
    }

    fn start(&self, lang: &str) -> Option<Box<dyn LineHighlighter>> {
        (lang == "demo").then(|| Box::new(FakeLines { line: 0 }) as Box<dyn LineHighlighter>)
    }
}

pub fn ctx<'a>(width: usize, theme: &'a Theme, highlighter: &'a dyn Highlighter) -> RenderCtx<'a> {
    RenderCtx {
        width,
        theme,
        caps: RenderCaps::default(),
        highlighter,
    }
}

/// The reply delivered at once and flushed: its final rows.
pub fn render_all(source: &str, ctx: &RenderCtx<'_>) -> Vec<Row> {
    let mut stream = MarkdownStream::new();
    stream.push(source);
    stream.flush();
    stream.frame(ctx).0
}

/// The reply delivered in `chunks`, a frame after each, then flushed: the
/// rows committed along the way.
pub fn render_chunked(chunks: &[&str], ctx: &RenderCtx<'_>) -> Vec<Row> {
    let mut stream = MarkdownStream::new();
    let mut rows = Vec::new();
    for chunk in chunks {
        stream.push(chunk);
        rows.extend(stream.frame(ctx).0);
    }
    stream.flush();
    rows.extend(stream.frame(ctx).0);
    rows
}

/// Every row of `source` so far, final or not, as a fresh stream shows it.
pub fn render_live(source: &str, ctx: &RenderCtx<'_>) -> Vec<Row> {
    let mut stream = MarkdownStream::new();
    stream.push(source);
    let (mut rows, tail) = stream.frame(ctx);
    rows.extend(tail);
    rows
}

/// One frame as text: the rows committed and the tail.
pub fn frame_texts(stream: &mut MarkdownStream, ctx: &RenderCtx<'_>) -> (Vec<String>, Vec<String>) {
    let (committed, tail) = stream.frame(ctx);
    (texts(&committed), texts(&tail))
}

/// Splits `source` at the given byte offsets, each moved back to a char
/// boundary.
pub fn split_at<'s>(source: &'s str, cuts: &[usize]) -> Vec<&'s str> {
    let mut points: Vec<usize> = cuts
        .iter()
        .map(|&cut| {
            let mut at = cut.min(source.len());
            while !source.is_char_boundary(at) {
                at -= 1;
            }
            at
        })
        .collect();
    points.sort_unstable();
    points.dedup();
    let mut chunks = Vec::new();
    let mut start = 0;
    for point in points {
        if point > start {
            chunks.push(&source[start..point]);
            start = point;
        }
    }
    chunks.push(&source[start..]);
    chunks
}

pub fn texts(rows: &[Row]) -> Vec<String> {
    rows.iter().map(Row::text).collect()
}

fn slot(color: Color, theme: &Theme) -> String {
    let named = [
        (theme.heading, "heading"),
        (theme.separator, "sep"),
        (theme.code_inline, "code"),
        (theme.diagnostic, "diag"),
        (theme.thinking, "quote"),
        (theme.artifact, "link"),
    ];
    match named.iter().find(|(c, _)| *c == color) {
        Some((_, name)) => (*name).to_owned(),
        None => match color {
            Color::Rgb(r, g, b) => format!("#{r:02x}{g:02x}{b:02x}"),
            Color::Indexed(i) => format!("i{i}"),
            Color::Default => String::new(),
        },
    }
}

fn style_tag(span: &Span, theme: &Theme) -> Option<String> {
    let mut parts = Vec::new();
    if span.style.fg != Color::Default {
        parts.push(slot(span.style.fg, theme));
    }
    for (attr, name) in [
        (Attrs::BOLD, "b"),
        (Attrs::ITALIC, "i"),
        (Attrs::STRIKE, "s"),
        (Attrs::UNDERLINE, "u"),
        (Attrs::DIM, "d"),
    ] {
        if span.style.attrs.contains(attr) {
            parts.push(name.to_owned());
        }
    }
    if let Some(link) = &span.link {
        parts.push(format!("->{link}"));
    }
    (!parts.is_empty()).then(|| parts.join(","))
}

/// Rows as reviewable text: `|` starts a row that ends in a line break, `~`
/// one that soft-wraps into the next. Styled runs show as `[style:text]`;
/// whitespace-only runs are left plain.
pub fn annotate(rows: &[Row], theme: &Theme) -> String {
    let mut out = String::new();
    for row in rows {
        out.push(if row.soft_wrap { '~' } else { '|' });
        for span in &row.spans {
            match style_tag(span, theme) {
                Some(tag) if !span.text.trim().is_empty() => {
                    let _ = write!(out, "[{tag}:{}]", span.text);
                }
                _ => out.push_str(&span.text),
            }
        }
        out.push('\n');
    }
    out
}
