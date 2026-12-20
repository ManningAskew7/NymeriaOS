//! The turn protocol of one message, as pure decisions: which payloads of
//! its `POST /chat` stream reach the reducer ([`TurnStream`]), what the end
//! of that stream means ([`Ending`]), and how a lost stream is rejoined
//! ([`Rejoin`]).
//!
//! The port of the Python client's `transport/api.py::_stream_request` and
//! `_recover_interrupted_turn` (inventory-protocol-state.md 3.2 to 3.4).
//! Nothing here performs I/O or reads a clock: the driver (`nym-cli`
//! `turn_io.rs`) makes the requests and waits, and is told here what to do
//! next. A terminal cannot unprint what it showed, so a rejoin replays only
//! what comes after the last payload shown, never the turn from its start.

use std::time::Duration;

use serde_json::Value;

use crate::event::{self, Event, JsonMap, Parsed};

/// What the error a stream ends with says when the server could no longer
/// replay part of the turn (`turn_replay_gap`).
pub const TURN_REPLAY_GAP_MESSAGE: &str = "The live stream lost part of this reply. The turn may still be running; \
                                           check its thread history for the result.";

/// What the error says when re-attaching to a dropped turn failed.
pub const TURN_LOST_MESSAGE: &str = "Lost connection while this reply was streaming and could not rejoin it. The \
                                     turn may still finish on the server; its result is saved to the thread history.";

/// What the error says when the stream was lost before the server named
/// the turn it started for the message (deviation D67).
pub const TURN_UNCONFIRMED_MESSAGE: &str = "The connection dropped before the backend named the turn it started for this \
                                            message, so the reply cannot be followed here. The backend took the \
                                            message: check the thread's history for the reply before sending it again.";

/// Status checks in a row, without the turn's events flowing, before a lost
/// turn is given up.
pub const REJOIN_ATTEMPTS: u32 = 20;
/// The wait after the n-th check in a row that found nothing to rejoin is n
/// times this...
const REJOIN_DELAY_STEP: Duration = Duration::from_secs(2);
/// ...but never longer than this.
const REJOIN_DELAY_MAX: Duration = Duration::from_secs(15);

/// How the HTTP body ended.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StreamEnd {
    /// The server closed the stream.
    Clean,
    /// The connection failed mid-stream (read error, reset, idle timeout).
    Dropped,
}

/// What to do once the body has ended.
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // One per request, returned and consumed at once.
pub enum Ending {
    /// Nothing: the turn ended on the wire, was queued, or never held one.
    Finished,
    /// A dispatched turn ran on another thread, whose buffer the origin
    /// thread cannot re-attach to: reduce this local `done`.
    LocalDone(Parsed),
    /// The turn may still be running: rejoin it ([`Rejoin::begin`] with
    /// these). `turn_id` is `None` when the stream was lost before it named
    /// its turn; then there is nothing that can be rejoined safely.
    Recover {
        turn_id: Option<String>,
        from_seq: u64,
    },
}

/// The per-request protocol state.
#[derive(Clone, Debug)]
pub struct TurnStream {
    thread_id: String,
    turn_id: Option<String>,
    last_seq: u64,
    terminal_seen: bool,
    prompt_queued_seen: bool,
    dispatched_to: Option<JsonMap>,
    /// Set by `turn_replay_gap`: the client reads nothing more.
    stopped: bool,
}

impl TurnStream {
    /// The protocol for a request sent to `thread_id`.
    #[must_use]
    pub fn new(thread_id: &str) -> Self {
        Self {
            thread_id: thread_id.to_owned(),
            turn_id: None,
            last_seq: 0,
            terminal_seen: false,
            prompt_queued_seen: false,
            dispatched_to: None,
            stopped: false,
        }
    }

    /// Takes one payload of the body; returns the event to reduce, if any.
    /// `turn_started` is the stream's identity, not an event; after a
    /// `turn_replay_gap` (which becomes an error) nothing more is read.
    pub fn accept(&mut self, payload: &str) -> Option<Parsed> {
        self.accept_all(payload)
            .filter(|parsed| !matches!(parsed.event, Event::TurnStarted { .. }))
    }

