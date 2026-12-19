//! The styled row: what the renderer produces and the terminal engine writes.

use std::sync::Arc;

use crate::text;

/// A terminal color. Depth reduction happens in the terminal engine, so the
/// renderer always states the color it wants.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub enum Color {
    /// The terminal's own default foreground or background.
    #[default]
    Default,
    /// One of the 256 indexed colors; 0 to 15 are the user's ANSI palette.
    Indexed(u8),
    /// A 24-bit color.
    Rgb(u8, u8, u8),
}

/// Text attributes, as a bit set.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub struct Attrs(u8);

impl Attrs {
    pub const NONE: Self = Self(0);
    pub const BOLD: Self = Self(1);
    pub const DIM: Self = Self(1 << 1);
    pub const ITALIC: Self = Self(1 << 2);
    pub const UNDERLINE: Self = Self(1 << 3);
    pub const STRIKE: Self = Self(1 << 4);
    pub const REVERSE: Self = Self(1 << 5);

    #[must_use]
    pub const fn contains(self, other: Self) -> bool {
        self.0 & other.0 == other.0
    }

    #[must_use]
    pub const fn with(self, other: Self) -> Self {
        Self(self.0 | other.0)
    }

    #[must_use]
    pub const fn is_empty(self) -> bool {
        self.0 == 0
    }
}

impl std::ops::BitOr for Attrs {
    type Output = Self;

    fn bitor(self, rhs: Self) -> Self {
        self.with(rhs)
    }
}

/// Colors and attributes of a span.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub struct Style {
    pub fg: Color,
    pub bg: Color,
    pub attrs: Attrs,
}

impl Style {
    #[must_use]
    pub const fn fg(color: Color) -> Self {
        Self {
            fg: color,
            bg: Color::Default,
            attrs: Attrs::NONE,
        }
    }

    #[must_use]
    pub const fn on(mut self, color: Color) -> Self {
        self.bg = color;
        self
    }

    #[must_use]
    pub const fn attr(mut self, attrs: Attrs) -> Self {
        self.attrs = self.attrs.with(attrs);
        self
    }

    #[must_use]
    pub fn is_plain(&self) -> bool {
        *self == Self::default()
    }
}

/// A run of text in one style, optionally a hyperlink.
///
/// The text must not contain line feeds or tabs; the renderer lays those out
/// before building spans. The terminal engine drops any control character
/// that slips through.
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct Span {
    pub text: String,
    pub style: Style,
    /// Hyperlink target. Emitted only when the terminal supports hyperlinks
    /// and the target passes [`text::is_safe_link_target`].
    pub link: Option<Arc<str>>,
}

impl Span {
    #[must_use]
    pub fn plain(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            style: Style::default(),
            link: None,
        }
    }

    #[must_use]
    pub fn styled(text: impl Into<String>, style: Style) -> Self {
        Self {
            text: text.into(),
            style,
            link: None,
        }
    }
}

/// One physical terminal row.
///
/// `soft_wrap` marks a row whose logical line continues on the next row. The
/// engine writes such a row with no line break after it and lets the terminal
/// wrap, so the terminal knows both rows are one line: copy returns the
/// original line and the terminal reflows it on resize. A soft-wrapped row
/// must fill the width (or stop one column short before a wide character).
#[derive(Clone, Debug, Default, PartialEq, Eq, Hash)]
pub struct Row {
    pub spans: Vec<Span>,
    pub soft_wrap: bool,
}

impl Row {
    /// An empty row.
    #[must_use]
    pub const fn blank() -> Self {
        Self {
            spans: Vec::new(),
            soft_wrap: false,
        }
    }

    /// A single unstyled span.
    #[must_use]
    pub fn plain(text: impl Into<String>) -> Self {
        Self {
            spans: vec![Span::plain(text)],
            soft_wrap: false,
        }
    }

    #[must_use]
    pub fn from_spans(spans: Vec<Span>) -> Self {
        Self {
            spans,
            soft_wrap: false,
        }
    }

    /// Marks the row as continuing on the next one.
    #[must_use]
    pub fn soft_wrapped(mut self) -> Self {
        self.soft_wrap = true;
        self
    }

    /// Display width in columns.
    #[must_use]
    pub fn width(&self) -> usize {
        self.spans.iter().map(|span| text::width(&span.text)).sum()
    }

    /// The row's text without styling.
    #[must_use]
    pub fn text(&self) -> String {
        self.spans.iter().map(|span| span.text.as_str()).collect()
    }
}

/// Splits one logical line into soft-wrapped rows of at most `width` columns.
///
/// Every row but the last is marked `soft_wrap`. Styles are preserved across
/// the cut. A grapheme wider than `width` gets a row to itself.
#[must_use]
pub fn soft_wrap_line(spans: &[Span], width: usize) -> Vec<Row> {
    let width = width.max(1);
    let mut rows = Vec::new();
    let mut current: Vec<Span> = Vec::new();
    let mut used = 0;
    for span in spans {
        let mut piece = String::new();
        for grapheme in text::graphemes(&span.text) {
            let cells = text::grapheme_width(grapheme);
            if used + cells > width && used > 0 {
                if !piece.is_empty() {
                    current.push(Span {
                        text: std::mem::take(&mut piece),
                        ..span.clone()
                    });
                }
                rows.push(Row {
                    spans: std::mem::take(&mut current),
                    soft_wrap: true,
                });
                used = 0;
            }
            piece.push_str(grapheme);
            used += cells;
        }
        if !piece.is_empty() {
            current.push(Span {
                text: piece,
                ..span.clone()
            });
        }
    }
    rows.push(Row {
        spans: current,
        soft_wrap: false,
    });
    rows
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn soft_wrap_line_fills_every_row_but_the_last() {
        let rows = soft_wrap_line(&[Span::plain("abcdefghij")], 4);
        let texts: Vec<_> = rows.iter().map(Row::text).collect();
        assert_eq!(texts, ["abcd", "efgh", "ij"]);
        assert_eq!(
            rows.iter().map(|r| r.soft_wrap).collect::<Vec<_>>(),
            [true, true, false]
        );
    }

    #[test]
    fn soft_wrap_line_exact_fit_leaves_no_empty_trailing_row() {
        let rows = soft_wrap_line(&[Span::plain("abcd")], 4);
        assert_eq!(rows.len(), 1);
        assert!(!rows[0].soft_wrap);
    }

    #[test]
    fn soft_wrap_line_keeps_wide_cells_whole_and_styles_intact() {
        let bold = Style::default().attr(Attrs::BOLD);
        let rows = soft_wrap_line(&[Span::plain("a"), Span::styled("日本語", bold)], 4);
        assert_eq!(
            rows[0].text(),
            "a日",
            "the second wide cell would straddle the margin"
        );
        assert_eq!(rows[0].width(), 3);
        assert_eq!(rows[1].text(), "本語");
        assert_eq!(rows[0].spans[1].style, bold);
        assert_eq!(rows[1].spans[0].style, bold);
    }

    #[test]
    fn soft_wrap_line_of_nothing_is_one_blank_row() {
        assert_eq!(soft_wrap_line(&[], 10), [Row::blank()]);
    }

    #[test]
    fn attrs_combine_and_test() {
        let both = Attrs::BOLD | Attrs::ITALIC;
        assert!(both.contains(Attrs::BOLD));
        assert!(!both.contains(Attrs::DIM));
        assert!(Attrs::NONE.is_empty());
    }
}
