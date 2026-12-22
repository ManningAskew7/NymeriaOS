//! Terminal mode sequences: what the client switches on at start and the one
//! canonical way back.
//!
//! The restore sequence is shared by every exit path (quit, panic, signals)
//! and by the handoff to an external program. It is safe to write more than
//! once and safe to write when [`enter`] never ran.

use crate::caps::{Platform, TerminalInfo};

/// Begin a synchronized update (DEC mode 2026).
pub const SYNC_BEGIN: &str = "\x1b[?2026h";
/// End a synchronized update.
pub const SYNC_END: &str = "\x1b[?2026l";
pub const CURSOR_HIDE: &str = "\x1b[?25l";
pub const CURSOR_SHOW: &str = "\x1b[?25h";
pub const AUTOWRAP_ON: &str = "\x1b[?7h";
pub const AUTOWRAP_OFF: &str = "\x1b[?7l";
/// Erase from the cursor to the end of the line.
pub const ERASE_LINE_RIGHT: &str = "\x1b[K";
/// Erase from the cursor to the end of the screen.
pub const ERASE_DOWN: &str = "\x1b[J";
const BRACKETED_PASTE_ON: &str = "\x1b[?2004h";
const BRACKETED_PASTE_OFF: &str = "\x1b[?2004l";
/// Push the kitty keyboard flags: disambiguate escape codes. Terminals
/// without the protocol ignore it.
const KEYBOARD_PUSH: &str = "\x1b[>1u";
const KEYBOARD_POP: &str = "\x1b[<u";
/// Save and restore the window title on the terminal's title stack.
const TITLE_PUSH: &str = "\x1b[22;0t";
const TITLE_POP: &str = "\x1b[23;0t";
/// The empty title, written before the pop: a terminal without a title
/// stack then falls back to its own default instead of keeping the
/// thread's name. The Windows console, which has none, goes back to the
/// title it started with, and the shell then puts back its own (D184).
const TITLE_CLEAR: &str = "\x1b]0;\x07";
/// The most characters a title keeps, as in the Python client.
const TITLE_LIMIT: usize = 120;

/// Save the cursor (DECSC), written as the terminal is handed out. xterm
/// restores the cursor on leaving the alternate screen even when it was
/// never entered ([`RECLAIM`] after a program killed before entering it),
/// and with nothing saved that is the top left corner, where the next frame
/// would overwrite what is on screen.
pub const SAVE_CURSOR: &str = "\x1b7";
/// What a program that ended without cleaning up (killed by a signal) may
/// have left on: its own screen, mouse reporting, application cursor and
/// keypad keys, odd colors, autowrap off, a hidden cursor. Written before
/// the session's own modes, which a terminal keeps per screen.
pub const RECLAIM: &str =
    "\x1b[?1049l\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?1l\x1b>\x1b[0m\x1b[?7h\x1b[?25h";

/// Which optional modes the client turns on.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Modes {
    pub bracketed_paste: bool,
    pub enhanced_keyboard: bool,
    pub title: bool,
}

impl Modes {
    /// Everything on.
    #[must_use]
    pub const fn all() -> Self {
        Self {
            bracketed_paste: true,
            enhanced_keyboard: true,
            title: true,
        }
    }

    /// What is worth turning on for this terminal. On Windows the keys are
    /// console input records, which carry neither a bracketed paste nor a
    /// kitty key report, so those two are not written (D140).
    /// The title only where the terminal takes it ([`TerminalInfo::title`]).
    #[must_use]
    pub const fn for_terminal(platform: Platform, info: &TerminalInfo) -> Self {
        let reported = !matches!(platform, Platform::Windows);
        Self {
            bracketed_paste: reported,
            enhanced_keyboard: reported,
            title: info.title,
        }
    }
}

/// The bytes that switch the requested modes on.
#[must_use]
pub fn enter(modes: Modes) -> String {
    let mut out = String::new();
    if modes.title {
        out.push_str(TITLE_PUSH);
    }
    if modes.bracketed_paste {
        out.push_str(BRACKETED_PASTE_ON);
    }
    if modes.enhanced_keyboard {
        out.push_str(KEYBOARD_PUSH);
    }
    out
}

/// The bytes that put the terminal back: synchronized update ended, default
/// colors, cursor visible, autowrap on, and every mode [`enter`] switched on
/// switched off again. Leaving raw mode is the caller's job, since that is a
/// system call and not a byte sequence.
#[must_use]
pub fn restore(modes: Modes) -> String {
    let mut out = String::new();
    out.push_str(SYNC_END);
    out.push_str("\x1b[0m");
    out.push_str(AUTOWRAP_ON);
    out.push_str(CURSOR_SHOW);
    if modes.enhanced_keyboard {
        out.push_str(KEYBOARD_POP);
    }
    if modes.bracketed_paste {
        out.push_str(BRACKETED_PASTE_OFF);
    }
    if modes.title {
        out.push_str(TITLE_CLEAR);
        out.push_str(TITLE_POP);
    }
    out
}

