//! The frame engine: commits rows to scrollback and repaints the live region.
//!
//! # Screen model
//!
//! ```text
//!   committed rows     printed once, owned by the terminal from then on
//!   --------------------------------------------------------------
//!   live region        owned by the client, repainted in place
//!     filler           blank rows left behind when the region shrank
//!     live rows        tail, status bar, composer, panels
//! ```
//!
//! The live region sits directly under the last committed row. The engine
//! remembers two things about the terminal: the live rows it last wrote, and
//! which of them the cursor is on. Every frame starts by moving up from the
//! cursor to the top of the region, so no absolute position is ever needed
//! and the terminal is never asked where the cursor is.
//!
//! When the region shrinks (a panel closes), the freed rows become filler:
//! blank rows above the footer, which stays where it is. Later commits use
//! the filler up before anything scrolls.
//!
//! # Why the byte order matters
//!
//! * Committed rows are written with autowrap on, live rows with it off.
//!   Autowrap is back on before the frame ends, so a client that is killed
//!   between frames leaves the shell with wrapping enabled.
//! * A live row is erased before its text is written, never after: after a
//!   row that exactly fills the width, terminals disagree on what
//!   erase-to-end-of-line does.
//! * A region that grows is extended with line feeds, never cursor-down:
//!   cursor-down stops at the bottom row without scrolling.
//! * Each row is encoded to end in the default style, so no line break or
//!   erase ever carries a background color.
//!
//! The height of committed rows is never tracked. If the terminal wraps a
//! committed row differently than the client expected (a width disagreement
//! on some emoji, say), the live region simply ends up one row lower; the
//! offset inside the region is unaffected.
//!
//! # Narrowing
//!
//! With a fixed window size the tracked offset is exact. A narrowing window
//! is the one case where it cannot be: a terminal that re-wraps turns each
//! live row wider than the new width into several rows, and the client can
//! know neither the terminal's idea of a row's width nor whether its last
//! frame was drawn before or after the terminal narrowed. So after a
//! narrowing the offset is a lower bound, never a guess that could be too
//! high: too low leaves a stale footer row behind, too high would erase
//! committed text. See [`Engine::resize`].

use std::fmt::Write as _;

use nym_core::row::Row;

use crate::caps::{Reflow, TerminalInfo};
use crate::encode::{SGR_RESET, encode_row};
use crate::modes::{
    AUTOWRAP_OFF, AUTOWRAP_ON, CURSOR_HIDE, CURSOR_SHOW, ERASE_DOWN, ERASE_LINE_RIGHT, SYNC_BEGIN,
    SYNC_END,
};

/// Terminal size in cells.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Size {
    pub columns: u16,
    pub rows: u16,
}

/// Where the text cursor goes, relative to the live rows passed to a frame.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Caret {
    pub row: usize,
    pub column: usize,
}

/// Bytes for the terminal, and where they leave the cursor.
///
/// The two travel together because the exit paths (a panic, a signal) erase
/// the live region without the engine at hand: they need to know how far the
/// cursor is below the region's top as of the last bytes actually written.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Frame {
    pub bytes: Vec<u8>,
    /// Rows between the cursor and the top of the live region once `bytes`
    /// are written.
    pub cursor_row: usize,
}

/// What to do with the transcript when the window changes size.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ResizePolicy {
    /// Never reprint. Repaint the live region only; after a narrowing this
    /// can leave stale footer rows behind but never erases committed text.
    Keep,
    /// Reprint the transcript at the new width whenever the width changes.
    Replay,
    /// Repaint the live region when widening, reprint when narrowing.
    Smart,
}

/// The engine's answer to "the window changed size, now what".
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ResizeAction {
    /// Call [`Engine::resize`] and paint a frame.
    RepaintLive,
    /// Call [`Engine::resize`], then [`Engine::replay`] with the whole
    /// transcript.
    Replay,
}

