//! The composer's text as terminal rows: soft wrapping, the caret's cell,
//! vertical scrolling, the ghost suggestion and secret masking.
//!
//! The rows are content only. The border, the prompt glyph and the
//! continuation indent are the footer's; it passes the width left for text,
//! which is the same on every row because continuation rows are indented by
//! the prompt's width.
//!
//! The last column is kept free for the caret: a caret after the final
//! character of a full row would otherwise sit one column past the edge.
//! Reserving the column (instead of opening an extra row when the caret gets
//! there) keeps the composer's height independent of where the caret is, so
//! moving through the text never makes the footer jump.
//!
//! Up and Down use [`wrap`], [`caret_cell`] and [`pos_at_column`] too, so
//! the rows the caret moves through are the rows on screen.

use std::borrow::Cow;

use unicode_segmentation::UnicodeSegmentation;

use super::buffer;
use crate::row::{Attrs, Row, Span, Style};
use crate::text;

/// Columns between tab stops. A tab is drawn as spaces up to the next stop
/// (clipped at the row's end) and stays a tab in the text that is sent.
const TAB_STOP: usize = 4;
const SPACES: &str = "    ";

/// The narrowest width laid out: room for a two-column character plus the
/// caret's column. Narrower requests are widened to this.
const MIN_WIDTH: usize = 3;

/// Secret masking, as the Python client does it: every grapheme becomes a
/// bullet except the last four of the last line, and a value shorter than
/// nine graphemes is masked completely (four visible of six is no mask).
const MASK: &str = "\u{2022}";
const MASK_TAIL: usize = 4;
const MASK_MIN: usize = 9;

/// Everything [`layout`] needs. [`Self::new`] fills in the defaults:
/// six rows, no scroll, no mask, no ghost, plain text and a dim ghost.
#[derive(Clone, Debug)]
pub struct LayoutRequest<'a> {
    pub text: &'a str,
    /// Byte offset of the caret in `text`, on a grapheme boundary.
    pub caret: usize,
    /// Columns available for text on every row.
    pub width: usize,
    /// The most rows to return. A longer text scrolls.
    pub max_rows: usize,
    /// The first visible row of the previous layout ([`Layout::top`]), so the
    /// view scrolls only as far as the caret needs.
    pub top: usize,
    /// Mask the text for a secret field.
    pub mask: bool,
    /// The history suggestion or a command's usage, drawn after the end of
    /// the text; one the row cannot hold is cut and ends in `...`. Pass it
    /// only when the caret is at the end of the text. Never drawn when
    /// `mask` is set.
    pub ghost: Option<&'a str>,
    pub style: Style,
    pub ghost_style: Style,
}

impl<'a> LayoutRequest<'a> {
    #[must_use]
    pub fn new(text: &'a str, caret: usize, width: usize) -> Self {
        Self {
            text,
            caret,
            width,
            max_rows: 6,
            top: 0,
            mask: false,
            ghost: None,
            style: Style::default(),
            ghost_style: Style::default().attr(Attrs::DIM),
        }
    }
}

/// The composer's visible rows and where the caret goes.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Layout {
    /// At most `max_rows` rows, each at most `width` columns, with
    /// `soft_wrap` set on a row whose line continues on the next row. A
    /// soft row ends one column short of `width` (the caret's column), which
    /// `Row` does not allow for rows committed to scrollback: draw these in
    /// the live region only, never commit them.
    pub rows: Vec<Row>,
    /// The caret as (row within `rows`, column), always inside the rows.
    pub caret: (usize, usize),
    /// The index of the first visible row among all of the text's rows.
    /// Feed it back as [`LayoutRequest::top`] on the next frame.
    pub top: usize,
    /// How many rows the whole text takes, for an "N more" indicator.
    pub total_rows: usize,
}

/// One visual row: a byte range of the text. A soft row continues on the
/// next row; a hard row ends at a line feed or the end of the text.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct Line {
    pub start: usize,
    pub end: usize,
    pub soft: bool,
}

