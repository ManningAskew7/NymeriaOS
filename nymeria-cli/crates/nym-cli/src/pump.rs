//! When to paint: the pacing between the app's state and the terminal.
//!
//! One frame is in flight at a time. The next is built only after the
//! writer reports the previous one, so a stalled terminal delays frames and
//! never queues them. While the window is changing size nothing is painted;
//! once it has held still, the engine is told the new size and the app
//! either repaints its live region or replays the transcript, by policy.
//!
//! The session loop owns the terminal and the engine; this owns the
//! bookkeeping, so the scripted demo and the real views pace themselves the
//! same way.

use std::time::Duration;

use nym_term::caps::switch;
use nym_term::engine::{Engine, ResizeAction, ResizePolicy, Size, resize_action};
use tokio::time::Instant;

/// How long the window must hold still before a resize is acted on.
const RESIZE_DEBOUNCE: Duration = Duration::from_millis(120);
/// A resize that arrives at least this long after the last frame was written
/// finds a terminal that has certainly drawn that frame. Sooner than that
/// (while a reply streams, say) the frame may still have been on its way.
const SETTLE: Duration = Duration::from_millis(200);

/// What a change of window size does, as the variable `name` says (`keep`,
/// `replay`, `smart`), else smart.
pub fn resize_policy(env: impl Fn(&str) -> Option<String>, name: &str) -> ResizePolicy {
    match switch(env, name).as_deref() {
        Some("keep") => ResizePolicy::Keep,
        Some("replay") => ResizePolicy::Replay,
        _ => ResizePolicy::Smart,
    }
}

/// What the loop should write now.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Paint {
    Nothing,
    /// New commits and the live region.
    Frame,
    /// The whole transcript again, then the live region.
    Replay,
}

/// A window size change that is waiting for the window to hold still.
#[derive(Clone, Copy, Debug)]
struct PendingResize {
    size: Size,
    at: Instant,
    /// The smallest width seen since the last frame.
    narrowest: u16,
    /// The terminal had certainly drawn the last frame before it resized.
    settled: bool,
}

#[derive(Debug)]
pub struct Pump {
    policy: ResizePolicy,
    in_flight: bool,
    dirty: bool,
    redraw: bool,
    last_written: Instant,
    resizing: Option<PendingResize>,
}

impl Pump {
    /// The caller has just handed the first frame to the writer.
    pub fn after_first_frame(policy: ResizePolicy) -> Self {
        Self {
            policy,
            in_flight: true,
            dirty: false,
            redraw: false,
            last_written: Instant::now(),
            resizing: None,
        }
    }

    /// Something visible changed: paint a frame when possible.
    pub const fn changed(&mut self) {
        self.dirty = true;
    }

    /// The user asked for the transcript to be printed again.
    pub const fn redraw(&mut self) {
        self.redraw = true;
    }

    /// No frame is in flight: the terminal can be handed to another
    /// program.
    pub const fn idle(&self) -> bool {
        !self.in_flight
    }

    /// The caller handed a frame to the writer itself (the first one after
    /// another program had the terminal).
    pub const fn sent(&mut self) {
        self.in_flight = true;
        self.dirty = false;
    }

    /// The writer finished the frame in flight.
    pub fn written(&mut self) {
        self.in_flight = false;
        self.last_written = Instant::now();
    }

    /// The window changed size. Painting stops until it holds still.
    pub fn resized(&mut self, new: Size) {
        let at = Instant::now() + RESIZE_DEBOUNCE;
        self.resizing = Some(match self.resizing.take() {
            Some(pending) => PendingResize {
                size: new,
                at,
                narrowest: pending.narrowest.min(new.columns),
                settled: pending.settled,
            },
            None => PendingResize {
                size: new,
                at,
                narrowest: new.columns,
                settled: !self.in_flight && self.last_written.elapsed() >= SETTLE,
            },
        });
    }

