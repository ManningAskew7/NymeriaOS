//! What the user's own text may contain: the cleaning applied to typed
//! characters, pastes, history lines, the editor's result and file names.
//!
//! This is not `text::sanitize`, which is written for model and server
//! output and drops everything after a string sequence that never ends. Here
//! the text is the user's own message, so an unterminated sequence costs its
//! introducer alone, and the rule removes only what cannot be meant as text:
//! - terminal escape sequences go whole (`ESC [ 31 m`, an OSC title, a DCS
//!   string, `ESC 7`, and their C1 spellings), not just their ESC byte, so a
//!   coloured paste does not leave `[31m` in the message;
//! - CRLF, lone CR and the Unicode line and paragraph separators become LF;
//! - other control characters go, except line feed and tab;
//! - ZWJ, ZWNJ and the left-to-right and right-to-left marks stay, as
//!   `sanitize` keeps them: Persian and several Indic scripts need ZWNJ,
//!   emoji need ZWJ, and mixed-direction text needs the marks;
//! - the bidi embeddings, overrides and isolates, and the other invisible
//!   format characters `text::is_unsafe_char` lists (zero width space, word
//!   joiner, byte order mark, tag characters), still go: they reorder or hide
//!   text on screen, so what is shown would differ from what is sent;
//! - the noncharacters U+FDD0 to U+FDEF go: they are reserved for a
//!   program's own use, and the composer marks its large pastes with one.

use crate::text;

const ESC: char = '\u{1b}';
const BEL: char = '\u{7}';
/// The C1 string terminator.
const ST: char = '\u{9c}';

/// True for a character the composer may hold, after line separators have
/// been turned into line feeds.
pub(crate) fn keeps(c: char) -> bool {
    !matches!(c, '\u{FDD0}'..='\u{FDEF}') && !text::is_unsafe_char(c)
}

/// A typed character as the composer stores it: a line or paragraph
/// separator is a line feed, and control characters go (line feed and tab
/// arrive as their own keys, never as typed characters).
pub(crate) fn typed(c: char) -> Option<char> {
    match c {
        '\u{2028}' | '\u{2029}' => Some('\n'),
        c if !c.is_control() && keeps(c) => Some(c),
        _ => None,
    }
}

/// Cleans text that did not come from a single key press.
pub(crate) fn clean(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        i = match c {
            ESC => skip_escape(&chars, i + 1),
            '\u{9b}' => skip_csi(&chars, i + 1),
            // C1 OSC, DCS, SOS, PM and APC introduce strings.
            '\u{9d}' | '\u{90}' | '\u{98}' | '\u{9e}' | '\u{9f}' => skip_string(&chars, i + 1),
            '\r' => {
                out.push('\n');
                // CRLF is one line break.
                if chars.get(i + 1) == Some(&'\n') {
                    i + 2
                } else {
                    i + 1
                }
            }
            '\u{2028}' | '\u{2029}' => {
                out.push('\n');
                i + 1
            }
            c => {
                if keeps(c) {
                    out.push(c);
                }
                i + 1
            }
        };
    }
    out
}

/// Skips the rest of a sequence whose ESC was at `start - 1`, returning the
/// index after it.
fn skip_escape(chars: &[char], start: usize) -> usize {
    match chars.get(start) {
        Some('[') => skip_csi(chars, start + 1),
        // OSC, DCS, SOS, PM, APC.
        Some(']' | 'P' | 'X' | '^' | '_') => skip_string(chars, start + 1),
        // SS2 and SS3 shift one following character: `ESC O A` is an arrow.
        Some('N' | 'O') => (start + 2).min(chars.len()),
        // Intermediates then a final byte: `ESC 7`, `ESC ( B`, `ESC # 8`.
        Some(&c) if is_ascii_in(c, 0x20, 0x7E) => {
            let mut i = start;
            while chars.get(i).is_some_and(|&c| is_ascii_in(c, 0x20, 0x2F)) {
                i += 1;
            }
            if chars.get(i).is_some_and(|&c| is_ascii_in(c, 0x30, 0x7E)) {
                i + 1
            } else {
                i
            }
        }
        // A lone ESC, or one before something that cannot continue a
        // sequence: only the ESC goes.
        _ => start,
    }
}

/// Skips CSI parameters and intermediates through the final byte. A
/// character that cannot belong to the sequence ends it early and is kept,
/// so a cut-off sequence never swallows the text after it.
fn skip_csi(chars: &[char], start: usize) -> usize {
    let mut i = start;
    while let Some(&c) = chars.get(i) {
        if is_ascii_in(c, 0x40, 0x7E) {
            return i + 1;
        }
        if !is_ascii_in(c, 0x20, 0x3F) {
            return i;
        }
        i += 1;
    }
    i
}

