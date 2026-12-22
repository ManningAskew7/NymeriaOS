//! Terminal-independent keys and the key map from keys to composer actions.
//!
//! `nym-term` converts its backend's events into [`Key`];
//! [`Composer::map`](super::Composer::map) turns a key into an [`Action`]
//! that names a gesture ("newline", "kill to end of line"), through the
//! table here and the composer's chord state. What a gesture does in the
//! current state (an empty buffer, a running turn, an open completion menu)
//! is decided by [`Composer::apply`](super::Composer::apply), so this table
//! stays a plain lookup that a configurable key map can replace later.

use std::ops::BitOr;

/// Modifier keys held during a key press.
///
/// Super, Hyper and Meta are not modelled: the converter should fold Meta
/// into `alt` (that is how a terminal reports an Option key set to act as
/// Meta) and drop the others.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Hash)]
pub struct Modifiers {
    pub shift: bool,
    pub ctrl: bool,
    pub alt: bool,
}

impl Modifiers {
    pub const NONE: Self = Self {
        shift: false,
        ctrl: false,
        alt: false,
    };
    pub const SHIFT: Self = Self {
        shift: true,
        ..Self::NONE
    };
    pub const CTRL: Self = Self {
        ctrl: true,
        ..Self::NONE
    };
    pub const ALT: Self = Self {
        alt: true,
        ..Self::NONE
    };
}

impl BitOr for Modifiers {
    type Output = Self;

    fn bitor(self, rhs: Self) -> Self {
        Self {
            shift: self.shift || rhs.shift,
            ctrl: self.ctrl || rhs.ctrl,
            alt: self.alt || rhs.alt,
        }
    }
}

/// The key itself, without modifiers. Covers every key `nym-term`'s input
/// stream reports; the composer leaves the function keys unbound, so the
/// app may give them meaning before or after it.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum KeyCode {
    /// A character key. Control chords arrive as the letter with
    /// [`Modifiers::ctrl`] set, as crossterm reports them (byte 0x0A is
    /// `Char('j')` with Ctrl, byte 0x1F is `Char('7')` with Ctrl).
    Char(char),
    Enter,
    Escape,
    Backspace,
    Delete,
    Tab,
    /// Shift+Tab.
    BackTab,
    Left,
    Right,
    Up,
    Down,
    Home,
    End,
    PageUp,
    PageDown,
    /// F1 is `Function(1)`.
    Function(u8),
}

/// One input event for the composer.
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub enum Key {
    Press {
        code: KeyCode,
        mods: Modifiers,
    },
    /// A bracketed paste, delivered whole. It is inserted as one edit and
    /// never submits, whatever it contains.
    Paste(String),
}

impl Key {
    #[must_use]
    pub const fn new(code: KeyCode, mods: Modifiers) -> Self {
        Self::Press { code, mods }
    }

    /// A key with no modifiers.
    #[must_use]
    pub const fn plain(code: KeyCode) -> Self {
        Self::new(code, Modifiers::NONE)
    }

    /// A typed character.
    #[must_use]
    pub const fn char(c: char) -> Self {
        Self::plain(KeyCode::Char(c))
    }

    /// Ctrl plus a character.
    #[must_use]
    pub const fn ctrl(c: char) -> Self {
        Self::new(KeyCode::Char(c), Modifiers::CTRL)
    }

    /// Alt plus a character.
    #[must_use]
    pub const fn alt(c: char) -> Self {
        Self::new(KeyCode::Char(c), Modifiers::ALT)
    }
}