    /// When to call [`settle_resize`](Self::settle_resize): once the window
    /// has held still and no frame is in flight. `None` when there is
    /// nothing to wait for.
    pub fn resize_due(&self) -> Option<Instant> {
        match &self.resizing {
            Some(pending) if !self.in_flight => Some(pending.at),
            _ => None,
        }
    }

    /// Tells the engine the size the window settled on, and decides between
    /// a repaint of the live region and a replay.
    pub fn settle_resize(&mut self, engine: &mut Engine) {
        let Some(pending) = self.resizing.take() else {
            return;
        };
        let action = resize_action(
            self.policy,
            engine.size(),
            pending.size,
            pending.narrowest,
            engine.live_height(),
            engine.info().clears_scrollback,
        );
        engine.resize(pending.size, pending.settled);
        self.redraw |= action == ResizeAction::Replay;
        self.dirty = true;
    }

    /// What to write now. A frame or replay handed out is in flight until
    /// [`written`](Self::written). Nothing is painted while a frame is in
    /// flight or the window is still changing size; what was asked for
    /// meanwhile is served after.
    pub fn next(&mut self) -> Paint {
        if self.in_flight || self.resizing.is_some() {
            return Paint::Nothing;
        }
        let paint = if self.redraw {
            Paint::Replay
        } else if self.dirty {
            Paint::Frame
        } else {
            return Paint::Nothing;
        };
        self.in_flight = true;
        self.redraw = false;
        self.dirty = false;
        paint
    }

    /// Before leaving: if the window changed size and the engine has not
    /// heard yet, tell it now, so the erase of the live region starts from
    /// the cautious estimate and not from a stale one.
    pub fn leave(self, engine: &mut Engine) {
        if let Some(pending) = self.resizing {
            engine.resize(pending.size, false);
        }
    }
}

#[cfg(test)]
mod tests {
    use nym_core::row::Row;
    use nym_term::caps::TerminalInfo;

    use super::*;

    fn size(columns: u16, rows: u16) -> Size {
        Size { columns, rows }
    }

    /// An engine that has painted one live row at 80 by 24.
    fn engine() -> Engine {
        let mut engine = Engine::new(TerminalInfo::modern(), size(80, 24));
        let _ = engine.frame(&[], &[Row::plain("status")], None);
        engine
    }

    /// A pump whose first frame has been written.
    fn idle(policy: ResizePolicy) -> Pump {
        let mut pump = Pump::after_first_frame(policy);
        pump.written();
        pump
    }

    #[test]
    fn the_resize_policy_is_named_in_any_case_and_anything_else_is_smart() {
        let policy = |value: Option<&str>| {
            resize_policy(
                |name| value.filter(|_| name == "NYM_RESIZE").map(str::to_owned),
                "NYM_RESIZE",
            )
        };
        for (value, says) in [
            ("keep", ResizePolicy::Keep),
            (" Keep", ResizePolicy::Keep),
            ("REPLAY\n", ResizePolicy::Replay),
            ("Smart", ResizePolicy::Smart),
            ("always", ResizePolicy::Smart),
            ("", ResizePolicy::Smart),
        ] {
            assert_eq!(policy(Some(value)), says, "{value:?}");
        }
        assert_eq!(policy(None), ResizePolicy::Smart);
    }

    #[test]
    fn one_frame_is_in_flight_at_a_time() {
        let mut pump = Pump::after_first_frame(ResizePolicy::Keep);
        pump.changed();
        assert_eq!(pump.next(), Paint::Nothing, "the first frame is still out");
        pump.written();
        assert_eq!(pump.next(), Paint::Frame);
        pump.changed();
        assert_eq!(pump.next(), Paint::Nothing, "that frame is out now");
        pump.written();
        assert_eq!(
            pump.next(),
            Paint::Frame,
            "what changed meanwhile is served"
        );
        pump.written();
        assert_eq!(pump.next(), Paint::Nothing, "nothing changed");
    }

