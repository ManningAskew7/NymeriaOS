//! Terminal mode sequences: what the client switches on at start and the one
//! canonical way back.
//!
//! The restore sequence is shared by every exit path (quit, panic, signals)
//! and by the handoff to an external program. It is safe to write more than
//! once and safe to write when [`enter`] never ran.

use crate::caps::Platform;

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

    /// What is worth turning on where the keys come from. On Windows they
    /// are console input records, which carry neither a bracketed paste
    /// nor a kitty key report, so those two are not written (written blind:
    /// type-checked, never run, D140).
    #[must_use]
    pub const fn for_platform(platform: Platform) -> Self {
        match platform {
            Platform::Windows => Self {
                bracketed_paste: false,
                enhanced_keyboard: false,
                title: true,
            },
            Platform::Unix | Platform::Mac => Self::all(),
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
        out.push_str(TITLE_POP);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unix_writes_every_mode_and_windows_leaves_out_what_its_input_cannot_answer() {
        for platform in [Platform::Unix, Platform::Mac] {
            let modes = Modes::for_platform(platform);
            assert_eq!(enter(modes), enter(Modes::all()), "byte for byte");
            assert_eq!(restore(modes), restore(Modes::all()));
        }
        let windows = Modes::for_platform(Platform::Windows);
        assert_eq!(enter(windows), TITLE_PUSH);
        let back = restore(windows);
        assert!(!back.contains(BRACKETED_PASTE_OFF) && !back.contains(KEYBOARD_POP));
        assert!(back.ends_with(TITLE_POP));
    }
}