/// A composer gesture. Most map one to one onto an emacs command; the
/// doc of each says what it does in the plain editing state.
/// [`Composer::apply`](super::Composer::apply) documents how an open
/// completion menu or history search changes that.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Action {
    /// Nothing: an unbound key, or the first key of a chord.
    None,
    /// Insert a typed character.
    Insert(char),
    /// Insert a bracketed paste as one edit.
    Paste(String),
    /// Insert a line feed.
    Newline,
    /// Submit, or turn a trailing backslash before the caret into a line feed.
    Enter,
    /// One grapheme left.
    Left,
    /// One grapheme right; at the end of the buffer, accept the history suggestion.
    Right,
    WordLeft,
    WordRight,
    /// Start of the logical line.
    LineStart,
    /// End of the logical line; at the end of the buffer, accept the history suggestion.
    LineEnd,
    BufferStart,
    BufferEnd,
    /// Previous row; from the first row, the next older history entry.
    Up,
    /// Next row; from the last row, the next newer history entry, and from
    /// the draft, a request to recall queued messages.
    Down,
    /// Page Up: the next older history entry, wherever the caret is.
    HistoryOlder,
    /// Page Down: the next newer history entry, the draft after the newest.
    HistoryNewer,
    /// Alt+<: the oldest history entry.
    HistoryOldest,
    /// Alt+>: the draft a walk through history set aside.
    HistoryDraft,
    /// Delete the grapheme before the caret.
    Backspace,
    /// Delete the grapheme after the caret.
    Delete,
    /// Ctrl+D: exit on an empty buffer, otherwise delete forward.
    DeleteOrExit,
    /// Ctrl+K: kill to the end of the line, or the line feed when already there.
    KillLineEnd,
    /// Ctrl+U: kill to the start of the line, or the line feed when already there.
    KillLineStart,
    /// Ctrl+W: kill the whitespace-delimited word before the caret.
    KillBigWordBack,
    /// Alt+Backspace: kill the word before the caret.
    KillWordBack,
    /// Alt+D: kill the word after the caret.
    KillWordForward,
    Yank,
    YankPop,
    /// Ctrl+T: swap the graphemes on either side of the caret, at the end of
    /// a line the last two.
    Transpose,
    /// Alt+U, Alt+L and Alt+C: rewrite the letters from the caret to the end
    /// of the word (the one Alt+F moves over) and move past it.
    CaseWord(WordCase),
    Undo,
    Redo,
    /// Ctrl+C: clear the buffer when idle, otherwise ask the app to interrupt.
    Interrupt,
    Escape,
    /// Ctrl+G.
    Abort,
    /// Tab: complete the `@path` token under the caret, or select the next item.
    Complete,
    /// Shift+Tab: select the previous completion item.
    CompletePrev,
    /// Ctrl+R: start reverse history search, or find the next older match.
    SearchBackward,
    /// Ctrl+S inside a search: find the next newer match.
    SearchForward,
    Redraw,
    OpenEditor,
}

/// How [`Action::CaseWord`] rewrites a word.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum WordCase {
    Upper,
    Lower,
    /// The first letter after anything that is neither a letter nor a digit
    /// upper-case, the others lower-case.
    Capital,
}

/// Whether a character key with `mods` types its character: with no
/// modifier but Shift, or with Ctrl and Alt on a key that is not a letter.
/// Windows reports AltGr as Ctrl+Alt; without that second case a German
/// keyboard could not type `@` (AltGr+Q), the attachment trigger.
pub(crate) const fn types(c: char, mods: Modifiers) -> bool {
    (!mods.ctrl && !mods.alt) || (mods.ctrl && mods.alt && !c.is_ascii_alphabetic())
}

/// The key map. Its only state is the Ctrl+X chord prefix.
#[derive(Clone, Debug, Default)]
pub(crate) struct Keymap {
    after_ctrl_x: bool,
}

impl Keymap {
    /// Forgets a pending Ctrl+X.
    pub(crate) fn clear(&mut self) {
        self.after_ctrl_x = false;
    }

    /// Maps a key to the action it stands for.
    ///
    /// Ctrl+X starts a chord: Ctrl+X Ctrl+E opens the external editor and
    /// Ctrl+X Ctrl+U undoes (the emacs spelling). Any other key after Ctrl+X
    /// drops the prefix and is mapped as if it came alone, as prompt_toolkit
    /// does, so a stray Ctrl+X never swallows the next keystroke.
    pub(crate) fn map(&mut self, key: Key) -> Action {
        let after_ctrl_x = std::mem::take(&mut self.after_ctrl_x);
        let (code, mods) = match key {
            Key::Paste(text) => return Action::Paste(text),
            Key::Press { code, mods } => (code, mods),
        };
        if after_ctrl_x && mods.ctrl && !mods.alt {
            match code {
                KeyCode::Char('e' | 'E') => return Action::OpenEditor,
                KeyCode::Char('u' | 'U') => return Action::Undo,
                _ => {}
            }
        }
        match code {
            KeyCode::Char(c) => self.map_char(c, mods),
            KeyCode::Enter if mods == Modifiers::NONE => Action::Enter,
            // Shift+Enter (kitty keyboard protocol), Alt+Enter (Escape then
            // Enter) and Ctrl+Enter all insert a line feed.
            KeyCode::Enter => Action::Newline,
            KeyCode::Tab if mods.shift => Action::CompletePrev,
            KeyCode::Tab => Action::Complete,
            KeyCode::BackTab => Action::CompletePrev,
            KeyCode::Backspace if mods.ctrl || mods.alt => Action::KillWordBack,
            KeyCode::Backspace => Action::Backspace,
            KeyCode::Delete if mods.ctrl || mods.alt => Action::KillWordForward,
            KeyCode::Delete => Action::Delete,
            KeyCode::Left if mods.ctrl || mods.alt => Action::WordLeft,
            KeyCode::Left => Action::Left,
            KeyCode::Right if mods.ctrl || mods.alt => Action::WordRight,
            KeyCode::Right => Action::Right,
            KeyCode::Up => Action::Up,
            KeyCode::Down => Action::Down,
            KeyCode::Home if mods.ctrl => Action::BufferStart,
            KeyCode::Home => Action::LineStart,
            KeyCode::End if mods.ctrl => Action::BufferEnd,
            KeyCode::End => Action::LineEnd,
            KeyCode::Escape => Action::Escape,
            // With a modifier they are often the terminal's own.
            KeyCode::PageUp if mods == Modifiers::NONE => Action::HistoryOlder,
            KeyCode::PageDown if mods == Modifiers::NONE => Action::HistoryNewer,
            KeyCode::PageUp | KeyCode::PageDown | KeyCode::Function(_) => Action::None,
        }
    }