    /// As [`TurnStream::accept`], `turn_started` included: the session's
    /// steering needs it as the proof that the request took the thread. It
    /// is never reduced.
    pub fn accept_all(&mut self, payload: &str) -> Option<Parsed> {
        if self.stopped {
            return None;
        }
        let parsed = event::parse(payload, Some(&self.thread_id))?;
        if let Some(seq) = parsed.seq {
            self.last_seq = self.last_seq.max(seq);
        }
        match &parsed.event {
            Event::TurnStarted { turn_id } => {
                if turn_id.is_some() {
                    self.turn_id.clone_from(turn_id);
                }
            }
            Event::TurnReplayGap { turn_id } => {
                self.stopped = true;
                let mut details = JsonMap::new();
                details.insert(
                    "turn_id".to_owned(),
                    turn_id.clone().map_or(Value::Null, Value::String),
                );
                return Some(self.error(TURN_REPLAY_GAP_MESSAGE, "turn_replay_gap", details));
            }
            Event::Done { .. } | Event::Error { .. } => self.terminal_seen = true,
            // Only `prompt_queued` proves the request was queued: the bare
            // `queued` event also precedes lock handoffs that still make
            // this request the holder.
            Event::PromptQueue {
                kind: event::QueueKind::PromptQueued,
                ..
            } => self.prompt_queued_seen = true,
            Event::Dispatched { dispatched_to, .. } => {
                self.dispatched_to = Some(dispatched_to.clone())
            }
            _ => {}
        }
        Some(parsed)
    }

    /// What the end of the body means.
    #[must_use]
    pub fn finish(&self, end: StreamEnd) -> Ending {
        if self.stopped || self.terminal_seen {
            return Ending::Finished;
        }
        // Queued behind another turn and never made the holder: the server
        // keeps a queued message whatever becomes of this connection, and
        // there is no turn of this request's to rejoin. However the body
        // ended, the request is over.
        if self.prompt_queued_seen && self.turn_id.is_none() {
            return Ending::Finished;
        }
        if end == StreamEnd::Clean {
            if self.prompt_queued_seen || self.turn_id.is_none() {
                return Ending::Finished;
            }
            if let Some(dispatched_to) = &self.dispatched_to {
                return Ending::LocalDone(Parsed {
                    thread_id: Some(self.thread_id.clone()),
                    seq: None,
                    event: Event::Done {
                        context_stats: JsonMap::new(),
                        model: String::new(),
                        title: String::new(),
                        status: "complete".to_owned(),
                        tool_call_count: None,
                        dispatched_to: dispatched_to.clone(),
                    },
                });
            }
        }
        // A clean end without a terminal on a turn this request held: the
        // server withholds the wire `done` when its disconnect probe
        // latched, and its buffer still has it.
        Ending::Recover {
            turn_id: self.turn_id.clone(),
            from_seq: self.last_seq,
        }
    }

    /// Whether a `turn_replay_gap` ended the reading: the rest of the body
    /// is not read, and [`TurnStream::finish`] says [`Ending::Finished`].
    #[must_use]
    pub fn stopped(&self) -> bool {
        self.stopped
    }

    /// The error reduced when re-attaching gave up.
    #[must_use]
    pub fn turn_lost(&self, api_url: &str, cause: &str) -> Parsed {
        lost(&self.thread_id, TURN_LOST_MESSAGE, api_url, cause)
    }

    fn error(&self, content: &str, code: &str, details: JsonMap) -> Parsed {
        error(&self.thread_id, content, code, details)
    }
}

fn error(thread_id: &str, content: &str, code: &str, details: JsonMap) -> Parsed {
    Parsed {
        thread_id: Some(thread_id.to_owned()),
        seq: None,
        event: Event::Error {
            content: content.to_owned(),
            code: code.to_owned(),
            details,
        },
    }
}

/// A `turn_lost` error, with where it was lost and why.
fn lost(thread_id: &str, content: &str, api_url: &str, cause: &str) -> Parsed {
    let mut details = JsonMap::new();
    details.insert("api_url".to_owned(), Value::String(api_url.to_owned()));
    details.insert("cause".to_owned(), Value::String(cause.to_owned()));
    error(thread_id, content, "turn_lost", details)
}

