//! The live region (PLAN 4.3, "Screen model"): the transcript's provisional
//! rows, one blank row, the status bar, the composer and the rows under it,
//! fitted to the rows the terminal engine can show.
//!
//! The blank row is always there, as the Python client's `transcript_gap`
//! is whenever its footer shows: the status bar never sits directly on
//! transcript text, committed or not, and a reply opening or settling does
//! not move the bar by a row.
//!
//! When the region does not fit, parts give way in a fixed order (PLAN 4.3):
//! the tail first (its last rows under an "N rows above" row), then the rows
//! under the composer (from the bottom, so a panel there goes before the
//! under bar), then composer text rows down to the one holding the caret. A
//! terminal shorter than the rest then loses the blank row, the bottom rule,
//! the top rule and the status bar, in that order; the caret's row goes
//! last.
//!
//! A panel (the slash panel or a form) is the last part of the rows under
//! the composer. Render it at [`panel_room`] rows, so it gives way by its
//! own order (the selected row survives longest) instead of being cut from
//! the bottom.

use nym_core::row::{Row, Span, Style};
use nym_core::text;

use crate::composer::{ComposerRows, MAX_COMPOSER_ROWS};
use crate::plain::fit_row;
use crate::theme::{RenderCaps, Theme};

/// What the footer's rows render into.
#[derive(Clone, Copy)]
pub struct FooterCtx<'a> {
    pub width: usize,
    pub theme: &'a Theme,
    pub caps: RenderCaps,
}

/// The parts of the live region, each already rendered at the width.
#[derive(Clone, Debug)]
pub struct FooterParts {
    /// The transcript's provisional rows (`Frame::live`).
    pub tail: Vec<Row>,
    /// The bar above the composer.
    pub status: Row,
    pub composer: ComposerRows,
    /// Rows under the composer, top to bottom: the under bar, a hint, the
    /// queued panel (`queued_panel_rows`), then a slash or form panel
    /// rendered at [`panel_room`] rows. They give way from the bottom.
    pub below: Vec<Row>,
}

/// The rows to paint and where the caret goes.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct LiveRegion {
    pub rows: Vec<Row>,
    /// (row in `rows`, column); `None` only when there are no rows.
    pub caret: Option<(usize, usize)>,
}

/// The blank row, the status bar and the composer's two rules.
const FIXED_ROWS: usize = 4;

/// Rows the footer takes besides the tail, for a composer showing
/// `composer_rows` text rows ([`ComposerRows::text_rows`]) and `below_rows`
/// rows under it. `capacity` minus this is the tail's budget for
/// `TranscriptView::frame_within`.
#[must_use]
pub const fn footer_rows(composer_rows: usize, below_rows: usize) -> usize {
    FIXED_ROWS + composer_rows + below_rows
}

/// The rows a panel under the composer may take in a live region of
/// `capacity` rows: what is left after the blank row, the status bar, the
/// composer (`composer_rows` text rows, [`ComposerRows::text_rows`]) and the
/// `under_rows` rows above the panel. The tail gets none of it back: a panel
/// shows before any provisional transcript row does.
///
/// ```ignore
/// let room = panel_room(capacity, composer.text_rows(), below.len());
/// below.extend(slash_panel_rows(&view, room, &ctx));
/// ```
#[must_use]
pub const fn panel_room(capacity: usize, composer_rows: usize, under_rows: usize) -> usize {
    capacity.saturating_sub(footer_rows(composer_rows, under_rows))
}

/// The most text rows the composer can show in a live region of `capacity`
/// rows (`Engine::live_capacity`), for `LayoutRequest::max_rows`: laid out
/// at this height, the composer scrolls its own text and, from five rows of
/// capacity up, [`live_region`] never has to cut it.
#[must_use]
pub const fn composer_max_rows(capacity: usize) -> usize {
    let room = capacity.saturating_sub(FIXED_ROWS);
    if room == 0 {
        1
    } else if room > MAX_COMPOSER_ROWS {
        MAX_COMPOSER_ROWS
    } else {
        room
    }
}

/// Assembles the live region: tail, blank row, status bar, composer, rows
/// below, top to bottom. `capacity` is `Engine::live_capacity()`. Never more
/// than `capacity` rows, none wider than `ctx.width`; the caret is always on
/// the composer's caret row, which is the last row to give way.
#[must_use]
pub fn live_region(parts: FooterParts, capacity: usize, ctx: &FooterCtx<'_>) -> LiveRegion {
    let FooterParts {
        tail,
        status,
        composer,
        below,
    } = parts;
    let width = ctx.width.max(1);
    let mut room = capacity;
    // Claimed from what survives longest to what gives way first.
    let mut claim = |wanted: usize| {
        let got = wanted.min(room);
        room -= got;
        got
    };
    if claim(1) == 0 {
        return LiveRegion::default();
    }
    let has_status = claim(1) == 1;
    let has_top = claim(1) == 1;
    let has_bottom = claim(1) == 1;
    let has_gap = claim(1) == 1;
    let more_text = claim(composer.text.len() - 1);
    let below_shown = claim(below.len());
    let tail_room = room;

    let mut rows = if tail.len() <= tail_room {
        tail
    } else if tail_room == 0 {
        Vec::new()
    } else {
        let hidden = tail.len() - (tail_room - 1);
        let mut rows = vec![rows_above(hidden, ctx)];
        rows.extend(tail.into_iter().skip(hidden));
        rows
    };
    if has_gap {
        rows.push(Row::blank());
    }
    if has_status {
        rows.push(status);
    }
    if has_top {
        rows.push(composer.top);
    }
    let (caret_row, caret_column) = composer.caret;
    // The caret's row and the rows just above it, the text it follows.
    let first = caret_row.saturating_sub(more_text);
    let caret = (rows.len() + caret_row - first, caret_column.min(width - 1));
    rows.extend(composer.text.into_iter().skip(first).take(more_text + 1));
    if has_bottom {
        rows.push(composer.bottom);
    }
    rows.extend(below.into_iter().take(below_shown));
    LiveRegion {
        rows: rows.into_iter().map(|row| clip(row, width)).collect(),
        caret: Some(caret),
    }
}

/// The row over a tail cut to its last rows. It takes the place of one of
/// them, so `hidden` is never below 2.
fn rows_above(hidden: usize, ctx: &FooterCtx<'_>) -> Row {
    fit_row(
        [
            Span::plain("  "),
            Span::styled(
                format!("... {hidden} rows above"),
                Style::fg(ctx.theme.separator),
            ),
        ],
        ctx.width.max(1),
    )
}

/// `row` cut to `width` columns. Unlike `plain::fit_row` it keeps trailing
/// spaces, which a styled background may need.
pub(crate) fn clip(row: Row, width: usize) -> Row {
    if row.width() <= width {
        return row;
    }
    let mut room = width;
    let mut spans = Vec::new();
    for span in row.spans {
        let (fits, used) = text::prefix_fitting(&span.text, room);
        let cut = fits.len() < span.text.len();
        if !fits.is_empty() {
            let fits = fits.to_owned();
            spans.push(Span { text: fits, ..span });
        }
        room -= used;
        if cut {
            break;
        }
    }
    Row {
        spans,
        soft_wrap: row.soft_wrap,
    }
}
