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

/// What marks a cut.
pub const ELLIPSIS: &str = "...";

/// `text` when it fits in `max_width` columns, else cut to them ending in
/// `...` (cut bare at three columns or fewer). A width of 0 counts as 1.
#[must_use]
pub fn truncate(text: &str, max_width: usize) -> String {
    let max_width = max_width.max(1);
    if width(text) <= max_width {
        return text.to_owned();
    }
    if max_width <= ELLIPSIS.len() {
        return prefix_fitting(text, max_width).0.to_owned();
    }
    let (kept, _) = prefix_fitting(text, max_width - ELLIPSIS.len());
    format!("{}{ELLIPSIS}", kept.trim_end())
}

/// `1234567` as `1,234,567`.
#[must_use]
pub fn grouped(value: i64) -> String {
    let digits = value.unsigned_abs().to_string();
    let mut out = String::new();
    for (index, digit) in digits.chars().enumerate() {
        if index > 0 && (digits.len() - index).is_multiple_of(3) {
            out.push(',');
        }
        out.push(digit);
    }
    if value < 0 { format!("-{out}") } else { out }
}

/// A count and its noun: `1 message`, `1,200 messages`.
#[must_use]
pub fn counted(count: impl TryInto<i64>, one: &str, many: &str) -> String {
    let count = count.try_into().unwrap_or(i64::MAX);
    format!("{} {}", grouped(count), if count == 1 { one } else { many })
}

/// A size as a person reads it: `512 bytes`, `118 KB`, `10 MB`, `1.5 MB`
/// (units of 1,024, as the attachment limits are said).
#[must_use]
pub fn size(bytes: u64) -> String {
    const KB: u64 = 1024;
    const MB: u64 = KB * KB;
    if bytes < KB {
        return counted(bytes, "byte", "bytes");
    }
    if bytes < MB - KB / 2 {
        return format!("{} KB", (bytes + KB / 2) / KB);
    }
    // One that would round to `1024 MB` is said in the next unit.
    let (unit, name) = if bytes < KB * MB - MB / 20 {
        (MB, "MB")
    } else {
        (KB * MB, "GB")
    };
    let tenths = (bytes.saturating_mul(10).saturating_add(unit / 2)) / unit;
    match tenths % 10 {
        0 => format!("{} {name}", tenths / 10),
        tenth => format!("{}.{tenth} {name}", tenths / 10),
    }
}

/// `text` with a full stop, unless it ends as a sentence does. For words
/// that come from the backend or the system, before a sentence that follows.
#[must_use]
pub fn sentence(text: &str) -> String {
    let text = text.trim_end();
    if text.is_empty() || text.ends_with(['.', '!', '?', '\u{2026}']) {
        text.to_owned()
    } else {
        format!("{text}.")
    }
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

/// Server or model text made safe to show:
/// - terminal control sequences are removed whole, the way a terminal would
///   consume them: CSI (`ESC [`, parameters, intermediates, final byte), OSC
///   (`ESC ]` to BEL or ST), DCS, SOS, PM and APC strings (to ST),
///   two-byte escapes (`ESC 7`, `ESC ( B`), and the C1 spellings of each;
/// - a character that cannot belong to a sequence ends it and is read as
///   text, so a broken sequence never eats what follows it; a sequence the
///   text ends inside is removed to the end;
/// - CRLF, a lone CR, and the line and paragraph separators become a line
///   feed (a CR and a LF with only removed characters between them make one);
/// - every remaining character [`is_unsafe_char`] rejects is dropped. Line
///   feed and tab stay.
///
/// Text that needs none of this (no character [`is_unsafe_char`] rejects:
/// ESC, CR, the C1 range and the separators all are) is returned as it is.
#[must_use]
pub fn sanitize(text: &str) -> Cow<'_, str> {
    if text.chars().any(is_unsafe_char) {
        Cow::Owned(Sanitizer::default().push(text))
    } else {
        Cow::Borrowed(text)
    }
}

/// A thread's id as it is shown: its first 8 characters.
#[must_use]
pub fn short_id(thread_id: &str) -> String {
    thread_id.chars().take(8).collect()
}

