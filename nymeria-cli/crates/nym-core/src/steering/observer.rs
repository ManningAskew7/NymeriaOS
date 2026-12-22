//! What of a steered message's own stream the steering machine acts on.
//!
//! The port of the Python client's `transport/base.py`
//! `queue_observer_events`. A message sent while a turn runs is a second
//! `POST /chat` to the busy thread. The backend queues it, and once a turn
//! picks it up its stream MIRRORS that turn, whose own stream already
//! renders all of it. So only the request's fate passes: a receipt, then the
//! one outcome that ends it.
//!
//! - `prompt_queued` (the receipt): the backend holds it, and `prompt_id`
//!   names it.
//! - `prompt_injected`: a turn picked it up (`prompt_absorbed` instead when
//!   the backend's fan-out dropped that event). What the turn then does is
//!   the turn's story, errors included.
//! - an `error`: refused, stopped, withdrawn or dropped before any turn
//!   picked it up; nothing of it ran.
//!
//! The exception is a request that arrived past the running turn's last
//! drain: it waits for the thread and runs as a normal turn. Its
//! `turn_started` marks that point, and from there the stream is that turn
//! and passes through whole. A stream that ends with none of those outcomes
//! ends as [`code::QUEUE_OBSERVER_LOST`].
//!
//! The driver must hand over `turn_started` too (`turn::TurnStream::
//! accept_all`; `accept` leaves it out): it is the proof that the request
//! took the thread.

use crate::event::{Event, QueueKind, code};

/// What a lost observation says ([`QueueObserver::finish`]), word for word
/// the Python client's.
pub const QUEUE_OBSERVER_LOST_TEXT: &str =
    "The connection closed before the backend reported what happened to this queued message.";

/// What one event of the request's stream means for the request.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Observed {
    /// The backend holds it as `prompt_id` in the queue of
    /// `queue_thread_id` (empty when the backend did not say).
    Receipt {
        prompt_id: String,
        queue_thread_id: String,
    },
    /// A turn picked it up.
    PickedUp,
    /// It ended before any turn picked it up: refused, stopped, withdrawn,
    /// or (from [`QueueObserver::finish`]) its stream was lost.
    Failed { code: String, content: String },
    /// It took the thread: every later event is the turn it became.
    TookThread,
    /// An event of that turn.
    Turn,
}

/// The narrowing of one request's stream: feed it every event in order.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct QueueObserver {
    promoted: bool,
    settled: bool,
}

impl QueueObserver {
    /// What `event` means for the request; `None` for what it ignores (the
    /// mirrored turn, the `done` that trails an outcome, other queue
    /// transitions).
    pub fn accept(&mut self, event: &Event) -> Option<Observed> {
        if self.promoted {
            return Some(Observed::Turn);
        }
        if self.settled {
            return None;
        }
        match event {
            Event::Error { code, content, .. } => {
                self.settled = true;
                Some(Observed::Failed {
                    code: code.clone(),
                    content: content.clone(),
                })
            }
            Event::TurnStarted { .. } => {
                self.promoted = true;
                Some(Observed::TookThread)
            }
            Event::PromptQueue {
                kind: QueueKind::PromptInjected | QueueKind::PromptAbsorbed,
                ..
            } => {
                self.settled = true;
                Some(Observed::PickedUp)
            }
            Event::PromptQueue {
                kind: QueueKind::PromptQueued,
                prompt_id,
                queue_thread_id,
                ..
            } => Some(Observed::Receipt {
                prompt_id: prompt_id.clone(),
                queue_thread_id: queue_thread_id.clone(),
            }),
            _ => None,
        }
    }

    /// The stream is over: a lost observation when it never said how the
    /// request ended.
    #[must_use]
    pub fn finish(&self) -> Option<Observed> {
        (!self.promoted && !self.settled).then(|| Observed::Failed {
            code: code::QUEUE_OBSERVER_LOST.to_owned(),
            content: QUEUE_OBSERVER_LOST_TEXT.to_owned(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::event::parse;

    fn observe(payloads: &[&str]) -> (Vec<Observed>, Option<Observed>) {
        let mut observer = QueueObserver::default();
        let seen = payloads
            .iter()
            .filter_map(|payload| {
                let parsed = parse(payload, Some("thread-1")).expect("a payload");
                observer.accept(&parsed.event)
            })
            .collect();
        (seen, observer.finish())
    }

    const RECEIPT: &str =
        r#"{"type": "prompt_queued", "prompt_id": "p1", "queue_thread_id": "thread-1"}"#;
    const INJECTED: &str = r#"{"type": "prompt_injected", "prompt_ids": ["p1"]}"#;

    fn receipt() -> Observed {
        Observed::Receipt {
            prompt_id: "p1".into(),
            queue_thread_id: "thread-1".into(),
        }
    }

    #[test]
    fn a_pickup_passes_and_the_mirrored_turn_after_it_does_not() {
        let (seen, end) = observe(&[
            r#"{"type": "queued", "content": "Waiting"}"#,
            RECEIPT,
            r#"{"type": "turn_halted", "count": 1}"#,
            INJECTED,
            r#"{"type": "response", "content": "mirrored"}"#,
            r#"{"type": "error", "code": "cancelled", "content": "the turn's, not the message's"}"#,
            r#"{"type": "prompt_absorbed"}"#,
            r#"{"type": "done"}"#,
        ]);
        assert_eq!(seen, vec![receipt(), Observed::PickedUp]);
        assert_eq!(end, None);
    }

    #[test]
    fn an_error_before_any_pickup_ends_the_request() {
        let (seen, end) = observe(&[
            RECEIPT,
            r#"{"type": "error", "code": "restored", "content": "Returned."}"#,
            INJECTED,
            r#"{"type": "done"}"#,
        ]);
        assert_eq!(
            seen,
            vec![
                receipt(),
                Observed::Failed {
                    code: "restored".into(),
                    content: "Returned.".into()
                }
            ]
        );
        assert_eq!(end, None);
    }

    #[test]
    fn a_request_that_took_the_thread_passes_its_whole_turn() {
        let (seen, end) = observe(&[
            r#"{"type": "queued", "content": "Waiting for the thread"}"#,
            r#"{"type": "turn_started", "turn_id": "t2"}"#,
            r#"{"type": "response", "content": "ran"}"#,
            r#"{"type": "error", "code": "cancelled"}"#,
            r#"{"type": "done"}"#,
        ]);
        assert_eq!(
            seen,
            vec![
                Observed::TookThread,
                Observed::Turn,
                Observed::Turn,
                Observed::Turn
            ]
        );
        assert_eq!(end, None);
    }

    #[test]
    fn a_stream_that_never_said_how_it_ended_is_lost() {
        let lost = Some(Observed::Failed {
            code: "queue_observer_lost".into(),
            content: QUEUE_OBSERVER_LOST_TEXT.into(),
        });
        assert_eq!(observe(&[]), (Vec::new(), lost.clone()));
        assert_eq!(observe(&[RECEIPT]), (vec![receipt()], lost));
    }
}