/// Decides between repainting the live region and replaying the transcript,
/// once the window has stopped changing.
///
/// `narrowest` is the smallest width seen since `old`, the size of the last
/// frame. A window dragged narrower and back ends at its old width, but the
/// terminal re-wrapped in between, so it counts as a narrowing.
///
/// `live_rows` is the height of the live region before the resize. A window
/// that became too short to hold it has pushed part of it into scrollback,
/// which only a replay can clean up.
///
/// `clears_scrollback` is the terminal capability of that name. Where it is
/// false a replay cannot remove what is already in scrollback and would show
/// the transcript twice, so the smart policy does not replay there. The
/// explicit replay policy still does: the user asked for it.
#[must_use]
pub fn resize_action(
    policy: ResizePolicy,
    old: Size,
    new: Size,
    narrowest: u16,
    live_rows: usize,
    clears_scrollback: bool,
) -> ResizeAction {
    let narrower = new.columns.min(narrowest) < old.columns;
    let width_changed = new.columns != old.columns || narrower;
    let too_short = usize::from(new.rows) <= live_rows;
    let replay = match policy {
        ResizePolicy::Keep => false,
        ResizePolicy::Replay => width_changed || too_short,
        ResizePolicy::Smart => clears_scrollback && (narrower || too_short),
    };
    if replay {
        ResizeAction::Replay
    } else {
        ResizeAction::RepaintLive
    }
}

/// Turns commits and live rows into the bytes of a frame.
#[derive(Clone, Debug)]
pub struct Engine {
    info: TerminalInfo,
    size: Size,
    /// The encoded live rows as last written, filler rows included (empty).
    painted: Vec<String>,
    /// For each painted row, a lower bound on the columns it occupies.
    extents: Vec<usize>,
    /// The width the painted rows were written at.
    painted_columns: usize,
    /// Index into `painted` of the row the cursor is on.
    cursor_row: usize,
    /// The cursor's column when the rows were painted.
    cursor_column: usize,
    /// Whether the cursor was left showing. `None` when not known: nothing
    /// is painted.
    cursor_shown: Option<bool>,
    /// The window changed size since the rows were painted, so the next
    /// frame rewrites the whole region.
    resized: bool,
    /// The row estimate after a narrowing may count re-wrapped rows. False
    /// once any resize arrived while a frame might still have been in flight.
    reflow_trusted: bool,
}

impl Engine {
    /// An engine whose live region starts at the cursor's current line. The
    /// cursor must be in the first column; write [`fresh_line`] first when
    /// that is not certain.
    #[must_use]
    pub fn new(info: TerminalInfo, size: Size) -> Self {
        Self {
            info,
            size,
            painted: Vec::new(),
            extents: Vec::new(),
            painted_columns: usize::from(size.columns).max(1),
            cursor_row: 0,
            cursor_column: 0,
            cursor_shown: None,
            resized: false,
            reflow_trusted: true,
        }
    }

    #[must_use]
    pub const fn size(&self) -> Size {
        self.size
    }

    #[must_use]
    pub const fn info(&self) -> &TerminalInfo {
        &self.info
    }

    /// Rows the live region is taken to occupy on screen right now, filler
    /// included.
    #[must_use]
    pub fn live_height(&self) -> usize {
        self.region_rows().1
    }

    /// The most live rows a frame can show: one less than the screen height,
    /// so the top of the region can never leave the screen.
    #[must_use]
    pub fn live_capacity(&self) -> usize {
        usize::from(self.size.rows).saturating_sub(1).max(1)
    }

    /// Builds one frame: `commits` are appended to scrollback, `live` replaces
    /// the live region, the cursor goes to `caret` (hidden when `None`).
    ///
    /// The frame must reach the terminal in one write, and nothing else may
    /// write to the terminal between frames. One that would change nothing on
    /// screen has no bytes: a terminal that paces its drawing (the Windows
    /// console, 16 ms) would show the next one that much later.
    ///
    /// A run of soft-wrapped commit rows must end inside the same call (if it
    /// does not, the last row gets a hard break anyway, because the live
    /// region has to start on its own line). Live rows beyond
    /// [`Self::live_capacity`] are dropped from the top; the layout above the
    /// engine is expected to make a better choice first.
    #[must_use]
    pub fn frame(&mut self, commits: &[Row], live: &[Row], caret: Option<Caret>) -> Frame {
        let mut out = String::new();
        self.write_frame(&mut out, commits, live, caret);
        if self.info.synchronized_output && !out.is_empty() {
            out.insert_str(0, SYNC_BEGIN);
            out.push_str(SYNC_END);
        }
        self.finish(out)
    }

