//! A headless terminal emulator for tests.
//!
//! Backed by `alacritty_terminal`, chosen over a fixed-grid emulator because
//! its scrollback reflows on resize and every row records whether it wrapped
//! into the next one. Those two properties are what the engine's copy and
//! resize behavior depend on.
//!
//! Known limit: a space written in the default style is indistinguishable
//! from a cell that was never written. Trailing padding in the default style
//! is therefore caught by [`trailing_space_before_break`] over the raw bytes,
//! not by the grid.

use std::sync::{Arc, Mutex};

use alacritty_terminal::Term;
use alacritty_terminal::event::{Event, EventListener};
use alacritty_terminal::grid::Dimensions;
use alacritty_terminal::index::{Column, Line};
use alacritty_terminal::term::cell::{Cell, Flags};
use alacritty_terminal::term::{Config, TermMode};
use alacritty_terminal::vte::ansi::{Color, NamedColor, Processor};

/// Rows of scrollback the emulator keeps.
const HISTORY: usize = 50_000;

#[derive(Clone, Copy)]
struct Size {
    columns: usize,
    lines: usize,
}

impl Dimensions for Size {
    fn total_lines(&self) -> usize {
        self.lines
    }

    fn screen_lines(&self) -> usize {
        self.lines
    }

    fn columns(&self) -> usize {
        self.columns
    }
}

/// Records what the terminal would send back to the program.
#[derive(Clone, Default)]
struct Recorder {
    replies: Arc<Mutex<Vec<String>>>,
    clipboard: Arc<Mutex<Vec<String>>>,
    titles: Arc<Mutex<Vec<Option<String>>>>,
}

impl EventListener for Recorder {
    fn send_event(&self, event: Event) {
        match event {
            Event::PtyWrite(text) => self.replies.lock().expect("replies lock").push(text),
            Event::ClipboardStore(_, text) => {
                self.clipboard.lock().expect("clipboard lock").push(text);
            }
            Event::Title(title) => self.titles.lock().expect("titles lock").push(Some(title)),
            Event::ResetTitle => self.titles.lock().expect("titles lock").push(None),
            _ => {}
        }
    }
}

/// One physical row of the emulator's buffer.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct EmuLine {
    /// The row's text up to its last non-empty cell.
    pub text: String,
    /// True when the terminal wrapped this row into the next one, so both are
    /// one logical line for copy and reflow.
    pub wrapped: bool,
}

/// A headless terminal: feed it bytes, then ask what is on screen.
pub struct Emu {
    term: Term<Recorder>,
    parser: Processor,
    recorder: Recorder,
    raw: Vec<u8>,
}

impl Emu {
    /// A terminal of `columns` by `lines` with empty scrollback.
    #[must_use]
    pub fn new(columns: usize, lines: usize) -> Self {
        let recorder = Recorder::default();
        let config = Config {
            scrolling_history: HISTORY,
            ..Config::default()
        };
        let term = Term::new(config, &Size { columns, lines }, recorder.clone());
        Self {
            term,
            parser: Processor::new(),
            recorder,
            raw: Vec::new(),
        }
    }

    /// Writes program output to the terminal.
    pub fn feed(&mut self, bytes: &[u8]) {
        self.raw.extend_from_slice(bytes);
        self.parser.advance(&mut self.term, bytes);
    }

    /// Resizes the terminal, reflowing wrapped rows as a real terminal does.
    pub fn resize(&mut self, columns: usize, lines: usize) {
        self.term.resize(Size { columns, lines });
    }

    /// `(columns, lines)` of the screen.
    #[must_use]
    pub fn size(&self) -> (usize, usize) {
        (self.term.columns(), self.term.screen_lines())
    }

    /// The cursor as `(screen row, column)`, both from zero.
    #[must_use]
    pub fn cursor(&self) -> (usize, usize) {
        let point = self.term.grid().cursor.point;
        (usize::try_from(point.line.0).unwrap_or(0), point.column.0)
    }

    /// Rows of scrollback above the screen.
    #[must_use]
    pub fn history_len(&self) -> usize {
        self.term.grid().history_size()
    }

