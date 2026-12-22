//! Plain text fitted to rows: word wrapping, tabs and row clipping. Shared
//! by everything drawn here that is not markdown: the transcript entries,
//! the status bars, the panels, the footer and the welcome. Every width, and
//! what folds text onto one line or cuts it, comes from `nym_core::text`.
//!
//! Wrapping is the Python client's (`rendering/markdown.py`,
//! `wrap_plain_text`) measured in terminal columns instead of characters.

use std::borrow::Cow;
use std::ops::Range;

use nym_core::row::{Attrs, Color, Row, Span, Style};
use nym_core::text;

/// One-row text that keeps its spacing: unsafe characters removed and each
/// line break or tab turned into one space, nothing trimmed. For text whose
/// leading space is part of the look, as an argument hint drawn right after
/// the command (` <model-id>`).
pub(crate) fn keep_spacing(raw: &str) -> String {
    text::sanitize(raw)
        .chars()
        .map(|c| if c.is_whitespace() { ' ' } else { c })
        .collect()
}

/// Greedy word wrap of one line into rows of at most `width` columns, as
/// Python's `textwrap.wrap` (`break_long_words=True`,
/// `drop_whitespace=True`) counting columns: whitespace inside a row is
/// kept as written, whitespace at a break is dropped, the first row keeps
/// its leading whitespace, and a word wider than a row fills what is left
/// of the current row and continues on the next. Whitespace alone wraps to
/// no rows.
pub(crate) fn wrap(line: &str, width: usize) -> Vec<String> {
    wrap_ranges(line, width)
        .into_iter()
        .map(|range| line[range].to_owned())
        .collect()
}

/// [`wrap`] as byte ranges of `line`: every row is a slice of it, so text
/// laid out in styled spans can be cut along the same rows.
pub(crate) fn wrap_ranges(line: &str, width: usize) -> Vec<Range<usize>> {
    let width = width.max(1);
    let mut chunks: Vec<Range<usize>> = Vec::new();
    let mut start = 0;
    let mut previous: Option<bool> = None;
    for (at, c) in line.char_indices() {
        let space = c.is_whitespace();
        if previous.is_some_and(|was| was != space) {
            chunks.push(start..at);
            start = at;
        }
        previous = Some(space);
    }
    if start < line.len() {
        chunks.push(start..line.len());
    }
    let blank = |range: &Range<usize>| line[range.clone()].chars().all(char::is_whitespace);

    let mut rows = Vec::new();
    let mut next = 0;
    while next < chunks.len() {
        if !rows.is_empty() && blank(&chunks[next]) {
            next += 1;
            continue;
        }
        let row_start = chunks[next].start;
        let mut end = row_start;
        let mut used = 0;
        let mut ends_blank = false;
        while next < chunks.len() {
            let cells = text::width(&line[chunks[next].clone()]);
            if used + cells > width {
                break;
            }
            end = chunks[next].end;
            used += cells;
            ends_blank = blank(&chunks[next]);
            next += 1;
        }
        if next < chunks.len() && text::width(&line[chunks[next].clone()]) > width {
            let chunk = chunks[next].clone();
            let (mut head, _) = text::prefix_fitting(&line[chunk.clone()], width - used);
            if head.is_empty() && end == row_start {
                // A wide character in a one-column row: it goes alone (the
                // row is clipped later) rather than looping forever.
                head = text::graphemes(&line[chunk.clone()]).next().unwrap_or("");
            }
            if !head.is_empty() {
                ends_blank = head.chars().all(char::is_whitespace);
            }
            end = chunk.start + head.len();
            if end == chunk.end {
                next += 1;
            } else {
                chunks[next] = end..chunk.end;
            }
        }
        if ends_blank {
            end = row_start + line[row_start..end].trim_end().len();
        }
        if end > row_start {
            rows.push(row_start..end);
        }
    }
    rows
}

/// A terminal's tab stops, in columns.
pub(crate) const TAB_STOP: usize = 8;

/// Tabs replaced by spaces up to the next stop of [`TAB_STOP`] columns,
/// counted from the start of `line`.
pub(crate) fn expand_tabs(line: &str) -> Cow<'_, str> {
    if line.contains('\t') {
        Cow::Owned(expanded(line, &mut 0, TAB_STOP))
    } else {
        Cow::Borrowed(line)
    }
}

/// Tabs in `spans` replaced by spaces up to the next multiple of `stop`
/// columns, counted across the spans from the start of the line.
pub(crate) fn expand_span_tabs(spans: Vec<Span>, stop: usize) -> Vec<Span> {
    if !spans.iter().any(|span| span.text.contains('\t')) {
        return spans;
    }
    let mut column = 0;
    spans
        .into_iter()
        .map(|span| Span {
            text: expanded(&span.text, &mut column, stop),
            ..span
        })
        .collect()
}

/// `text`, which starts at `column`, with its tabs expanded; `column` moves
/// to its end.
fn expanded(text: &str, column: &mut usize, stop: usize) -> String {
    let mut out = String::with_capacity(text.len() + stop);
    for grapheme in text::graphemes(text) {
        if grapheme == "\t" {
            let pad = stop - *column % stop;
            out.extend(std::iter::repeat_n(' ', pad));
            *column += pad;
        } else {
            out.push_str(grapheme);
            *column += text::grapheme_width(grapheme);
        }
    }
    out
}