    /// Clears the screen (and the scrollback, where the terminal honors that)
    /// and prints `transcript` followed by the live region, as one frame.
    ///
    /// This is the reprint behind `/redraw`, thread switches and a narrowing
    /// resize. It deletes scrollback from before the session.
    #[must_use]
    pub fn replay(&mut self, transcript: &[Row], live: &[Row], caret: Option<Caret>) -> Frame {
        let mut out = String::new();
        if self.info.synchronized_output {
            out.push_str(SYNC_BEGIN);
        }
        out.push_str(SGR_RESET);
        // Home, clear the screen, then the scrollback: some terminals push
        // the cleared screen into scrollback, so the scrollback goes last.
        out.push_str("\x1b[H\x1b[2J");
        if self.info.clears_scrollback {
            out.push_str("\x1b[3J");
        }
        self.forget_region();
        self.write_frame(&mut out, transcript, live, caret);
        if self.info.synchronized_output {
            out.push_str(SYNC_END);
        }
        self.finish(out)
    }

    /// Records a new terminal size. The next frame rewrites the whole live
    /// region. May be called any number of times before that frame.
    ///
    /// After a widening or a height change the tracked offset stays exact:
    /// live rows are separate lines, so they do not re-join, and the cursor
    /// moves with its line.
    ///
    /// After a narrowing the offset becomes a lower bound (see the module
    /// documentation). How tight it is depends on `settled`: pass true only
    /// when the terminal had certainly drawn the last frame before it
    /// changed size, which in practice means no frame was written for a
    /// moment before the first resize event. Then rows wider than the new
    /// width are counted as the several rows a re-wrapping terminal makes of
    /// them, and for plain text the bound is exact. With `settled` false, or
    /// on a terminal not known to re-wrap, every live row is counted as one
    /// row: that is what a frame drawn after the narrowing looks like, and
    /// anything else leaves stale footer rows above the region for
    /// `/redraw` to clean up.
    pub fn resize(&mut self, new: Size, settled: bool) {
        self.size = new;
        self.resized = true;
        self.reflow_trusted &= settled;
    }

    /// Erases the live region and leaves the cursor at its top, in the first
    /// column. Used before handing the terminal to another program and on
    /// exit, so that no footer rows are left behind in scrollback.
    #[must_use]
    pub fn erase_live(&mut self) -> Frame {
        let mut out = String::new();
        out.push_str(SGR_RESET);
        out.push('\r');
        move_up(&mut out, self.region_rows().0);
        out.push_str(ERASE_DOWN);
        self.forget_region();
        self.finish(out)
    }

    /// Call after another program has used the terminal: the region starts
    /// fresh wherever the cursor now is. Write [`fresh_line`] before the next
    /// frame, since the program may have left the cursor mid-line.
    pub fn resume_after_handoff(&mut self) {
        self.forget_region();
    }

    fn finish(&self, out: String) -> Frame {
        Frame {
            bytes: out.into_bytes(),
            cursor_row: self.region_rows().0,
        }
    }

    fn forget_region(&mut self) {
        self.painted.clear();
        self.extents.clear();
        self.painted_columns = usize::from(self.size.columns).max(1);
        self.cursor_row = 0;
        self.cursor_column = 0;
        self.cursor_shown = None;
        self.resized = false;
        self.reflow_trusted = true;
    }

    /// `(rows from the region's top to the cursor, rows in the region)` as
    /// the terminal shows them at the current width.
    ///
    /// At the width the rows were painted at, or wider, each painted row is
    /// one row. Narrower, each is counted as the fewest rows the terminal can
    /// have made of it, so the first number is never too high.
    fn region_rows(&self) -> (usize, usize) {
        let columns = usize::from(self.size.columns).max(1);
        let rewrapped = columns < self.painted_columns
            && self.reflow_trusted
            && self.info.reflow == Reflow::Rewraps;
        if !rewrapped {
            return (self.cursor_row, self.painted.len());
        }
        let rows_of = |extent: usize| extent.div_ceil(columns).max(1);
        let above: usize = self.extents[..self.cursor_row]
            .iter()
            .map(|e| rows_of(*e))
            .sum();
        // The cursor sits on one of its own line's rows: the one its column
        // falls in, and never beyond the line's last row.
        let own = self.extents.get(self.cursor_row).map_or(1, |e| rows_of(*e));
        let within = (self.cursor_column / columns).min(own - 1);
        let total: usize = self.extents.iter().map(|e| rows_of(*e)).sum();
        (above + within, total)
    }