/// Skips a string sequence through its terminator (BEL, `ESC \` or ST).
/// Without a terminator only the introducer goes, so an unterminated OSC
/// does not eat the rest of a paste.
fn skip_string(chars: &[char], start: usize) -> usize {
    let mut i = start;
    while let Some(&c) = chars.get(i) {
        match c {
            BEL | ST => return i + 1,
            ESC if chars.get(i + 1) == Some(&'\\') => return i + 2,
            _ => i += 1,
        }
    }
    start
}

fn is_ascii_in(c: char, low: u8, high: u8) -> bool {
    (u32::from(low)..=u32::from(high)).contains(&u32::from(c))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn escape_sequences_go_whole() {
        assert_eq!(clean("\u{1b}[31mred\u{1b}[0m text"), "red text");
        assert_eq!(clean("a\u{1b}[1;38;2;255;0;0mb"), "ab", "a long SGR");
        assert_eq!(
            clean("\u{1b}[200~pasted\u{1b}[201~"),
            "pasted",
            "leaked paste markers"
        );
        assert_eq!(clean("x\u{1b}]0;title\u{7}y"), "xy", "OSC ended by BEL");
        assert_eq!(
            clean("x\u{1b}]8;;https://a\u{1b}\\link\u{1b}]8;;\u{1b}\\y"),
            "xlinky",
            "OSC 8 ended by ST"
        );
        assert_eq!(clean("x\u{1b}Pq#0;2;0;0;0\u{1b}\\y"), "xy", "DCS (sixel)");
        assert_eq!(
            clean("x\u{1b}_Gf=100;AAAA\u{1b}\\y"),
            "xy",
            "APC (kitty graphics)"
        );
        assert_eq!(
            clean("a\u{1b}7b\u{1b}(Bc\u{1b}#8d"),
            "abcd",
            "two-byte and nF forms"
        );
        assert_eq!(clean("a\u{1b}OAb\u{1b}OPc"), "abc", "SS3: an arrow and F1");
    }

    #[test]
    fn c1_spellings_go_whole_too() {
        assert_eq!(clean("a\u{9b}31mb"), "ab", "C1 CSI");
        assert_eq!(clean("a\u{9d}0;t\u{9c}b"), "ab", "C1 OSC and ST");
        assert_eq!(clean("a\u{90}data\u{9c}b"), "ab", "C1 DCS");
        assert_eq!(clean("a\u{85}b"), "ab", "other C1 controls are dropped");
    }

    #[test]
    fn a_cut_off_sequence_does_not_swallow_the_text_after_it() {
        assert_eq!(clean("a\u{1b}[31\nnext"), "a\nnext");
        assert_eq!(clean("a\u{1b}]0;never ends"), "a0;never ends");
        assert_eq!(clean("tail\u{1b}"), "tail");
        assert_eq!(clean("a\u{1b}\u{1b}[0mb"), "ab");
        assert_eq!(
            clean("a\u{1b}日b"),
            "a日b",
            "an ESC before non-ASCII goes alone"
        );
    }

    #[test]
    fn line_breaks_of_every_spelling_become_line_feeds() {
        assert_eq!(clean("a\r\nb\rc\nd\u{2028}e\u{2029}f"), "a\nb\nc\nd\ne\nf");
        assert_eq!(clean("a\r\r\nb"), "a\n\nb");
    }

    #[test]
    fn writing_system_marks_stay_and_hiding_characters_go() {
        let persian = "\u{645}\u{6CC}\u{200C}\u{62E}\u{648}\u{627}\u{647}\u{645}";
        assert_eq!(clean(persian), persian, "ZWNJ is orthographic");
        assert_eq!(
            clean("a\u{200E}b\u{200F}c"),
            "a\u{200E}b\u{200F}c",
            "LRM and RLM"
        );
        assert_eq!(clean("👨\u{200D}👩"), "👨\u{200D}👩");
        assert_eq!(
            clean("x\u{202E}evil\u{202C}\u{2066}y\u{2069}"),
            "xevily",
            "overrides and isolates"
        );
        assert_eq!(
            clean("a\u{200B}b\u{FEFF}c\u{E0041}d\u{2060}e"),
            "abcde",
            "invisible characters"
        );
        assert_eq!(
            clean("tab\there\u{0}\u{7f}"),
            "tab\there",
            "tab kept, NUL and DEL dropped"
        );
        assert_eq!(
            clean("a\u{FDD0}b\u{FDEF}c\u{FDCF}\u{FDF0}"),
            "abc\u{FDCF}\u{FDF0}",
            "the noncharacters a paste could be mistaken for, and only those"
        );
    }

    #[test]
    fn typed_characters_follow_the_same_rule() {
        assert_eq!(typed('\u{200C}'), Some('\u{200C}'));
        assert_eq!(typed('\u{2028}'), Some('\n'));
        assert_eq!(typed('\u{202E}'), None);
        assert_eq!(typed('\u{1b}'), None);
        assert_eq!(typed('\n'), None, "a line feed is the Newline action's");
        assert_eq!(typed('\t'), None, "a tab is the Tab key's");
        assert_eq!(typed('é'), Some('é'));
        assert_eq!(typed(super::super::paste::MARK), None);
    }
}
