//! Plain text fitted to rows: whitespace folding, cutting with an ellipsis,
//! word wrapping and row clipping. Shared by the transcript entries, the
//! status bars and the welcome panel; every width comes from
//! `nym_core::text`.
//!
//! These are the Python client's helpers (`rendering/markdown.py`:
//! `collapse_inline`, `truncate_cell_width`, `wrap_plain_text`) measured in
//! terminal columns instead of characters.

use std::borrow::Cow;

use nym_core::row::{Row, Span, Style};
use nym_core::text;

pub(crate) const ELLIPSIS: &str = "...";

/// One-row text: unsafe characters removed and every whitespace run (line
/// breaks and tabs included) folded to one space, ends trimmed. Python's
/// `" ".join(text.split())`.
pub(crate) fn collapse(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for word in text::sanitize(raw).split_whitespace() {
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(word);
    }
    out
}

/// The longest prefix of `s` that fits in `width` columns.
pub(crate) fn crop(s: &str, width: usize) -> &str {
    text::prefix_fitting(s, width).0
}

/// `s` when it fits in `width` columns, else cut to `width` ending in
/// `...` (cut bare at three columns or fewer). A width of 0 counts as 1.
pub(crate) fn truncate(s: &str, width: usize) -> String {
    let width = width.max(1);
    if text::width(s) <= width {
        return s.to_owned();
    }
    if width <= ELLIPSIS.len() {
        return crop(s, width).to_owned();
    }
    format!("{}{ELLIPSIS}", crop(s, width - ELLIPSIS.len()).trim_end())
}

/// Greedy word wrap of one line into rows of at most `width` columns, as
/// Python's `textwrap.wrap` (`break_long_words=True`,
/// `drop_whitespace=True`) counting columns: whitespace inside a row is
/// kept as written, whitespace at a break is dropped, the first row keeps
/// its leading whitespace, and a word wider than a row fills what is left
/// of the current row and continues on the next. Whitespace alone wraps to
/// no rows.
pub(crate) fn wrap(line: &str, width: usize) -> Vec<String> {
    let width = width.max(1);
    let mut chunks: Vec<Cow<'_, str>> = Vec::new();
    let mut start = 0;
    let mut previous: Option<bool> = None;
    for (at, c) in line.char_indices() {
        let space = c.is_whitespace();
        if previous.is_some_and(|was| was != space) {
            chunks.push(Cow::Borrowed(&line[start..at]));
            start = at;
        }
        previous = Some(space);
    }
    if start < line.len() {
        chunks.push(Cow::Borrowed(&line[start..]));
    }
    let blank = |chunk: &str| chunk.chars().all(char::is_whitespace);

    let mut rows: Vec<String> = Vec::new();
    let mut next = 0;
    while next < chunks.len() {
        if !rows.is_empty() && blank(&chunks[next]) {
            next += 1;
            continue;
        }
        let mut row = String::new();
        let mut used = 0;
        let mut ends_blank = false;
        while next < chunks.len() {
            let cells = text::width(&chunks[next]);
            if used + cells > width {
                break;
            }
            row.push_str(&chunks[next]);
            used += cells;
            ends_blank = blank(&chunks[next]);
            next += 1;
        }
        if next < chunks.len() && text::width(&chunks[next]) > width {
            let chunk = std::mem::take(&mut chunks[next]);
            let (mut head, _) = text::prefix_fitting(&chunk, width - used);
            if head.is_empty() && row.is_empty() {
                // A wide character in a one-column row: it goes alone (the
                // row is clipped later) rather than looping forever.
                head = text::graphemes(&chunk).next().unwrap_or("");
            }
            if !head.is_empty() {
                ends_blank = blank(head);
            }
            row.push_str(head);
            let rest = &chunk[head.len()..];
            if rest.is_empty() {
                next += 1;
            } else {
                chunks[next] = Cow::Owned(rest.to_owned());
            }
        }
        if ends_blank {
            let kept = row.trim_end().len();
            row.truncate(kept);
        }
        if !row.is_empty() {
            rows.push(row);
        }
    }
    rows
}

/// Tabs replaced by spaces up to the next stop of 8 columns, counted from
/// the start of `line`.
pub(crate) fn expand_tabs(line: &str) -> Cow<'_, str> {
    if !line.contains('\t') {
        return Cow::Borrowed(line);
    }
    let mut out = String::with_capacity(line.len() + 8);
    let mut column = 0;
    for grapheme in text::graphemes(line) {
        if grapheme == "\t" {
            let pad = 8 - column % 8;
            out.extend(std::iter::repeat_n(' ', pad));
            column += pad;
        } else {
            out.push_str(grapheme);
            column += text::width(grapheme);
        }
    }
    Cow::Owned(out)
}

/// A hard row from `spans`, clipped to `width` columns, with trailing
/// whitespace and empty spans removed: the last step of every row this
/// crate builds by hand.
pub(crate) fn fit_row(spans: impl IntoIterator<Item = Span>, width: usize) -> Row {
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
    while let Some(last) = out.last_mut() {
        let kept = last.text.trim_end().len();
        if kept > 0 {
            last.text.truncate(kept);
            break;
        }
        out.pop();
    }
    Row::from_spans(out)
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
        let folded = collapse(line);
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
    fn truncate_ends_in_an_ellipsis_and_counts_columns() {
        assert_eq!(truncate("hello", 5), "hello");
        assert_eq!(truncate("hello world", 8), "hello...");
        assert_eq!(
            truncate("hello world", 9),
            "hello...",
            "the space is trimmed"
        );
        assert_eq!(truncate("hello", 3), "hel", "no room for an ellipsis");
        assert_eq!(truncate("日本語です", 7), "日本...");
        assert_eq!(truncate("abc", 0), "a", "a width of 0 counts as 1");
    }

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

    #[test]
    fn collapse_folds_whitespace_and_drops_controls() {
        assert_eq!(
            collapse("  a\n\tb  \u{1b}[31mc "),
            "a b c",
            "a whole escape sequence goes"
        );
        assert_eq!(
            collapse("a\rb\u{2028}c"),
            "a b c",
            "CR and U+2028 break like a line feed"
        );
        assert_eq!(collapse(" \n "), "");
    }
}