    #[test]
    fn a_frame_the_caller_sent_itself_is_in_flight_until_written() {
        let mut pump = idle(ResizePolicy::Keep);
        assert!(pump.idle());
        pump.changed();
        pump.sent();
        assert!(!pump.idle());
        assert_eq!(pump.next(), Paint::Nothing, "that frame is still out");
        pump.written();
        assert!(pump.idle());
        assert_eq!(
            pump.next(),
            Paint::Nothing,
            "and it showed what had changed"
        );
    }

    #[test]
    fn a_replay_asked_for_before_the_caller_sent_a_frame_itself_is_still_served() {
        // `/redraw`, then the editor: the frame written after the editor is
        // not the replay that was asked for.
        let mut pump = idle(ResizePolicy::Keep);
        pump.redraw();
        pump.sent();
        pump.written();
        assert_eq!(pump.next(), Paint::Replay);
    }

    #[test]
    fn a_redraw_wins_over_a_frame_and_is_served_once() {
        let mut pump = idle(ResizePolicy::Keep);
        pump.changed();
        pump.redraw();
        assert_eq!(pump.next(), Paint::Replay);
        pump.written();
        assert_eq!(pump.next(), Paint::Nothing);
    }

    #[test]
    fn nothing_is_painted_while_the_window_is_changing_size() {
        let mut engine = engine();
        let mut pump = idle(ResizePolicy::Keep);
        pump.resized(size(70, 24));
        pump.changed();
        assert_eq!(pump.next(), Paint::Nothing);
        let due = pump.resize_due().expect("a resize is waiting");
        let now = Instant::now();
        assert!(due > now && due <= now + RESIZE_DEBOUNCE, "{:?}", due - now);

        // Another change of size pushes the moment out.
        std::thread::sleep(Duration::from_millis(20));
        pump.resized(size(60, 20));
        assert!(pump.resize_due().expect("still waiting") >= due + Duration::from_millis(20));
        assert_eq!(pump.next(), Paint::Nothing);
        assert_eq!(
            engine.size(),
            size(80, 24),
            "the engine has not been told yet"
        );

        pump.settle_resize(&mut engine);
        assert_eq!(engine.size(), size(60, 20));
        assert_eq!(pump.resize_due(), None);
        // Under the keep policy the live region is repainted, nothing more.
        assert_eq!(pump.next(), Paint::Frame);
    }

    #[test]
    fn a_resize_is_not_settled_under_a_frame_in_flight() {
        let mut pump = idle(ResizePolicy::Keep);
        pump.changed();
        assert_eq!(pump.next(), Paint::Frame);
        pump.resized(size(70, 24));
        assert_eq!(pump.resize_due(), None, "the frame in flight comes first");
        pump.written();
        assert!(pump.resize_due().is_some());
    }

    #[test]
    fn the_replay_policy_replays_after_a_width_change_and_also_after_a_bounce() {
        let mut engine = engine();
        let mut pump = idle(ResizePolicy::Replay);
        pump.resized(size(100, 24));
        pump.settle_resize(&mut engine);
        assert_eq!(pump.next(), Paint::Replay);
        pump.written();

        // Narrower for a moment, then back: the terminal re-wrapped meanwhile.
        pump.resized(size(60, 24));
        pump.resized(size(100, 24));
        pump.settle_resize(&mut engine);
        assert_eq!(pump.next(), Paint::Replay);
        pump.written();

        // The same size again changes nothing worth a replay.
        pump.resized(size(100, 24));
        pump.settle_resize(&mut engine);
        assert_eq!(pump.next(), Paint::Frame);
    }

    #[test]
    fn leaving_mid_resize_tells_the_engine_the_last_size() {
        let mut engine = engine();
        let mut pump = idle(ResizePolicy::Keep);
        pump.resized(size(50, 10));
        pump.leave(&mut engine);
        assert_eq!(engine.size(), size(50, 10));

        let mut untouched = self::engine();
        idle(ResizePolicy::Keep).leave(&mut untouched);
        assert_eq!(untouched.size(), size(80, 24));
    }
}
