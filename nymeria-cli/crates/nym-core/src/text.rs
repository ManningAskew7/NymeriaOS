//! Display width, grapheme iteration and sanitizing of untrusted text.
//!
//! Every width in the client comes from [`width`]. Two width functions that
//! disagree on emoji or CJK is how a caret ends up one column off, so there
//! is exactly one.

use std::borrow::Cow;

use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

/// Display width of one grapheme cluster, in terminal columns.
#[must_use]
pub fn grapheme_width(grapheme: &str) -> usize {
    UnicodeWidthStr::width(grapheme)
}

/// Display width of a string: the sum of its grapheme widths.
#[must_use]
pub fn width(text: &str) -> usize {
    text.graphemes(true).map(grapheme_width).sum()
}

/// Iterates the grapheme clusters of a string.
pub fn graphemes(text: &str) -> impl DoubleEndedIterator<Item = &str> {
    text.graphemes(true)
}

/// The longest prefix of `text` that fits in `max_width` columns, cut on a
/// grapheme boundary, together with its width.
#[must_use]
pub fn prefix_fitting(text: &str, max_width: usize) -> (&str, usize) {
    let mut used = 0;
    for (offset, grapheme) in text.grapheme_indices(true) {
        let next = used + grapheme_width(grapheme);
        if next > max_width {
            return (&text[..offset], used);
        }
        used = next;
    }
    (text, used)
}

/// True for characters that must never reach the terminal from server or
/// model text: control characters, bidirectional overrides and invisible
/// format characters. Line feed and tab are kept for the renderer to lay out.
#[must_use]
pub fn is_unsafe_char(c: char) -> bool {
    match c {
        '\n' | '\t' => false,
        // Zero width joiner and the emoji variation selector are load-bearing
        // inside emoji sequences.
        '\u{200D}' | '\u{FE0F}' => false,
        // The non-joiner is spelling in Persian and several Indic scripts, and
        // mixed-direction text needs the two direction marks. All three are
        // weak: unlike an override or an isolate they cannot reorder a run.
        '\u{200C}' | '\u{200E}' | '\u{200F}' => false,
        c if c.is_control() => true,
        '\u{00AD}' // soft hyphen
        | '\u{061C}' // Arabic letter mark
        | '\u{200B}' // zero width space
        | '\u{2028}' | '\u{2029}' // line and paragraph separators
        | '\u{202A}'..='\u{202E}' // bidi embeddings and overrides
        | '\u{2060}'..='\u{2064}' // word joiner, invisible operators
        | '\u{2066}'..='\u{2069}' // bidi isolates
        | '\u{FEFF}' // byte order mark
        | '\u{FFF9}'..='\u{FFFB}' // interlinear annotations
        | '\u{E0000}'..='\u{E007F}' => true, // tag characters
        _ => false,
    }
}

/// Removes every character [`is_unsafe_char`] rejects.
///
/// A carriage return followed by a line feed becomes a line feed, because the
/// carriage return is a control character and is dropped.
#[must_use]
pub fn sanitize(text: &str) -> Cow<'_, str> {
    if text.chars().any(is_unsafe_char) {
        Cow::Owned(text.chars().filter(|c| !is_unsafe_char(*c)).collect())
    } else {
        Cow::Borrowed(text)
    }
}

/// True when a hyperlink target may be emitted as a terminal hyperlink.
///
/// Only `http`, `https` and `mailto` are allowed; anything else (including
/// `file`, `javascript` and custom schemes that a terminal may hand to the
/// desktop) is refused.
#[must_use]
pub fn is_safe_link_target(target: &str) -> bool {
    if target.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return false;
    }
    let lower = target.to_ascii_lowercase();
    ["http://", "https://", "mailto:"].iter().any(|scheme| {
        lower
            .strip_prefix(scheme)
            .is_some_and(|rest| !rest.is_empty())
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn width_counts_columns_not_bytes_or_chars() {
        assert_eq!(width("abc"), 3);
        assert_eq!(width("日本"), 4);
        assert_eq!(width("e\u{301}"), 1, "a combining accent adds no column");
        assert_eq!(width("👨‍👩‍👧"), 2, "a joined emoji sequence is one wide cell");
        assert_eq!(width(""), 0);
    }

    #[test]
    fn prefix_fitting_never_splits_a_grapheme_or_a_wide_cell() {
        assert_eq!(prefix_fitting("hello", 3), ("hel", 3));
        assert_eq!(prefix_fitting("hello", 99), ("hello", 5));
        assert_eq!(
            prefix_fitting("日本語", 3),
            ("日", 2),
            "half a wide cell does not fit"
        );
        assert_eq!(prefix_fitting("e\u{301}x", 1), ("e\u{301}", 1));
        assert_eq!(prefix_fitting("abc", 0), ("", 0));
    }

    #[test]
    fn sanitize_strips_escape_sequences_and_bidi_overrides() {
        assert_eq!(sanitize("a\u{1b}[31mb"), "a[31mb");
        assert_eq!(sanitize("x\u{202E}evil\u{202C}y"), "xevily");
        assert_eq!(sanitize("line\r\nnext\tcol"), "line\nnext\tcol");
        assert_eq!(
            sanitize("\u{9b}31m\u{7}\u{0}ok"),
            "31mok",
            "C1 CSI, bell and NUL go"
        );
        assert_eq!(sanitize("tag\u{E0041}s"), "tags");
        // Persian and several Indic scripts spell with the non-joiner, and
        // mixed-direction text needs the two direction marks.
        let orthographic = "\u{645}\u{6CC}\u{200C}\u{62E} a\u{200E}b\u{200F}c";
        assert_eq!(sanitize(orthographic), orthographic);
    }

    #[test]
    fn sanitize_keeps_emoji_sequences_and_borrows_clean_text() {
        let family = "👨‍👩‍👧 ❤️";
        assert_eq!(sanitize(family), family);
        assert!(matches!(sanitize("plain"), Cow::Borrowed(_)));
    }

    #[test]
    fn link_targets_are_limited_to_web_and_mail() {
        assert!(is_safe_link_target("https://example.com/a?b=c"));
        assert!(is_safe_link_target("HTTP://example.com"));
        assert!(is_safe_link_target("mailto:a@example.com"));
        assert!(!is_safe_link_target("file:///etc/passwd"));
        assert!(!is_safe_link_target("javascript:alert(1)"));
        assert!(!is_safe_link_target("https://"));
        assert!(!is_safe_link_target("https://a\u{1b}]8;;evil"));
        assert!(!is_safe_link_target("https://a b"));
    }
}