    fn map_char(&mut self, c: char, mods: Modifiers) -> Action {
        if types(c, mods) {
            return Action::Insert(c);
        }
        if mods.ctrl {
            return self.map_ctrl(c, mods.shift);
        }
        // Alt, the only modifier left.
        match c.to_ascii_lowercase() {
            'b' => Action::WordLeft,
            'f' => Action::WordRight,
            'd' => Action::KillWordForward,
            'y' => Action::YankPop,
            // Redo where Ctrl+Shift+Z arrives as the same byte as Ctrl+Z.
            'z' => Action::Redo,
            'u' => Action::CaseWord(WordCase::Upper),
            'l' => Action::CaseWord(WordCase::Lower),
            'c' => Action::CaseWord(WordCase::Capital),
            // The kitty protocol names the key without its Shift: these are
            // `<` and `>` as a US keyboard types them, and `>` as a German
            // one does (Shift and its `<` key).
            ',' if mods.shift => Action::HistoryOldest,
            '.' | '<' if mods.shift => Action::HistoryDraft,
            '<' => Action::HistoryOldest,
            '>' => Action::HistoryDraft,
            _ => Action::None,
        }
    }

    fn map_ctrl(&mut self, c: char, shift: bool) -> Action {
        // A legacy terminal sends Ctrl+Shift+Z as an uppercase Z with Ctrl;
        // the kitty protocol sends a lowercase z with Shift.
        if c == 'Z' || (c == 'z' && shift) {
            return Action::Redo;
        }
        match c.to_ascii_lowercase() {
            'a' => Action::LineStart,
            'b' => Action::Left,
            'c' => Action::Interrupt,
            'd' => Action::DeleteOrExit,
            'e' => Action::LineEnd,
            'f' => Action::Right,
            'g' => Action::Abort,
            'h' => Action::Backspace,
            'j' => Action::Newline,
            'k' => Action::KillLineEnd,
            'l' => Action::Redraw,
            'm' => Action::Enter,
            'n' => Action::Down,
            'p' => Action::Up,
            'r' => Action::SearchBackward,
            's' => Action::SearchForward,
            't' => Action::Transpose,
            'u' => Action::KillLineStart,
            'w' => Action::KillBigWordBack,
            'x' => {
                self.after_ctrl_x = true;
                Action::None
            }
            'y' => Action::Yank,
            // Ctrl+_ and Ctrl+/ both send byte 0x1F, which crossterm reports
            // as Ctrl+7.
            'z' | '_' | '/' | '7' => Action::Undo,
            _ => Action::None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn map(key: Key) -> Action {
        Keymap::default().map(key)
    }

    #[test]
    fn enter_submits_and_every_modified_enter_inserts_a_newline() {
        assert_eq!(map(Key::plain(KeyCode::Enter)), Action::Enter);
        for mods in [Modifiers::SHIFT, Modifiers::ALT, Modifiers::CTRL] {
            assert_eq!(map(Key::new(KeyCode::Enter, mods)), Action::Newline);
        }
        assert_eq!(map(Key::ctrl('j')), Action::Newline);
    }

    #[test]
    fn typed_characters_insert_but_alt_and_ctrl_letters_do_not() {
        assert_eq!(map(Key::char('x')), Action::Insert('x'));
        assert_eq!(
            map(Key::new(KeyCode::Char('X'), Modifiers::SHIFT)),
            Action::Insert('X')
        );
        assert_eq!(map(Key::alt('q')), Action::None);
        assert_eq!(map(Key::ctrl('q')), Action::None);
    }

    #[test]
    fn altgr_reported_as_ctrl_alt_still_types() {
        let altgr = Modifiers::CTRL | Modifiers::ALT;
        assert_eq!(
            map(Key::new(KeyCode::Char('@'), altgr)),
            Action::Insert('@')
        );
        assert_eq!(
            map(Key::new(KeyCode::Char('€'), altgr)),
            Action::Insert('€')
        );
        assert_eq!(map(Key::new(KeyCode::Char('q'), altgr)), Action::None);
    }

    #[test]
    fn ctrl_x_ctrl_e_is_a_chord_and_a_broken_chord_maps_the_second_key() {
        let mut keymap = Keymap::default();
        assert_eq!(keymap.map(Key::ctrl('x')), Action::None);
        assert_eq!(keymap.map(Key::ctrl('e')), Action::OpenEditor);
        assert_eq!(
            keymap.map(Key::ctrl('e')),
            Action::LineEnd,
            "Ctrl+E alone is end of line"
        );

        assert_eq!(keymap.map(Key::ctrl('x')), Action::None);
        assert_eq!(keymap.map(Key::char('a')), Action::Insert('a'));
        assert_eq!(
            keymap.map(Key::ctrl('e')),
            Action::LineEnd,
            "the broken chord is forgotten"
        );

        assert_eq!(keymap.map(Key::ctrl('x')), Action::None);
        assert_eq!(keymap.map(Key::ctrl('u')), Action::Undo);
    }

    #[test]
    fn redo_has_a_spelling_for_every_terminal() {
        assert_eq!(map(Key::ctrl('Z')), Action::Redo);
        assert_eq!(
            map(Key::new(
                KeyCode::Char('z'),
                Modifiers::CTRL | Modifiers::SHIFT
            )),
            Action::Redo
        );
        assert_eq!(map(Key::alt('z')), Action::Redo);
        assert_eq!(map(Key::ctrl('z')), Action::Undo);
        assert_eq!(
            map(Key::ctrl('7')),
            Action::Undo,
            "byte 0x1F (Ctrl+_ and Ctrl+/)"
        );
    }

    #[test]
    fn word_and_buffer_motions_have_their_modifier_spellings() {
        assert_eq!(
            map(Key::new(KeyCode::Left, Modifiers::CTRL)),
            Action::WordLeft
        );
        assert_eq!(
            map(Key::new(KeyCode::Right, Modifiers::ALT)),
            Action::WordRight
        );
        assert_eq!(
            map(Key::new(KeyCode::Backspace, Modifiers::ALT)),
            Action::KillWordBack
        );
        assert_eq!(
            map(Key::new(KeyCode::Delete, Modifiers::CTRL)),
            Action::KillWordForward
        );
        assert_eq!(
            map(Key::new(KeyCode::Home, Modifiers::CTRL)),
            Action::BufferStart
        );
        assert_eq!(
            map(Key::new(KeyCode::End, Modifiers::CTRL)),
            Action::BufferEnd
        );
        assert_eq!(
            map(Key::ctrl('h')),
            Action::Backspace,
            "byte 0x08 is backspace"
        );
    }

    #[test]
    fn the_page_keys_walk_history_only_without_a_modifier() {
        assert_eq!(map(Key::plain(KeyCode::PageUp)), Action::HistoryOlder);
        assert_eq!(map(Key::plain(KeyCode::PageDown)), Action::HistoryNewer);
        for mods in [Modifiers::SHIFT, Modifiers::CTRL, Modifiers::ALT] {
            assert_eq!(map(Key::new(KeyCode::PageUp, mods)), Action::None);
            assert_eq!(map(Key::new(KeyCode::PageDown, mods)), Action::None);
        }
    }

    #[test]
    fn the_ends_of_history_have_a_spelling_for_every_terminal() {
        let shifted = Modifiers::ALT | Modifiers::SHIFT;
        // A US keyboard makes `<` and `>` with Shift from `,` and `.`; a
        // German one has a `<` key, whose Shift makes the `>`.
        for key in [Key::alt('<'), Key::new(KeyCode::Char(','), shifted)] {
            assert_eq!(map(key.clone()), Action::HistoryOldest, "{key:?}");
        }
        for key in [
            Key::alt('>'),
            Key::new(KeyCode::Char('<'), shifted),
            Key::new(KeyCode::Char('>'), shifted),
            Key::new(KeyCode::Char('.'), shifted),
        ] {
            assert_eq!(map(key.clone()), Action::HistoryDraft, "{key:?}");
        }
        assert_eq!(map(Key::alt(',')), Action::None);
        assert_eq!(map(Key::alt('.')), Action::None);
    }

    #[test]
    fn paste_passes_through_and_cancels_a_pending_chord() {
        let mut keymap = Keymap::default();
        keymap.map(Key::ctrl('x'));
        assert_eq!(
            keymap.map(Key::Paste("a\nb".into())),
            Action::Paste("a\nb".into())
        );
        assert_eq!(keymap.map(Key::ctrl('e')), Action::LineEnd);
    }
}