/// The bytes that set the window title to `title`, made one clean line
/// first: server text (a thread's title) must not end the sequence early and
/// hand the rest to the terminal as commands, so control characters and
/// whole escape sequences are taken out, white space runs become one space,
/// and a title longer than 120 characters is cut with `...`, between two
/// characters as a reader sees them (an emoji of several code points is
/// kept whole or left out).
#[must_use]
pub fn set_title(title: &str) -> String {
    let line = nym_core::text::one_line(title);
    let line = if line.chars().count() > TITLE_LIMIT {
        let mut room = TITLE_LIMIT - 3;
        let kept: String = nym_core::text::graphemes(&line)
            .take_while(|grapheme| {
                let length = grapheme.chars().count();
                let fits = length <= room;
                room = room.saturating_sub(length);
                fits
            })
            .collect();
        format!("{}...", kept.trim_end())
    } else {
        line
    };
    format!("\x1b]0;{line}\x07")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unix_writes_every_mode_and_windows_leaves_out_what_its_input_cannot_answer() {
        let on = |platform| {
            let info = TerminalInfo::detect_on(platform, |name| {
                (name == "TERM").then(|| "xterm-256color".to_owned())
            });
            Modes::for_terminal(platform, &info)
        };
        for platform in [Platform::Unix, Platform::Mac] {
            assert_eq!(enter(on(platform)), enter(Modes::all()), "byte for byte");
            assert_eq!(restore(on(platform)), restore(Modes::all()));
        }
        let windows = on(Platform::Windows);
        assert_eq!(enter(windows), TITLE_PUSH);
        let back = restore(windows);
        assert!(!back.contains(BRACKETED_PASTE_OFF) && !back.contains(KEYBOARD_POP));
        assert!(back.contains(TITLE_CLEAR), "the console's own title");
    }

    #[test]
    fn the_title_is_pushed_cleared_and_popped_only_where_it_is_taken() {
        let titled = Modes::all();
        assert!(enter(titled).starts_with(TITLE_PUSH));
        assert!(
            restore(titled).ends_with("\x1b]0;\x07\x1b[23;0t"),
            "cleared, then the old title popped"
        );
        let untitled = Modes {
            title: false,
            ..Modes::all()
        };
        assert!(!enter(untitled).contains("\x1b[22"));
        let back = restore(untitled);
        assert!(!back.contains("\x1b[23") && !back.contains("\x1b]0;"));
    }

    #[test]
    fn a_title_is_one_clean_line_of_at_most_120_characters() {
        assert_eq!(set_title("Fixture notes"), "\x1b]0;Fixture notes\x07");
        // A title that tries to end the sequence and run its own.
        assert_eq!(
            set_title("Notes\x07\x1b]0;owned\x07 \x1b[2Jand\n\tmore\u{202E}"),
            "\x1b]0;Notes and more\x07"
        );
        assert_eq!(
            set_title("\u{9c}x\u{1b}"),
            "\x1b]0;x\x07",
            "C1 controls too"
        );
        let long = "word ".repeat(40);
        let set = set_title(&long);
        let shown = set.trim_start_matches("\x1b]0;").trim_end_matches('\x07');
        assert_eq!(shown.chars().count(), 120);
        assert!(
            shown.ends_with(" wo..."),
            "cut at 117 as Python cuts: {shown}"
        );
    }

    #[test]
    fn a_title_of_exactly_120_characters_is_kept_whole_in_any_script() {
        for character in ["x", "\u{e9}", "\u{8a18}"] {
            let whole = character.repeat(120);
            assert_eq!(set_title(&whole), format!("\x1b]0;{whole}\x07"));
            let kept = character.repeat(117);
            assert_eq!(
                set_title(&character.repeat(121)),
                format!("\x1b]0;{kept}...\x07"),
                "one more is cut"
            );
        }
    }

    #[test]
    fn a_cut_title_ends_neither_in_a_space_nor_in_half_a_character() {
        let cut = |filler: usize, at_the_cut: &str| {
            let title = format!("{}{at_the_cut}{}", "x".repeat(filler), "y".repeat(20));
            let set = set_title(&title);
            set.trim_start_matches("\x1b]0;")
                .trim_end_matches('\x07')
                .trim_start_matches('x')
                .to_owned()
        };
        assert_eq!(cut(116, " "), "...", "no space before the dots");
        // Each of these is one character on screen and several in the text:
        // a family, a flag, an accent of its own.
        let family = "\u{1F468}\u{200D}\u{1F469}\u{200D}\u{1F467}";
        assert_eq!(cut(112, family), format!("{family}..."), "it just fits");
        assert_eq!(cut(113, family), "...", "it does not, so none of it stays");
        let flag = "\u{1F1E6}\u{1F1FA}";
        assert_eq!(cut(116, flag), "...");
        assert_eq!(cut(116, "e\u{301}"), "...", "not an e without its accent");
    }
}