    /// Every row, oldest scrollback row first, screen rows last.
    #[must_use]
    pub fn lines(&self) -> Vec<EmuLine> {
        let grid = self.term.grid();
        let top = -i32::try_from(grid.history_size()).expect("history fits i32");
        let bottom = i32::try_from(grid.screen_lines()).expect("screen fits i32");
        (top..bottom).map(|line| self.line(Line(line))).collect()
    }

    /// The screen rows only.
    #[must_use]
    pub fn screen(&self) -> Vec<EmuLine> {
        let bottom = i32::try_from(self.term.screen_lines()).expect("screen fits i32");
        (0..bottom).map(|line| self.line(Line(line))).collect()
    }

    /// The screen rows as text.
    #[must_use]
    pub fn screen_text(&self) -> Vec<String> {
        self.screen().into_iter().map(|line| line.text).collect()
    }

    /// All rows as text, with blank rows after the last written row dropped.
    #[must_use]
    pub fn all_text(&self) -> Vec<String> {
        let mut rows: Vec<String> = self.lines().into_iter().map(|line| line.text).collect();
        while rows.last().is_some_and(String::is_empty) {
            rows.pop();
        }
        rows
    }

    /// What selecting everything and copying would return.
    ///
    /// Rows are joined with a line break, except where a row wrapped into the
    /// next: those are one logical line and are joined with nothing. Rows are
    /// not trimmed, so padding written in a non-default style shows up as
    /// trailing spaces. Blank rows after the last written row are dropped.
    #[must_use]
    pub fn copy_text(&self) -> String {
        let mut lines = self.lines();
        while lines
            .last()
            .is_some_and(|line| line.text.is_empty() && !line.wrapped)
        {
            lines.pop();
        }
        let mut out = String::new();
        let count = lines.len();
        for (index, line) in lines.into_iter().enumerate() {
            out.push_str(&line.text);
            if !line.wrapped && index + 1 < count {
                out.push('\n');
            }
        }
        out
    }

    /// How many times `needle` occurs in what copying everything would return.
    #[must_use]
    pub fn count(&self, needle: &str) -> usize {
        self.copy_text().matches(needle).count()
    }

    #[must_use]
    pub fn cursor_visible(&self) -> bool {
        self.term.mode().contains(TermMode::SHOW_CURSOR)
    }

    #[must_use]
    pub fn autowrap(&self) -> bool {
        self.term.mode().contains(TermMode::LINE_WRAP)
    }

    #[must_use]
    pub fn alt_screen(&self) -> bool {
        self.term.mode().contains(TermMode::ALT_SCREEN)
    }

    #[must_use]
    pub fn bracketed_paste(&self) -> bool {
        self.term.mode().contains(TermMode::BRACKETED_PASTE)
    }

    #[must_use]
    pub fn mouse_reporting(&self) -> bool {
        self.term.mode().intersects(TermMode::MOUSE_MODE)
    }

    /// Everything the terminal sent back to the program (replies to queries).
    #[must_use]
    pub fn replies(&self) -> Vec<String> {
        self.recorder.replies.lock().expect("replies lock").clone()
    }

    /// Text the program stored in the clipboard through the terminal.
    #[must_use]
    pub fn clipboard_writes(&self) -> Vec<String> {
        self.recorder
            .clipboard
            .lock()
            .expect("clipboard lock")
            .clone()
    }

    /// Every window title the program set, in order, a title popped from
    /// the terminal's title stack included; `None` is the terminal's own
    /// default.
    #[must_use]
    pub fn titles(&self) -> Vec<Option<String>> {
        self.recorder.titles.lock().expect("titles lock").clone()
    }

    /// The window title shown now: `None` when nothing set one.
    #[must_use]
    pub fn title(&self) -> Option<String> {
        self.titles().pop().flatten()
    }

    /// Every byte fed so far.
    #[must_use]
    pub fn raw(&self) -> &[u8] {
        &self.raw
    }

    /// The foreground and background of the cell at a screen position, as
    /// debug strings, for style assertions.
    #[must_use]
    pub fn cell_colors(&self, row: usize, column: usize) -> (String, String) {
        let line = Line(i32::try_from(row).expect("row fits i32"));
        let cell = &self.term.grid()[line][Column(column)];
        (format!("{:?}", cell.fg), format!("{:?}", cell.bg))
    }