/// The columns available to text at a given width; 0 means unknown, which
/// wraps nothing (rows are then the logical lines).
pub(crate) fn capacity(width: usize) -> usize {
    if width == 0 {
        usize::MAX
    } else {
        width.max(MIN_WIDTH) - 1
    }
}

/// Lays out the text. See [`LayoutRequest`] and [`Layout`].
///
/// Guarantees, for any text the composer holds: the caret is inside the
/// returned rows and left of the right edge; no span contains a line feed
/// or tab; with `mask`, no masked grapheme appears in any row; and every row
/// is at most `width` columns, with one exception. A single grapheme cluster
/// wider than `width - 1` gets a row to itself (apart from zero-width
/// clusters such as a lone accent before it), as in `row::soft_wrap_line`,
/// and may overhang (the terminal engine clips it). Such clusters exist at
/// any width: an unqualified emoji ZWJ sequence such as man, ZWJ, heavy
/// heart is one cluster of three columns, and chains of them grow without
/// bound. The caret after one is clamped to the last column.
#[must_use]
pub fn layout(req: &LayoutRequest<'_>) -> Layout {
    let width = req.width.max(MIN_WIDTH);
    let capacity = width - 1;
    let reveal = req.mask.then(|| reveal_from(req.text));
    let lines = wrap(req.text, capacity, reveal);
    let (caret_row, caret_col) = caret_cell(req.text, &lines, req.caret, capacity, reveal);

    let max_rows = req.max_rows.max(1);
    let total_rows = lines.len();
    let top = if total_rows <= max_rows {
        0
    } else {
        // Scroll only as far as needed to show the caret, and never past
        // the last row (so deleting text pulls the view back down).
        req.top
            .clamp(caret_row.saturating_sub(max_rows - 1), caret_row)
            .min(total_rows - max_rows)
    };
    let last = lines.len() - 1;
    let rows = lines
        .iter()
        .enumerate()
        .skip(top)
        .take(max_rows)
        .map(|(index, line)| {
            let shown: String = cells(req.text, line, capacity, reveal)
                .map(|cell| cell.shown)
                .collect();
            let used = text::width(&shown);
            let mut spans = Vec::new();
            if !shown.is_empty() {
                spans.push(Span::styled(shown, req.style));
            }
            // Never next to a masked value: the ghost is history in clear,
            // and its presence would confirm the hidden prefix.
            if index == last
                && !req.mask
                && let Some(ghost) = req.ghost
            {
                let shown = cut_ghost(ghost, width.saturating_sub(used));
                if !shown.is_empty() {
                    spans.push(Span::styled(shown, req.ghost_style));
                }
            }
            Row {
                spans,
                soft_wrap: line.soft,
            }
        })
        .collect();
    Layout {
        rows,
        caret: (caret_row - top, caret_col.min(width - 1)),
        top,
        total_rows,
    }
}

/// `ghost` in at most `room` columns: whole, or cut with `...`, or nothing
/// when not even the mark fits.
fn cut_ghost(ghost: &str, room: usize) -> Cow<'_, str> {
    const MARK: &str = "...";
    if text::width(ghost) <= room {
        return Cow::Borrowed(ghost);
    }
    match room.checked_sub(MARK.len()) {
        Some(room) => Cow::Owned(format!("{}{MARK}", text::prefix_fitting(ghost, room).0)),
        None => Cow::Borrowed(""),
    }
}

/// The byte offset from which a masked text is shown in the clear.
pub(crate) fn reveal_from(text: &str) -> usize {
    if text::graphemes(text).count() < MASK_MIN {
        return text.len();
    }
    let last_line = buffer::line_start(text, text.len());
    text[last_line..]
        .grapheme_indices(true)
        .rev()
        .take(MASK_TAIL)
        .last()
        .map_or(text.len(), |(i, _)| last_line + i)
}

/// One grapheme as drawn.
struct Cell<'a> {
    byte: usize,
    col: usize,
    shown: &'a str,
    width: usize,
}