/// Server text as one clean line: [`sanitize`]d, every run of white space
/// (line breaks and tabs included) one space, none at the ends (Python's
/// `" ".join(text.split())`).
#[must_use]
pub fn one_line(text: &str) -> String {
    sanitize(text)
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

/// [`sanitize`] for text that arrives in pieces: the pieces pushed one by one
/// give exactly what sanitizing their concatenation gives, wherever the cuts
/// fall. A sequence cut by a piece boundary is carried as parser state, never
/// as held-back text, so nothing waits to be shown.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Sanitizer {
    state: Scan,
    /// The last line break written was a CR: a LF before any other text
    /// belongs to it.
    after_cr: bool,
}

/// Where the parser stands: in text, or inside a sequence being removed.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum Scan {
    #[default]
    Text,
    /// After ESC.
    Escape,
    /// After ESC and intermediate bytes.
    EscapeIntermediate,
    /// Inside CSI parameters and intermediates.
    Csi,
    /// Inside a control string; `bel_ends` for an OSC.
    String { bel_ends: bool },
}

const ESC: char = '\u{1b}';

impl Sanitizer {
    /// Sanitizes the next piece.
    pub fn push(&mut self, piece: &str) -> String {
        let mut out = String::with_capacity(piece.len());
        for c in piece.chars() {
            self.feed(c, &mut out);
        }
        out
    }

    fn feed(&mut self, c: char, out: &mut String) {
        let in_range =
            |low: u8, high: u8| (u32::from(low)..=u32::from(high)).contains(&u32::from(c));
        self.state = match self.state {
            Scan::Text => return self.text(c, out),
            Scan::Escape => match c {
                '[' => Scan::Csi,
                ']' => Scan::String { bel_ends: true },
                'P' | 'X' | '^' | '_' => Scan::String { bel_ends: false },
                _ if in_range(0x20, 0x2F) => Scan::EscapeIntermediate,
                _ if in_range(0x30, 0x7E) => Scan::Text,
                _ => return self.cut(c, out),
            },
            Scan::EscapeIntermediate => match c {
                _ if in_range(0x20, 0x2F) => Scan::EscapeIntermediate,
                _ if in_range(0x30, 0x7E) => Scan::Text,
                _ => return self.cut(c, out),
            },
            Scan::Csi => match c {
                _ if in_range(0x20, 0x3F) => Scan::Csi,
                _ if in_range(0x40, 0x7E) => Scan::Text,
                _ => return self.cut(c, out),
            },
            Scan::String { bel_ends } => match c {
                '\u{7}' if bel_ends => Scan::Text,
                // ESC ends the string and opens a sequence, so ST (`ESC \`)
                // is removed whole as a two-byte escape.
                ESC => Scan::Escape,
                // ST (U+009C), CAN, SUB and every other C1 control end the
                // string too, and are read afresh: a C1 control may open a
                // sequence of its own.
                '\u{18}' | '\u{1a}' | '\u{80}'..='\u{9f}' => return self.cut(c, out),
                _ => Scan::String { bel_ends },
            },
        };
    }

    /// The sequence being removed ends before `c`, which is read afresh.
    fn cut(&mut self, c: char, out: &mut String) {
        self.state = Scan::Text;
        self.text(c, out);
    }