    fn line(&self, line: Line) -> EmuLine {
        let grid = self.term.grid();
        let columns = grid.columns();
        let row = &grid[line];
        let wrapped = row[Column(columns - 1)].flags.contains(Flags::WRAPLINE);
        let occupied = (0..columns)
            .rev()
            .find(|c| !is_empty(&row[Column(*c)]))
            .map_or(0, |c| c + 1);
        let mut text = String::new();
        for column in 0..occupied {
            let cell = &row[Column(column)];
            if cell
                .flags
                .intersects(Flags::WIDE_CHAR_SPACER | Flags::LEADING_WIDE_CHAR_SPACER)
            {
                continue;
            }
            text.push(cell.c);
            if let Some(extra) = cell.zerowidth() {
                text.extend(extra);
            }
        }
        EmuLine { text, wrapped }
    }
}

/// True for a cell nothing visible was written to.
fn is_empty(cell: &Cell) -> bool {
    (cell.c == ' ' || cell.c == '\t')
        && cell.bg == Color::Named(NamedColor::Background)
        && cell.fg == Color::Named(NamedColor::Foreground)
        && !cell.flags.intersects(
            Flags::INVERSE
                | Flags::ALL_UNDERLINES
                | Flags::STRIKEOUT
                | Flags::WRAPLINE
                | Flags::WIDE_CHAR_SPACER
                | Flags::LEADING_WIDE_CHAR_SPACER,
        )
        && cell.zerowidth().is_none_or(<[char]>::is_empty)
}

/// Finds a space written directly before a line break in raw terminal output.
///
/// Returns the byte offset of the first such space. Escape sequences between
/// the space and the break are skipped, so `"x \x1b[0m\r\n"` is found. This
/// is the byte-level half of the "copy has no trailing spaces" check; the
/// grid cannot see default-styled spaces.
#[must_use]
pub fn trailing_space_before_break(bytes: &[u8]) -> Option<usize> {
    let mut last_printable: Option<(usize, u8)> = None;
    let mut index = 0;
    while index < bytes.len() {
        let byte = bytes[index];
        match byte {
            0x1b => {
                index = skip_escape(bytes, index);
                continue;
            }
            b'\r' | b'\n' => {
                if let Some((offset, b' ')) = last_printable {
                    return Some(offset);
                }
                last_printable = None;
            }
            _ => last_printable = Some((index, byte)),
        }
        index += 1;
    }
    None
}