/// How one grapheme at byte `byte` is drawn when it starts at column `col`
/// of a row with room for `capacity` columns.
fn draw(
    grapheme: &str,
    byte: usize,
    col: usize,
    capacity: usize,
    reveal: Option<usize>,
) -> (&str, usize) {
    if reveal.is_some_and(|from| byte < from) {
        (MASK, 1)
    } else if grapheme == "\t" {
        // Up to the next stop, clipped at the row's end so a tab never
        // forces an early wrap; at the very end it takes one column, which
        // makes it wrap.
        let cols = (TAB_STOP - col % TAB_STOP)
            .min(capacity.saturating_sub(col))
            .max(1);
        (&SPACES[..cols], cols)
    } else {
        (grapheme, text::grapheme_width(grapheme))
    }
}

/// The graphemes of one row with their columns.
fn cells<'a>(
    text: &'a str,
    line: &Line,
    capacity: usize,
    reveal: Option<usize>,
) -> impl Iterator<Item = Cell<'a>> {
    let start = line.start;
    text[line.start..line.end]
        .grapheme_indices(true)
        .scan(0, move |col, (i, grapheme)| {
            let (shown, width) = draw(grapheme, start + i, *col, capacity, reveal);
            let cell = Cell {
                byte: start + i,
                col: *col,
                shown,
                width,
            };
            *col += width;
            Some(cell)
        })
}

/// Splits the text into visual rows of at most `capacity` columns, breaking
/// only between graphemes. A wide character that does not fit moves to the
/// next row whole, leaving the row a column short.
pub(crate) fn wrap(text: &str, capacity: usize, reveal: Option<usize>) -> Vec<Line> {
    let mut lines = Vec::new();
    let mut line_start = 0;
    for logical in text.split('\n') {
        let mut row_start = line_start;
        let mut col = 0;
        for (i, grapheme) in logical.grapheme_indices(true) {
            let byte = line_start + i;
            let mut width = draw(grapheme, byte, col, capacity, reveal).1;
            if col > 0 && col + width > capacity {
                lines.push(Line {
                    start: row_start,
                    end: byte,
                    soft: true,
                });
                row_start = byte;
                col = 0;
                width = draw(grapheme, byte, 0, capacity, reveal).1;
            }
            col += width;
        }
        let end = line_start + logical.len();
        lines.push(Line {
            start: row_start,
            end,
            soft: false,
        });
        line_start = end + 1;
    }
    lines
}

/// The caret's row and column. A caret at the end of a soft row is drawn at
/// the start of the next row, before the grapheme it precedes.
pub(crate) fn caret_cell(
    text: &str,
    lines: &[Line],
    caret: usize,
    capacity: usize,
    reveal: Option<usize>,
) -> (usize, usize) {
    let row = lines
        .iter()
        .position(|line| {
            caret >= line.start && (caret < line.end || (caret == line.end && !line.soft))
        })
        .unwrap_or(lines.len() - 1);
    let col = cells(text, &lines[row], capacity, reveal)
        .take_while(|cell| cell.byte < caret)
        .map(|cell| cell.width)
        .sum();
    (row, col)
}