    fn text(&mut self, c: char, out: &mut String) {
        match c {
            ESC => self.state = Scan::Escape,
            '\u{9b}' => self.state = Scan::Csi,
            '\u{9d}' => self.state = Scan::String { bel_ends: true },
            '\u{90}' | '\u{98}' | '\u{9e}' | '\u{9f}' => {
                self.state = Scan::String { bel_ends: false };
            }
            '\n' if self.after_cr => self.after_cr = false,
            '\r' => {
                out.push('\n');
                self.after_cr = true;
            }
            '\u{2028}' | '\u{2029}' => {
                out.push('\n');
                self.after_cr = false;
            }
            c if is_unsafe_char(c) => {}
            c => {
                out.push(c);
                self.after_cr = false;
            }
        }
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
    fn counts_group_by_thousands() {
        assert_eq!(grouped(0), "0");
        assert_eq!(grouped(999), "999");
        assert_eq!(grouped(1_000), "1,000");
        assert_eq!(grouped(181_234_567), "181,234,567");
        assert_eq!(grouped(-12_345), "-12,345");
    }

    #[test]
    fn a_count_agrees_with_its_noun() {
        assert_eq!(counted(0, "skill", "skills"), "0 skills");
        assert_eq!(counted(1, "skill", "skills"), "1 skill");
        assert_eq!(counted(1_200, "reply", "replies"), "1,200 replies");
    }

    #[test]
    fn a_size_is_in_the_unit_a_person_reads() {
        for (bytes, shown) in [
            (0, "0 bytes"),
            (1, "1 byte"),
            (1_000, "1,000 bytes"),
            (1_024, "1 KB"),
            (120_711, "118 KB"),
            (512 * 1_024, "512 KB"),
            (10 * 1_024 * 1_024, "10 MB"),
            (1_572_864, "1.5 MB"),
            // Next to a unit's edge, rounding gives the next unit.
            (1_024 * 1_024 - 513, "1023 KB"),
            (1_024 * 1_024 - 512, "1 MB"),
            (1_024 * 1_024 * 1_024 - 52_429, "1023.9 MB"),
            (1_024 * 1_024 * 1_024 - 52_428, "1 GB"),
            (1_024 * 1_024 * 1_024 - 1, "1 GB"),
            (3 * 1_024 * 1_024 * 1_024, "3 GB"),
        ] {
            assert_eq!(size(bytes), shown);
        }
    }

    #[test]
    fn a_sentence_gets_one_full_stop() {
        assert_eq!(sentence("connection refused"), "connection refused.");
        assert_eq!(sentence("Not found. "), "Not found.");
        assert_eq!(sentence("(HTTP 500)"), "(HTTP 500).");
        assert_eq!(sentence(""), "");
    }

    #[test]
    fn sanitize_strips_bidi_overrides_and_controls() {
        assert_eq!(sanitize("x\u{202E}evil\u{202C}y"), "xevily");
        assert_eq!(sanitize("line\r\nnext\tcol"), "line\nnext\tcol");
        assert_eq!(sanitize("\u{7}\u{0}o\u{7f}k"), "ok", "bell, NUL and DEL go");
        assert_eq!(sanitize("tag\u{E0041}s"), "tags");
        // Persian and several Indic scripts spell with the non-joiner, and
        // mixed-direction text needs the two direction marks.
        let orthographic = "\u{645}\u{6CC}\u{200C}\u{62E} a\u{200E}b\u{200F}c";
        assert_eq!(sanitize(orthographic), orthographic);
    }

    #[test]
    fn sanitize_removes_whole_control_sequences() {
        assert_eq!(sanitize("\u{1b}[34mdir\u{1b}[0m\r\nfile"), "dir\nfile");
        assert_eq!(sanitize("a\u{1b}[1;38;2;255;0;0mb"), "ab", "a long SGR");
        assert_eq!(
            sanitize("a\u{1b}[?25lb\u{1b}[2 qc"),
            "abc",
            "private and intermediate"
        );
        assert_eq!(sanitize("x\u{1b}]0;title\u{7}y"), "xy", "OSC ended by BEL");
        assert_eq!(
            sanitize("x\u{1b}]8;;https://a\u{1b}\\link\u{1b}]8;;\u{1b}\\y"),
            "xlinky",
            "an OSC 8 hyperlink keeps its text"
        );
        assert_eq!(sanitize("x\u{1b}Pq#0;2;0\u{1b}\\y"), "xy", "DCS (sixel)");
        assert_eq!(
            sanitize("x\u{1b}_Gf=100;AAAA\u{1b}\\y"),
            "xy",
            "APC (kitty)"
        );
        assert_eq!(
            sanitize("x\u{1b}Xsos\u{1b}\\y\u{1b}^pm\u{1b}\\z"),
            "xyz",
            "SOS, PM"
        );
        assert_eq!(
            sanitize("x\u{1b}Pa\u{7}b\u{1b}\\y"),
            "xy",
            "BEL ends an OSC only"
        );
        assert_eq!(
            sanitize("a\u{1b}7b\u{1b}(Bc\u{1b}#8d\u{1b}=e"),
            "abcde",
            "two-byte escapes, with intermediates"
        );
        assert_eq!(
            sanitize("a\u{1b}OAb"),
            "aAb",
            "a single shift is complete: what follows is text"
        );
        assert_eq!(sanitize("a\u{9b}31mb"), "ab", "C1 CSI");
        assert_eq!(sanitize("a\u{9d}0;t\u{9c}b"), "ab", "C1 OSC and ST");
        assert_eq!(
            sanitize("a\u{90}d\u{9c}b\u{98}s\u{9c}c\u{9e}p\u{9c}d\u{9f}a\u{9c}e"),
            "abcde"
        );
        assert_eq!(sanitize("a\u{85}b"), "ab", "other C1 controls go");
    }

    #[test]
    fn sanitize_cuts_a_broken_sequence_without_eating_text() {
        // A character outside the grammar ends the sequence and is read as
        // text (or dropped, if it is a control itself).
        assert_eq!(sanitize("a\u{1b}[31\nnext"), "a\nnext");
        assert_eq!(sanitize("a\u{1b}\u{1b}[0mb"), "ab");
        assert_eq!(sanitize("a\u{1b}日b"), "a日b");
        assert_eq!(sanitize("a\u{1b}(\u{1}b"), "ab");
        // ESC inside a string ends it and starts a sequence of its own; CAN,
        // SUB and other C1 controls abort it.
        assert_eq!(sanitize("\u{1b}]0;t\u{1b}[1mX"), "X");
        assert_eq!(sanitize("\u{1b}]0;t\u{18}X\u{1b}Pq\u{1a}Y"), "XY");
        assert_eq!(sanitize("\u{1b}]0;t\u{9b}1mX"), "X");
        // Unterminated at the end: removed to the end.
        assert_eq!(sanitize("a\u{1b}[31"), "a");
        assert_eq!(sanitize("tail\u{1b}"), "tail");
        assert_eq!(sanitize("a\u{1b}("), "a");
        assert_eq!(sanitize("a\u{1b}]0;never ends\nat all"), "a");
        assert_eq!(sanitize("a\u{1b}]0;t\u{1b}"), "a");
    }

    #[test]
    fn sanitize_turns_every_line_break_into_a_line_feed() {
        assert_eq!(
            sanitize("a\r\nb\rc\nd\u{2028}e\u{2029}f\tg"),
            "a\nb\nc\nd\ne\nf\tg"
        );
        assert_eq!(sanitize("10%\r20%\r"), "10%\n20%\n", "a progress bar");
        assert_eq!(sanitize("a\r\r\nb"), "a\n\nb");
        assert_eq!(
            sanitize("a\r\u{1b}[K\nb"),
            "a\nb",
            "an invisible sequence between CR and LF still makes one break"
        );
        assert_eq!(sanitize("a\rb\nc"), "a\nb\nc");
    }

    #[test]
    fn sanitizing_in_pieces_equals_sanitizing_the_whole() {
        let samples = [
            "a\u{1b}[1;38;2;255;0;0mb\u{1b}[0m",
            "x\u{1b}]8;;https://a\u{1b}\\link\u{1b}]8;;\u{1b}\\y",
            "x\u{1b}Pq#0\u{7}b\u{1b}\\y\u{9d}t\u{9c}z",
            "10%\r\n20%\r30%\u{2028}\u{1b}\u{1b}(B\u{1b}OAq",
            "a\u{1b}]0;never ends",
        ];
        for text in samples {
            let whole = sanitize(text).into_owned();
            let chars: Vec<char> = text.chars().collect();
            for cut in 0..=chars.len() {
                let (head, tail): (String, String) =
                    (chars[..cut].iter().collect(), chars[cut..].iter().collect());
                let mut sanitizer = Sanitizer::default();
                let pieces = sanitizer.push(&head) + &sanitizer.push(&tail);
                assert_eq!(pieces, whole, "{text:?} cut at {cut}");
            }
        }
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

    #[test]
    fn one_line_folds_whitespace_and_drops_controls() {
        assert_eq!(
            one_line("  a\n\tb  \u{1b}[31mc "),
            "a b c",
            "a whole escape sequence goes"
        );
        assert_eq!(
            one_line("a\rb\u{2028}c"),
            "a b c",
            "CR and U+2028 break like a line feed"
        );
        assert_eq!(one_line(" \n "), "");
    }
}