/// What `GET /threads/{id}/status` said, as far as rejoining reads it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StatusReport<'a> {
    /// A turn holds the thread.
    pub processing: bool,
    /// The id of the thread's attachable turn (live or just finished):
    /// `None` when the status has no turn, empty when it has one without an
    /// id.
    pub turn_id: Option<&'a str>,
}

/// How a rejoin stream ended, or why it never opened.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AttachEnd {
    /// The server closed the stream.
    Clean,
    /// Refused with 404 or 410: the server no longer holds this turn, holds
    /// another one, or lost payloads after the cursor.
    Gone,
    /// Anything else: the request failed or was refused otherwise, the
    /// answer was not an event stream, or the connection failed mid-stream.
    Failed,
}

/// What the rejoin loop does next.
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // One at a time, consumed at once.
pub enum Step {
    /// Wait `after` (zero: at once), read the thread's status, and report
    /// it with [`Rejoin::status`] (`None` when it could not be read).
    CheckStatus { after: Duration },
    /// Open the turn's stream from `from_seq` (`GET
    /// /threads/{id}/turn/stream`), give each payload to [`Rejoin::accept`]
    /// and its end to [`Rejoin::attach_ended`].
    Attach { turn_id: String, from_seq: u64 },
    /// The turn's end arrived: rejoining is over.
    Finished,
    /// The turn cannot be rejoined: reduce this `turn_lost` error;
    /// rejoining is over.
    Lost(Parsed),
}

/// Rejoining one turn whose stream was lost: the Python client's recovery
/// loop (inventory-protocol-state.md 3.4) as a machine that is told what
/// happened and says what to do next.
///
/// Each attempt reads the thread's status. When it shows this turn, the
/// turn's stream is opened from the last `seq` shown, so nothing is shown
/// twice and nothing is skipped. When it shows no turn running, the turn is
/// gone (the backend restarted, or the buffer expired) and is given up at
/// once. Otherwise the next attempt waits 2 s times the attempts so far, at
/// most 15 s, for up to [`REJOIN_ATTEMPTS`] attempts in a row; events that
/// flow start the count again, so a long turn that loses its stream many
/// times is never abandoned while it delivers.
///
/// Three things differ from Python on purpose (deviations D67, D68): a
/// stream lost before the turn was named is never rejoined, the turn's end
/// is final however its stream then ends, and no wait follows the last
/// attempt.
#[derive(Clone, Debug)]
pub struct Rejoin {
    thread_id: String,
    turn_id: Option<String>,
    /// The `seq` of the last payload shown.
    last_seq: u64,
    /// Status checks since events last flowed.
    attempts: u32,
    api_url: String,
    /// Why the stream was first lost, for the `turn_lost` details.
    cause: String,
    /// Set while a rejoin stream is open.
    attached: Option<Attached>,
}

/// What one rejoin stream has delivered so far.
#[derive(Clone, Copy, Debug, Default)]
struct Attached {
    /// At least one event was shown.
    progressed: bool,
    /// The turn's `done` or `error` was shown.
    terminal: bool,
    /// The server said it lost payloads past the cursor.
    gap: bool,
}

impl Rejoin {
    /// Starts rejoining the turn `turn_id` of `thread_id`, from the
    /// `from_seq` of [`Ending::Recover`]. `api_url` and `cause` (why the
    /// stream was lost) go into the `turn_lost` error's details.
    #[must_use]
    pub fn begin(
        thread_id: &str,
        turn_id: Option<&str>,
        from_seq: u64,
        api_url: &str,
        cause: &str,
    ) -> (Self, Step) {
        let mut rejoin = Self {
            thread_id: thread_id.to_owned(),
            turn_id: turn_id.map(str::to_owned),
            last_seq: from_seq,
            attempts: 0,
            api_url: api_url.to_owned(),
            cause: cause.to_owned(),
            attached: None,
        };
        // Without the turn's id, the only turn to rejoin is whichever holds
        // the thread now, which may be another client's.
        let step = if rejoin.turn_id.is_some() {
            rejoin.check(Duration::ZERO)
        } else {
            Step::Lost(rejoin.lost(TURN_UNCONFIRMED_MESSAGE))
        };
        (rejoin, step)
    }

