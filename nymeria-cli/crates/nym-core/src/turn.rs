//! The turn protocol of one `POST /chat` stream, as pure decisions: which
//! payloads reach the reducer, and what the end of the stream means.
//!
//! The port of the Python client's `transport/api.py::_stream_request`
//! (inventory-protocol-state.md 3.2 and 3.3). The re-attach loop itself
//! performs I/O and belongs to the app; this tells it when to run and from
//! where, and makes the `turn_lost` event it reduces when it gives up.

use serde_json::Value;

use crate::event::{self, Event, JsonMap, Parsed};

/// What the error a stream ends with says when the server could no longer
/// replay part of the turn (`turn_replay_gap`).
pub const TURN_REPLAY_GAP_MESSAGE: &str = "The live stream lost part of this reply. The turn may still be running; \
                                           check its thread history for the result.";

/// What the error says when re-attaching to a dropped turn failed.
pub const TURN_LOST_MESSAGE: &str = "Lost connection while this reply was streaming and could not rejoin it. The \
                                     turn may still finish on the server; its result is saved to the thread history.";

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
    /// The turn may still be running: re-attach (`GET
    /// /threads/{id}/turn/stream`) from `from_seq`, and reduce
    /// [`TurnStream::turn_lost`] if that fails.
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
                return None;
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

    /// The error reduced when re-attaching gave up.
    #[must_use]
    pub fn turn_lost(&self, api_url: &str, cause: &str) -> Parsed {
        let mut details = JsonMap::new();
        details.insert("api_url".to_owned(), Value::String(api_url.to_owned()));
        details.insert("cause".to_owned(), Value::String(cause.to_owned()));
        self.error(TURN_LOST_MESSAGE, "turn_lost", details)
    }

    fn error(&self, content: &str, code: &str, details: JsonMap) -> Parsed {
        Parsed {
            thread_id: Some(self.thread_id.clone()),
            seq: None,
            event: Event::Error {
                content: content.to_owned(),
                code: code.to_owned(),
                details,
            },
        }
    }
}