/// The caret position on `line` nearest to column `goal` without passing
/// it. On a soft row the end is excluded: it belongs to the next row.
pub(crate) fn pos_at_column(
    text: &str,
    line: &Line,
    goal: usize,
    capacity: usize,
    reveal: Option<usize>,
) -> usize {
    let mut last = line.start;
    for cell in cells(text, line, capacity, reveal) {
        if cell.col + cell.width > goal {
            return cell.byte;
        }
        last = cell.byte;
    }
    if line.soft { last } else { line.end }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn texts(layout: &Layout) -> Vec<String> {
        layout.rows.iter().map(Row::text).collect()
    }

    fn lay(text: &str, caret: usize, width: usize) -> Layout {
        layout(&LayoutRequest::new(text, caret, width))
    }

    #[test]
    fn long_lines_soft_wrap_one_column_short_of_the_width() {
        let l = lay("abcdefgh\nij", 0, 5);
        assert_eq!(texts(&l), ["abcd", "efgh", "ij"]);
        assert_eq!(
            l.rows.iter().map(|r| r.soft_wrap).collect::<Vec<_>>(),
            [true, false, false]
        );
        assert_eq!(l.total_rows, 3);
    }

    #[test]
    fn the_caret_at_the_end_of_a_full_row_stays_on_that_row() {
        let l = lay("abcd", 4, 5);
        assert_eq!(texts(&l), ["abcd"]);
        assert_eq!(l.caret, (0, 4));
    }

    #[test]
    fn a_caret_at_a_wrap_point_is_drawn_on_the_next_row() {
        let l = lay("abcdef", 4, 5);
        assert_eq!(l.caret, (1, 0));
    }

    #[test]
    fn wide_characters_never_straddle_the_edge() {
        let l = lay("a日本語", 7, 5);
        assert_eq!(texts(&l), ["a日", "本語"]);
        assert_eq!(l.rows[0].width(), 3, "a column short rather than split");
        assert_eq!(l.caret, (1, 2), "the caret after 本 is counted in cells");
    }

    #[test]
    fn combining_and_joined_clusters_count_their_display_width() {
        let text = "e\u{301}👨\u{200D}👩\u{200D}👧x";
        let l = lay(text, text.len() - 1, 20);
        assert_eq!(l.caret, (0, 3));
    }

    #[test]
    fn tabs_draw_to_the_next_stop_and_never_reach_a_span() {
        let l = lay("a\tbc\td", 5, 40);
        assert_eq!(texts(&l), ["a   bc  d"]);
        assert_eq!(l.caret, (0, 8), "before the d");
        let l = lay("abcdef\tg", 0, 8);
        assert_eq!(
            texts(&l),
            ["abcdef ", "g"],
            "a tab is clipped at the row's end"
        );
    }

    #[test]
    fn rows_scroll_only_as_far_as_the_caret_needs() {
        let text = "1\n2\n3\n4\n5\n6\n7\n8";
        // The end of line `n`, counted from zero.
        let at = |line: usize| 2 * line + 1;
        let request = |caret, top| LayoutRequest {
            max_rows: 3,
            top,
            ..LayoutRequest::new(text, caret, 10)
        };
        let l = layout(&request(at(7), 0));
        assert_eq!(
            (texts(&l), l.top, l.caret),
            (vec!["6".into(), "7".into(), "8".into()], 5, (2, 1))
        );
        let l = layout(&request(at(6), 5));
        assert_eq!(
            (l.top, l.caret),
            (5, (1, 1)),
            "inside the view nothing moves"
        );
        let l = layout(&request(at(1), 5));
        assert_eq!((l.top, l.caret), (1, (0, 1)));
        assert_eq!(l.total_rows, 8);
    }

    #[test]
    fn a_stale_top_past_the_end_is_pulled_back() {
        let l = layout(&LayoutRequest {
            max_rows: 2,
            top: 9,
            ..LayoutRequest::new("a\nb\nc", 4, 10)
        });
        assert_eq!((l.top, texts(&l)), (1, vec!["b".into(), "c".into()]));
    }

    #[test]
    fn the_ghost_follows_the_text_dimmed_and_cut_with_a_mark_to_the_row() {
        let l = layout(&LayoutRequest {
            ghost: Some(" status --short"),
            ..LayoutRequest::new("git", 3, 10)
        });
        assert_eq!(l.rows[0].spans.len(), 2);
        assert_eq!(l.rows[0].spans[1].text, " sta...");
        assert!(l.rows[0].spans[1].style.attrs.contains(Attrs::DIM));
        assert_eq!(l.rows[0].width(), 10);
        assert_eq!(l.caret, (0, 3), "the caret stays before the ghost");

        let shown = |ghost: &str, width: usize| {
            texts(&layout(&LayoutRequest {
                ghost: Some(ghost),
                ..LayoutRequest::new("git", 3, width)
            }))
            .concat()
        };
        assert_eq!(shown(" status", 10), "git status", "one that fits is whole");
        assert_eq!(shown(" status", 6), "git...", "room for the mark alone");
        assert_eq!(shown(" status", 5), "git", "no room for the mark, no ghost");
    }

    #[test]
    fn the_ghost_goes_on_the_last_row_of_a_wrapped_line() {
        let l = layout(&LayoutRequest {
            ghost: Some("xyz"),
            ..LayoutRequest::new("abcdef", 6, 5)
        });
        assert_eq!(texts(&l), ["abcd", "efxyz"]);
    }

    #[test]
    fn a_masked_layout_never_draws_the_ghost() {
        for text in ["sk", "sk-live-0123456789"] {
            let l = layout(&LayoutRequest {
                mask: true,
                ghost: Some("-live-SECRETTAIL"),
                ..LayoutRequest::new(text, text.len(), 40)
            });
            assert!(!texts(&l).concat().contains("SECRET"), "{text:?}");
            assert_eq!(l.rows[0].spans.len(), 1, "no ghost span at all");
        }
    }

    #[test]
    fn masking_shows_only_the_last_four_graphemes() {
        let secret = "sk-ant-api03-SECRETVALUE-9f3k";
        let l = layout(&LayoutRequest {
            mask: true,
            ..LayoutRequest::new(secret, secret.len(), 12)
        });
        let shown: String = texts(&l).concat();
        assert_eq!(
            shown,
            format!("{}9f3k", "\u{2022}".repeat(secret.len() - 4))
        );
        for fragment in ["sk-", "SECRET", "api03", "VALUE"] {
            assert!(!shown.contains(fragment), "{fragment} leaked");
        }
        assert_eq!(l.caret, (2, 7), "the caret follows the bullets");
    }

    #[test]
    fn a_short_secret_is_masked_completely() {
        let l = layout(&LayoutRequest {
            mask: true,
            ..LayoutRequest::new("hunter22", 8, 20)
        });
        assert_eq!(texts(&l), ["\u{2022}".repeat(8)]);
    }

    #[test]
    fn a_multi_line_secret_reveals_only_the_tail_of_its_last_line() {
        let text = "firstline1234\nab";
        let l = layout(&LayoutRequest {
            mask: true,
            ..LayoutRequest::new(text, text.len(), 30)
        });
        assert_eq!(texts(&l), ["\u{2022}".repeat(13), "ab".into()]);
    }

    #[test]
    fn an_empty_buffer_is_one_blank_row_with_the_caret_home() {
        let l = lay("", 0, 10);
        assert_eq!(l.rows, [Row::blank()]);
        assert_eq!(l.caret, (0, 0));
    }

    #[test]
    fn an_over_wide_cluster_gets_its_own_row_and_the_caret_stays_inside() {
        // One cluster, three columns: the ZWJ joins an emoji to a heart that
        // lacks its emoji presentation selector.
        let wide = "👨\u{200D}❤";
        assert_eq!(text::width(wide), 3);
        let text = format!("a{wide}b");
        let l = lay(&text, 1 + wide.len(), 3);
        assert_eq!(texts(&l), ["a", wide, "b"]);
        assert_eq!(l.caret, (2, 0));
        let l = lay(wide, wide.len(), 3);
        assert_eq!(l.caret, (0, 2), "clamped to the last column");
    }

    #[test]
    fn a_too_narrow_width_is_widened_so_any_cluster_fits() {
        let l = lay("日本", 6, 1);
        assert_eq!(texts(&l), ["日", "本"]);
        assert!(l.rows.iter().all(|r| r.width() <= MIN_WIDTH));
        assert_eq!(l.caret, (1, 2));
    }

    #[test]
    fn vertical_motion_targets_the_column_and_skips_a_soft_rows_end() {
        let text = "abcd日e";
        let lines = wrap(text, 4, None);
        assert_eq!(
            lines,
            [
                Line {
                    start: 0,
                    end: 4,
                    soft: true
                },
                Line {
                    start: 4,
                    end: 8,
                    soft: false
                }
            ]
        );
        assert_eq!(
            pos_at_column(text, &lines[0], 9, 4, None),
            3,
            "not 4: that is row two"
        );
        assert_eq!(
            pos_at_column(text, &lines[1], 9, 4, None),
            8,
            "a hard row's end is fine"
        );
        assert_eq!(
            pos_at_column(text, &lines[1], 1, 4, None),
            4,
            "inside a wide cell: before it"
        );
        assert_eq!(pos_at_column(text, &lines[1], 2, 4, None), 7);
    }
}