    fn write_frame(
        &mut self,
        out: &mut String,
        commits: &[Row],
        live: &[Row],
        caret: Option<Caret>,
    ) {
        let columns = usize::from(self.size.columns).max(1);
        let capacity = self.live_capacity();

        let dropped = live.len().saturating_sub(capacity);
        let live = &live[dropped..];
        let caret = caret.and_then(|caret| {
            Some(Caret {
                row: caret.row.checked_sub(dropped)?,
                column: caret.column,
            })
        });

        let (up, old_height) = self.region_rows();
        // After a resize nothing painted can be reused: the rows may have
        // been re-wrapped, and their count on screen is an estimate.
        let rewrite = !commits.is_empty() || self.resized;

        // Filler keeps the footer's bottom edge in place when the region
        // would otherwise shrink. Commits use the filler up first.
        let filler = old_height
            .saturating_sub(commits.len() + live.len())
            .min(capacity - live.len());
        let mut next = vec![String::new(); filler];
        let mut extents = vec![0; filler];
        for row in live {
            let encoded = encode_row(row, Some(columns), &self.info);
            next.push(encoded.text);
            extents.push(encoded.extent);
        }

        let last = next.len().saturating_sub(1);
        let target = caret.map_or(last, |caret| (filler + caret.row).min(last));
        let column = caret.map_or(0, |caret| caret.column.min(columns - 1));
        if !rewrite
            && self.painted == next
            && (self.cursor_row, self.cursor_column) == (target, column)
            && self.cursor_shown == Some(caret.is_some())
        {
            return;
        }

        out.push_str(CURSOR_HIDE);
        out.push_str(SGR_RESET);
        out.push('\r');
        move_up(out, up);

        // `at` is the row of `next` the cursor is on.
        let mut at;
        if rewrite {
            out.push_str(ERASE_DOWN);
            for (index, row) in commits.iter().enumerate() {
                out.push_str(&encode_row(row, None, &self.info).text);
                // A soft-wrapped row is followed directly by its continuation
                // and the terminal does the wrapping. The last commit always
                // gets its break, whatever it claims: the live region must
                // start on its own line.
                if !row.soft_wrap || index + 1 == commits.len() {
                    out.push_str("\r\n");
                }
            }
            out.push_str(AUTOWRAP_OFF);
            for (index, row) in next.iter().enumerate() {
                if index > 0 {
                    out.push_str("\r\n");
                }
                out.push_str(row);
            }
            at = next.len().saturating_sub(1);
        } else {
            out.push_str(AUTOWRAP_OFF);
            at = 0;
            let shared = old_height.min(next.len());
            for index in 0..shared {
                if self.painted[index] != next[index] {
                    move_down(out, index - at);
                    at = index;
                    out.push('\r');
                    out.push_str(ERASE_LINE_RIGHT);
                    out.push_str(&next[index]);
                }
            }
            if next.len() > old_height {
                for (index, row) in next.iter().enumerate().skip(old_height) {
                    if index > 0 {
                        move_down(out, index - 1 - at);
                        out.push_str("\r\n");
                    } else {
                        out.push('\r');
                    }
                    at = index;
                    out.push_str(ERASE_LINE_RIGHT);
                    out.push_str(row);
                }
            } else if next.len() < old_height {
                move_down(out, next.len() - at);
                at = next.len();
                out.push('\r');
                out.push_str(ERASE_DOWN);
            }
        }

        if target < at {
            move_up(out, at - target);
        } else {
            move_down(out, target - at);
        }
        out.push('\r');
        if column > 0 {
            let _ = write!(out, "\x1b[{column}C");
        }
        out.push_str(AUTOWRAP_ON);
        if caret.is_some() {
            out.push_str(CURSOR_SHOW);
        }

        self.painted = next;
        self.extents = extents;
        self.painted_columns = columns;
        self.cursor_row = target;
        self.cursor_column = column;
        self.cursor_shown = Some(caret.is_some());
        self.resized = false;
        self.reflow_trusted = true;
    }
}