/// A hard row from `spans`, clipped to `width` columns, with trailing
/// whitespace and empty spans removed: the last step of every row this
/// crate builds by hand.
pub(crate) fn fit_row(spans: impl IntoIterator<Item = Span>, width: usize) -> Row {
    let mut out = fit_spans(spans, width);
    trim_end(&mut out, |_| false);
    Row::from_spans(out)
}

/// Removes the white space `spans` end in, and the spans left empty, up to
/// one whose style `shows` it.
pub(crate) fn trim_end(spans: &mut Vec<Span>, shows: impl Fn(Style) -> bool) {
    while let Some(last) = spans.last_mut() {
        if shows(last.style) {
            break;
        }
        let kept = last.text.trim_end().len();
        if kept > 0 {
            last.text.truncate(kept);
            break;
        }
        spans.pop();
    }
}

/// `spans` clipped to `width` columns, empty spans removed.
pub(crate) fn fit_spans(spans: impl IntoIterator<Item = Span>, width: usize) -> Vec<Span> {
    let mut out: Vec<Span> = Vec::new();
    let mut room = width;
    for span in spans {
        let (fits, used) = text::prefix_fitting(&span.text, room);
        let cut = fits.len() < span.text.len();
        if !fits.is_empty() {
            out.push(Span {
                text: fits.to_owned(),
                ..span
            });
        }
        room -= used;
        if cut {
            break;
        }
    }
    out
}

/// A row of the live region from `spans`: clipped to `width` columns, with
/// trailing whitespace removed unless it shows (a background, reverse
/// video or a line under or through it). A panel's selected row keeps its
/// highlight to its last character and no further: no row is padded out
/// to the width (D07).
pub(crate) fn live_row(spans: impl IntoIterator<Item = Span>, width: usize) -> Row {
    let mut out = fit_spans(spans, width);
    trim_end(&mut out, shows_blank);
    Row::from_spans(out)
}

fn shows_blank(style: Style) -> bool {
    style.bg != Color::Default
        || style.attrs.contains(Attrs::REVERSE)
        || style.attrs.contains(Attrs::UNDERLINE)
        || style.attrs.contains(Attrs::STRIKE)
}

/// `text` as indented rows in `style`: each source line folded and wrapped
/// to the width less a two-column indent, a blank source line kept as a
/// blank row (Python's `_indented_plain_block`).
pub(crate) fn indented_block(text: &str, style: Style, width: usize) -> Vec<Row> {
    let body = width.saturating_sub(2).max(1);
    let mut rows = Vec::new();
    let source = text::sanitize(text);
    let lines: Vec<&str> = source.lines().collect();
    for line in if lines.is_empty() { vec![""] } else { lines } {
        let folded = text::one_line(line);
        if folded.is_empty() {
            rows.push(Row::blank());
            continue;
        }
        for wrapped in wrap(&folded, body) {
            rows.push(fit_row(
                [Span::plain("  "), Span::styled(wrapped, style)],
                width,
            ));
        }
    }
    rows
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wrap_follows_textwrap_in_columns() {
        // Reference values from CPython's textwrap with the same options.
        assert_eq!(wrap("aa bb cc", 5), ["aa bb", "cc"]);
        assert_eq!(wrap("  indented line", 9), ["indented", "line"]);
        assert_eq!(wrap("  x yy", 4), ["  x", "yy"]);
        assert_eq!(
            wrap("  ab  cd", 8),
            ["  ab  cd"],
            "inner and leading runs kept"
        );
        assert_eq!(wrap("ab verylongword", 10), ["ab verylon", "gword"]);
        assert_eq!(wrap("日本語日本語", 4), ["日本", "語日", "本語"]);
        assert_eq!(wrap("   ", 4), Vec::<String>::new());
        assert_eq!(
            wrap("a    b", 2),
            ["a", "b"],
            "whitespace at a break is dropped"
        );
        assert_eq!(wrap("日", 1), ["日"], "a wide cell in a one-column row");
    }

    #[test]
    fn fit_row_clips_and_trims() {
        let row = fit_row([Span::plain("ab "), Span::plain("  ")], 10);
        assert_eq!(row.text(), "ab");
        assert_eq!(row.spans.len(), 1);
        let row = fit_row([Span::plain("abc"), Span::plain("def")], 4);
        assert_eq!(row.text(), "abcd");
        let row = fit_row([Span::plain("a"), Span::plain("日x")], 2);
        assert_eq!(
            row.text(),
            "a",
            "a wide cell that does not fit ends the row"
        );
    }

    #[test]
    fn tabs_expand_to_stops_of_eight() {
        assert_eq!(expand_tabs("a\tb"), "a       b");
        assert_eq!(expand_tabs("\t"), "        ");
        assert_eq!(expand_tabs("abcdefgh\tx"), "abcdefgh        x");
    }
}