    /// Starts following a turn this client did not start, found live by the
    /// thread's status (`watch`): its stream is opened at once from its
    /// first payload, then the rules are a rejoin's, so a dropped stream is
    /// joined again after the last payload shown and a turn the server no
    /// longer holds ends with the same `turn_lost` error (D67 to D70).
    /// `turn_id` names the turn (never empty: the stream of no turn id
    /// follows whatever the thread runs).
    #[must_use]
    pub fn watch(thread_id: &str, turn_id: &str, api_url: &str) -> (Self, Step) {
        debug_assert!(!turn_id.is_empty(), "a watched turn is named");
        let rejoin = Self {
            thread_id: thread_id.to_owned(),
            turn_id: Some(turn_id.to_owned()),
            last_seq: 0,
            attempts: 0,
            api_url: api_url.to_owned(),
            cause: "following a turn this client did not start".to_owned(),
            attached: Some(Attached::default()),
        };
        let step = Step::Attach {
            turn_id: turn_id.to_owned(),
            from_seq: 0,
        };
        (rejoin, step)
    }

    /// What the status check of [`Step::CheckStatus`] found; `None` when it
    /// failed or could not be read.
    pub fn status(&mut self, report: Option<StatusReport<'_>>) -> Step {
        match report {
            Some(StatusReport {
                turn_id: Some(turn_id),
                ..
            }) if Some(turn_id) == self.turn_id.as_deref() => {
                self.attached = Some(Attached::default());
                Step::Attach {
                    turn_id: turn_id.to_owned(),
                    from_seq: self.last_seq,
                }
            }
            // Nothing runs: the turn is over or gone, and its end can no
            // longer be read.
            Some(StatusReport {
                processing: false, ..
            }) => self.give_up(),
            // Another turn has the thread. The server keeps one turn's
            // events a thread, so this turn's went when that one began:
            // waiting could only end the same way, minutes later (D70).
            Some(StatusReport {
                turn_id: Some(other),
                ..
            }) if !other.is_empty() => self.give_up(),
            // Unreadable, or busy without a turn to name: wait.
            _ => self.retry(),
        }
    }

    /// Takes one payload of the rejoin stream; returns the event to reduce,
    /// if any. The stream's own frames (`turn_attach`, `turn_started`) are
    /// not events, and a payload at or before the last one shown is not
    /// shown again. After `turn_replay_gap` nothing more is read.
    pub fn accept(&mut self, payload: &str) -> Option<Parsed> {
        let attached = self.attached.as_mut()?;
        if attached.gap {
            return None;
        }
        let parsed = event::parse(payload, Some(&self.thread_id))?;
        match parsed.event {
            Event::TurnAttach { .. } | Event::TurnStarted { .. } => return None,
            Event::TurnReplayGap { .. } => {
                attached.gap = true;
                return None;
            }
            _ => {}
        }
        if let Some(seq) = parsed.seq {
            if seq <= self.last_seq {
                return None;
            }
            self.last_seq = seq;
        }
        attached.progressed = true;
        attached.terminal |= matches!(parsed.event, Event::Done { .. } | Event::Error { .. });
        Some(parsed)
    }

    /// How the stream of [`Step::Attach`] ended, or why it did not open.
    pub fn attach_ended(&mut self, end: AttachEnd) -> Step {
        let attached = self.attached.take().unwrap_or_default();
        if attached.terminal {
            return Step::Finished;
        }
        // A clean end without the turn's end: its writer died, and the
        // buffer will never hold more.
        if attached.gap || matches!(end, AttachEnd::Clean | AttachEnd::Gone) {
            return self.give_up();
        }
        if attached.progressed {
            self.attempts = 0;
            return self.check(Duration::ZERO);
        }
        self.retry()
    }

    fn check(&mut self, after: Duration) -> Step {
        self.attempts += 1;
        Step::CheckStatus { after }
    }

    fn retry(&mut self) -> Step {
        if self.attempts >= REJOIN_ATTEMPTS {
            return self.give_up();
        }
        let after = (REJOIN_DELAY_STEP * self.attempts).min(REJOIN_DELAY_MAX);
        self.check(after)
    }

    fn give_up(&self) -> Step {
        Step::Lost(self.lost(TURN_LOST_MESSAGE))
    }

    fn lost(&self, content: &str) -> Parsed {
        lost(&self.thread_id, content, &self.api_url, &self.cause)
    }
}