/// The bytes a client wrote outside its autowrap-off spans.
///
/// The engine writes live rows between "autowrap off" and "autowrap on" and
/// committed rows outside, so this isolates what went into scrollback. Live
/// rows may end in a space by design (an unfinished streaming line); commits
/// may not.
#[must_use]
pub fn outside_autowrap_off(bytes: &[u8]) -> Vec<u8> {
    const OFF: &[u8] = b"\x1b[?7l";
    const ON: &[u8] = b"\x1b[?7h";
    let mut out = Vec::new();
    let mut rest = bytes;
    while let Some(start) = find(rest, OFF) {
        out.extend_from_slice(&rest[..start]);
        rest = &rest[start..];
        match find(rest, ON) {
            Some(end) => rest = &rest[end + ON.len()..],
            None => return out,
        }
    }
    out.extend_from_slice(rest);
    out
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

/// Returns the index just past the escape sequence starting at `start`.
fn skip_escape(bytes: &[u8], start: usize) -> usize {
    let Some(&kind) = bytes.get(start + 1) else {
        return bytes.len();
    };
    match kind {
        // CSI: parameters and intermediates, then one final byte 0x40..=0x7e.
        b'[' => {
            let mut index = start + 2;
            while index < bytes.len() && !(0x40..=0x7e).contains(&bytes[index]) {
                index += 1;
            }
            (index + 1).min(bytes.len())
        }
        // OSC: ends at BEL or ESC backslash.
        b']' => {
            let mut index = start + 2;
            while index < bytes.len() {
                if bytes[index] == 0x07 {
                    return index + 1;
                }
                if bytes[index] == 0x1b && bytes.get(index + 1) == Some(&b'\\') {
                    return index + 2;
                }
                index += 1;
            }
            bytes.len()
        }
        _ => (start + 2).min(bytes.len()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wrapped_rows_copy_as_one_line_and_hard_rows_do_not() {
        let mut emu = Emu::new(5, 4);
        emu.feed(b"abcdefg\r\nxy");
        let lines = emu.lines();
        assert_eq!(
            lines[0],
            EmuLine {
                text: "abcde".into(),
                wrapped: true
            }
        );
        assert_eq!(
            lines[1],
            EmuLine {
                text: "fg".into(),
                wrapped: false
            }
        );
        assert_eq!(emu.copy_text(), "abcdefg\nxy");
    }

    #[test]
    fn scrollback_keeps_rows_that_left_the_screen() {
        let mut emu = Emu::new(10, 2);
        emu.feed(b"one\r\ntwo\r\nthree");
        assert_eq!(emu.history_len(), 1);
        assert_eq!(emu.screen_text(), ["two", "three"]);
        assert_eq!(emu.all_text(), ["one", "two", "three"]);
    }

    #[test]
    fn clear_scrollback_sequence_empties_the_history() {
        let mut emu = Emu::new(10, 2);
        emu.feed(b"one\r\ntwo\r\nthree");
        assert_eq!(emu.history_len(), 1);
        emu.feed(b"\x1b[H\x1b[2J\x1b[3J");
        assert_eq!(emu.history_len(), 0);
        assert!(emu.all_text().is_empty());
    }

    #[test]
    fn resize_reflows_wrapped_rows() {
        let mut emu = Emu::new(4, 4);
        emu.feed(b"abcdefgh");
        assert_eq!(emu.screen_text()[..2], ["abcd", "efgh"]);
        emu.resize(8, 4);
        assert_eq!(emu.screen_text()[0], "abcdefgh");
    }

    #[test]
    fn replies_record_cursor_position_queries() {
        let mut emu = Emu::new(10, 3);
        emu.feed(b"ab");
        assert!(emu.replies().is_empty());
        emu.feed(b"\x1b[6n");
        assert_eq!(emu.replies(), ["\x1b[1;3R"]);
    }

    #[test]
    fn modes_follow_the_private_mode_sequences() {
        let mut emu = Emu::new(10, 3);
        assert!(emu.autowrap() && emu.cursor_visible() && !emu.alt_screen());
        emu.feed(b"\x1b[?7l\x1b[?25l\x1b[?1049h\x1b[?2004h\x1b[?1000h");
        assert!(!emu.autowrap() && !emu.cursor_visible() && emu.alt_screen());
        assert!(emu.bracketed_paste() && emu.mouse_reporting());
    }

    #[test]
    fn wide_cells_are_one_character_in_the_text() {
        let mut emu = Emu::new(6, 2);
        emu.feed("a日本".as_bytes());
        assert_eq!(emu.screen_text()[0], "a日本");
        assert_eq!(emu.cursor(), (0, 5));
    }

    #[test]
    fn outside_autowrap_off_drops_exactly_the_live_spans() {
        let stream = b"commit one\r\n\x1b[?7llive \r\n\x1b[?7hcommit two\x1b[?7lmore live";
        assert_eq!(outside_autowrap_off(stream), b"commit one\r\ncommit two");
        assert_eq!(outside_autowrap_off(b"nothing live"), b"nothing live");
    }

    #[test]
    fn trailing_space_scan_sees_through_escape_sequences() {
        assert_eq!(trailing_space_before_break(b"ok\r\nfine\x1b[0m\r\n"), None);
        assert_eq!(trailing_space_before_break(b"ok \r\n"), Some(2));
        assert_eq!(
            trailing_space_before_break(b"ok \x1b[0m\x1b[K\r\n"),
            Some(2)
        );
        assert_eq!(trailing_space_before_break(b"a b\r\n"), None);
        assert_eq!(
            trailing_space_before_break(b"\x1b]8;;http://x y\x07link\x1b]8;;\x07\r\n"),
            None
        );
    }
}
