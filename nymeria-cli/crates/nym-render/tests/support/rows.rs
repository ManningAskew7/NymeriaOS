//! Rows as reviewable text, for the snapshots.

use std::fmt::Write as _;

use nym_core::row::{Attrs, Color, Row, Span};

pub fn texts(rows: &[Row]) -> Vec<String> {
    rows.iter().map(Row::text).collect()
}

fn style_tag(span: &Span, name: &impl Fn(Color) -> String) -> Option<String> {
    let mut parts = Vec::new();
    if span.style.fg != Color::Default {
        parts.push(name(span.style.fg));
    }
    for (attr, letter) in [
        (Attrs::BOLD, "b"),
        (Attrs::ITALIC, "i"),
        (Attrs::STRIKE, "s"),
        (Attrs::UNDERLINE, "u"),
        (Attrs::DIM, "d"),
    ] {
        if span.style.attrs.contains(attr) {
            parts.push(letter.to_owned());
        }
    }
    if span.style.bg != Color::Default {
        parts.push(format!("on {}", name(span.style.bg)));
    }
    if let Some(link) = &span.link {
        parts.push(format!("->{link}"));
    }
    (!parts.is_empty()).then(|| parts.join(","))
}

/// `|` starts a row that ends in a line break, `~` one that soft-wraps into
/// the next. Styled runs show as `[style:text]`, a color as what `name`
/// calls it (`on <name>` for a background); whitespace-only runs are left
/// plain unless a background shows them.
pub fn annotate(rows: &[Row], name: impl Fn(Color) -> String) -> String {
    let mut out = String::new();
    for row in rows {
        out.push(if row.soft_wrap { '~' } else { '|' });
        for span in &row.spans {
            match style_tag(span, &name) {
                Some(tag) if !span.text.trim().is_empty() || span.style.bg != Color::Default => {
                    let _ = write!(out, "[{tag}:{}]", span.text);
                }
                _ => out.push_str(&span.text),
            }
        }
        out.push('\n');
    }
    out
}
