//! The composer as live rows (PLAN 4.6; inventory 4.1; the Python client's
//! `input.py` composer and `repl_runtime.py` layout and styles): a rule above
//! and below in the `input_border` slot, the bold `› ` prompt glyph on the
//! text's first row, every later row indented by the glyph's width.
//!
//! ```text
//! ──────────────────────────────────────── ↑ 2 more ─
//! › the text, laid out by nym_core::composer::layout at
//!   composer_text_width(width) columns
//! ────────────────────────────────────────────────────
//! ```
//!
//! The rules carry what the Python client has no room for: a reverse search
//! names itself on the top rule, and text that scrolls says how many rows
//! are out of view on the rule at that side.
//!
//! While a form step takes what is typed, the glyph says so (`✎` for a text
//! field, `◉` for a list, as the Python client's prompt does) and a text
//! field's label sits on the top rule, where the Python client puts it
//! before the glyph (deviation D91): the glyph stays two columns wide, so
//! the text is laid out at one width whatever the form. A secret field's
//! text arrives masked from the layout (`LayoutRequest::mask`); nothing
//! here can show it.

use nym_core::composer::{Layout, SearchStatus};
use nym_core::row::{Attrs, Row, Span, Style};
use nym_core::text;

use crate::footer::{FooterCtx, clip};
use crate::plain::{collapse, truncate};

/// Columns the prompt glyph takes, and so the indent of every later row.
const PROMPT_WIDTH: usize = 2;

/// The composer's text rows at most (the Python client's `max_height`).
pub const MAX_COMPOSER_ROWS: usize = 6;

/// What the prompt glyph says.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum PromptState<'a> {
    #[default]
    Idle,
    /// A turn is running.
    Busy,
    /// The last submit was refused (an unreadable `@file`).
    Error,
    /// A form step takes what is typed. `field` is the label of its text
    /// field (`Some("")` draws `Input`); `None` on a list or action step,
    /// where typing filters the list. `busy` while a turn or the step's
    /// submit runs.
    Form { field: Option<&'a str>, busy: bool },
}

/// The composer as rows: the top rule, the text rows, the bottom rule.
/// Built only by [`composer_rows`], so it always has a text row and the
/// caret is on one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ComposerRows {
    pub(crate) top: Row,
    pub(crate) text: Vec<Row>,
    pub(crate) bottom: Row,
    /// The caret as (index into `text`, column).
    pub(crate) caret: (usize, usize),
}

impl ComposerRows {
    /// All rows, top rule to bottom rule.
    #[must_use]
    pub fn rows(&self) -> Vec<Row> {
        let mut rows = Vec::with_capacity(self.text.len() + 2);
        rows.push(self.top.clone());
        rows.extend(self.text.iter().cloned());
        rows.push(self.bottom.clone());
        rows
    }

    /// The caret as (row, column) inside [`Self::rows`].
    #[must_use]
    pub const fn caret(&self) -> (usize, usize) {
        (self.caret.0 + 1, self.caret.1)
    }

    /// How many text rows show, for [`crate::footer::footer_rows`].
    #[must_use]
    pub fn text_rows(&self) -> usize {
        self.text.len()
    }
}

/// The width to lay the composer's text out at, for a terminal `width`
/// columns wide: what is left beside the prompt glyph. Use it for both
/// `LayoutRequest::width` and `Context::width`, so the rows drawn are the
/// rows Up and Down move through. Never 0, which the layout reads as
/// "unknown".
#[must_use]
pub const fn composer_text_width(width: usize) -> usize {
    let text = width.saturating_sub(PROMPT_WIDTH);
    if text == 0 { 1 } else { text }
}