fn move_up(out: &mut String, count: usize) {
    if count > 0 {
        let _ = write!(out, "\x1b[{count}A");
    }
}

fn move_down(out: &mut String, count: usize) {
    if count > 0 {
        let _ = write!(out, "\x1b[{count}B");
    }
}

/// Bytes that put the cursor in the first column of an empty line without
/// asking the terminal where it is: on a fresh line they change nothing, and
/// after a partial line they move to the next line.
///
/// A full width of spaces is written. From the first column they fill the
/// line and leave the cursor waiting at the margin, so the carriage return
/// lands on the same line; from anywhere else they wrap, and it lands on the
/// next. The erase removes the spaces again. This is the trick shells use to
/// mark output that did not end with a line break.
///
/// The price, paid only when there was a partial line: the terminal records
/// that line as wrapping into the next one, so copying returns the partial
/// line and the client's first row as one line, and a terminal that re-wraps
/// may pull that first row up when the window widens.
#[must_use]
pub fn fresh_line(columns: u16) -> Vec<u8> {
    let mut out = String::new();
    out.push_str(SGR_RESET);
    out.push_str(AUTOWRAP_ON);
    out.extend(std::iter::repeat_n(' ', usize::from(columns)));
    out.push('\r');
    out.push_str(ERASE_LINE_RIGHT);
    out.into_bytes()
}

#[cfg(test)]
mod tests {
    use super::*;

    const fn size(columns: u16, rows: u16) -> Size {
        Size { columns, rows }
    }

    #[test]
    fn smart_policy_replays_only_when_narrowing_or_too_short() {
        let old = size(80, 24);
        let action = |new: Size| resize_action(ResizePolicy::Smart, old, new, new.columns, 6, true);
        assert_eq!(action(size(100, 24)), ResizeAction::RepaintLive);
        assert_eq!(action(size(80, 40)), ResizeAction::RepaintLive);
        assert_eq!(action(size(80, 10)), ResizeAction::RepaintLive);
        assert_eq!(action(size(79, 24)), ResizeAction::Replay);
        assert_eq!(
            action(size(80, 6)),
            ResizeAction::Replay,
            "the region no longer fits"
        );
    }

    #[test]
    fn a_window_dragged_narrower_and_back_counts_as_a_narrowing() {
        let old = size(80, 24);
        let back = |policy| resize_action(policy, old, old, 60, 6, true);
        assert_eq!(back(ResizePolicy::Smart), ResizeAction::Replay);
        assert_eq!(back(ResizePolicy::Replay), ResizeAction::Replay);
        assert_eq!(back(ResizePolicy::Keep), ResizeAction::RepaintLive);
        assert_eq!(
            resize_action(ResizePolicy::Smart, old, size(100, 24), 60, 6, true),
            ResizeAction::Replay,
            "narrower, then wider than before"
        );
    }

    #[test]
    fn smart_policy_never_replays_where_scrollback_cannot_be_cleared() {
        let old = size(80, 24);
        let action = |policy, new: Size| resize_action(policy, old, new, new.columns, 6, false);
        assert_eq!(
            action(ResizePolicy::Smart, size(40, 24)),
            ResizeAction::RepaintLive,
            "a replay there would show the transcript twice"
        );
        assert_eq!(
            action(ResizePolicy::Smart, size(80, 5)),
            ResizeAction::RepaintLive
        );
        assert_eq!(
            action(ResizePolicy::Replay, size(40, 24)),
            ResizeAction::Replay,
            "an explicit choice is honored"
        );
    }

    #[test]
    fn keep_never_replays_and_replay_does_on_any_width_change() {
        let old = size(80, 24);
        let action = |policy, new: Size| resize_action(policy, old, new, new.columns, 6, true);
        assert_eq!(
            action(ResizePolicy::Keep, size(40, 5)),
            ResizeAction::RepaintLive
        );
        assert_eq!(
            action(ResizePolicy::Replay, size(81, 24)),
            ResizeAction::Replay
        );
        assert_eq!(
            action(ResizePolicy::Replay, size(79, 24)),
            ResizeAction::Replay
        );
        assert_eq!(
            action(ResizePolicy::Replay, size(80, 30)),
            ResizeAction::RepaintLive,
            "a height change alone re-wraps nothing"
        );
    }
}