/// The composer for `layout`, as `nym_core::composer::layout` returned it
/// for a request at [`composer_text_width`]`(ctx.width)` (its guarantees,
/// at least one row and the caret on one, are this value's). Every row is
/// one terminal row no wider than `ctx.width` (at widths too narrow for the
/// glyph and a character, the text is cut), and the caret is inside the
/// rows. `search` is the reverse search in progress, if any.
#[must_use]
pub fn composer_rows(
    layout: &Layout,
    prompt: PromptState<'_>,
    search: Option<SearchStatus<'_>>,
    ctx: &FooterCtx<'_>,
) -> ComposerRows {
    let width = ctx.width.max(1);
    let theme = ctx.theme;
    let glyph = match (ctx.caps.unicode, prompt) {
        (false, _) => "> ",
        (true, PromptState::Form { field: Some(_), .. }) => "✎ ",
        (true, PromptState::Form { field: None, .. }) => "◉ ",
        (true, _) => "› ",
    };
    let color = match prompt {
        PromptState::Idle => theme.prompt,
        PromptState::Busy | PromptState::Form { busy: true, .. } => theme.prompt_busy,
        PromptState::Error => theme.prompt_error,
        PromptState::Form { busy: false, .. } => theme.status_accent,
    };
    let glyph_style = Style::fg(color).attr(Attrs::BOLD);

    let text = layout
        .rows
        .iter()
        .enumerate()
        .map(|(index, row)| {
            let lead = if layout.top == 0 && index == 0 {
                Span::styled(glyph, glyph_style)
            } else {
                Span::plain(" ".repeat(PROMPT_WIDTH))
            };
            let spans = std::iter::once(lead)
                .chain(row.spans.iter().map(|span| Span {
                    text: text::sanitize(&span.text).into_owned(),
                    ..span.clone()
                }))
                .collect();
            clip(Row::from_spans(spans), width)
        })
        .collect();

    let above = layout.top;
    let below = layout
        .total_rows
        .saturating_sub(layout.top + layout.rows.len());
    let (up, down) = if ctx.caps.unicode {
        ("↑", "↓")
    } else {
        ("^", "v")
    };
    let mark = |arrow: &str, count: usize| {
        (count > 0)
            .then(|| Span::styled(format!("{arrow} {count} more"), Style::fg(theme.separator)))
    };
    let field = match prompt {
        PromptState::Form {
            field: Some(label), ..
        } => {
            let label = collapse(label);
            let label = if label.is_empty() {
                "Input".to_owned()
            } else {
                label
            };
            Some(Span::styled(label, glyph_style))
        }
        _ => None,
    };
    // A search in progress is what the keys act on, so it wins the place.
    let label = search
        .map(|search| {
            let query = text::sanitize(search.query);
            if search.failing {
                Span::styled(
                    format!("(failed reverse-i-search)`{query}'"),
                    Style::fg(theme.prompt_busy),
                )
            } else {
                Span::styled(
                    format!("(reverse-i-search)`{query}'"),
                    Style::fg(theme.status_accent),
                )
            }
        })
        .or(field);

    ComposerRows {
        top: rule(ctx, label, mark(up, above)),
        text,
        bottom: rule(ctx, None, mark(down, below)),
        caret: (
            layout.caret.0,
            (PROMPT_WIDTH + layout.caret.1).min(width - 1),
        ),
    }
}

/// A full-width rule with an optional label near its left end and another
/// near its right end: `── left ────── right ─`. When both do not fit the
/// right one goes; the left one is cut to the room left, or goes too when
/// that is under four columns.
fn rule(ctx: &FooterCtx<'_>, left: Option<Span>, right: Option<Span>) -> Row {
    const LEAD: usize = 2;
    const TRAIL: usize = 1;
    let width = ctx.width.max(1);
    let style = Style::fg(ctx.theme.input_border);
    let rules =
        |count: usize| Span::styled(ctx.caps.glyphs().rule.to_string().repeat(count), style);
    // A label costs its text and a space on each side.
    let cost = |label: &Option<Span>| label.as_ref().map_or(0, |span| text::width(&span.text) + 2);

    let mut right = right;
    if LEAD + cost(&left) + cost(&right) + TRAIL > width {
        right = None;
    }
    let left = left.and_then(|mut span| {
        let room = width.checked_sub(LEAD + 2 + TRAIL)?;
        (room >= 4).then(|| {
            span.text = truncate(&span.text, room);
            span
        })
    });

    let mut spans = Vec::new();
    let mut used = 0;
    if let Some(label) = left {
        used += LEAD + text::width(&label.text) + 2;
        spans.extend([rules(LEAD), Span::plain(" "), label, Span::plain(" ")]);
    }
    let tail = right.map(|label| {
        let cells = text::width(&label.text) + 2 + TRAIL;
        (
            cells,
            [Span::plain(" "), label, Span::plain(" "), rules(TRAIL)],
        )
    });
    let fill = width.saturating_sub(used + tail.as_ref().map_or(0, |(cells, _)| *cells));
    spans.push(rules(fill));
    if let Some((_, tail)) = tail {
        spans.extend(tail);
    }
    clip(Row::from_spans(spans), width)
}
