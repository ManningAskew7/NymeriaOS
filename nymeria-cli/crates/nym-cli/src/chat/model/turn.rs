//! The turn this client is running: what its stream says, applied to the
//! transcript and told to the steering machine and the watcher, and what is
//! left to do once it ends. The turn a switch left before its message reached
//! the server is listened to here too, until it does.

use std::time::Duration;

use nym_core::event::{Event, JsonMap, Parsed};
use nym_core::state::{OnServer, TurnStatus};
use nym_core::steering::MessageId;
use nym_core::text::sanitize;
use nym_protocol::Delivery;
use nym_render::status::{NoticeLevel, StatusNotice};

use super::bar::TimedNotice;
use super::{Chat, Effect, TOO_LARGE};
use crate::threads::ThreadRef;
use crate::turn_io::{TurnEnd, TurnUpdate};

/// The turn this client is running.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Busy {
    /// The machine's id for the message it answers, which keys its stream.
    pub(super) id: MessageId,
    pub thread_id: String,
    /// The message as sent, to hand back when the backend never took it.
    pub message: String,
    /// The backend took the message: its stream opened.
    pub(super) sent: bool,
    /// The stream delivered its own `done`.
    saw_done: bool,
    /// The server would not take it into a busy thread (images cannot be
    /// queued): it comes back to the composer when the turn ends.
    refused: bool,
    /// Its files are being read: nothing was sent yet, and leaving now
    /// leaves it unsent.
    pub(super) reading: bool,
}

/// The error code of a message with images refused by a busy thread
/// (`core/agent.py`): it never ran, so it comes back.
const IMAGES_NOT_QUEUED: &str = "queue_image_attachments_unsupported";

impl Busy {
    pub(super) const fn new(id: MessageId, thread_id: String, message: String, sent: bool) -> Self {
        Self {
            id,
            thread_id,
            message,
            sent,
            saw_done: false,
            refused: false,
            reading: false,
        }
    }
}

impl Chat {
    /// An update of the stream of the message `id`: the turn on screen's,
    /// one a switch left, or one sent into the running turn. A stream let
    /// go says nothing more.
    pub fn stream(&mut self, id: MessageId, update: TurnUpdate, now: Duration) -> Vec<Effect> {
        let ours = |busy: &Option<Busy>| busy.as_ref().is_some_and(|busy| busy.id == id);
        if ours(&self.left_turn) || ours(&self.busy) {
            self.turn(update, now)
        } else if self.steered.contains_key(&id) {
            self.steered_update(id, update, now)
        } else {
            Vec::new()
        }
    }

    /// The turn on screen reports (or, first, the one a switch left).
    /// Leaving with a stop goes once what it reports settles that stop.
    pub fn turn(&mut self, update: TurnUpdate, now: Duration) -> Vec<Effect> {
        let mut effects = self.turn_update(update, now);
        effects.extend(self.leave_once_answered());
        effects
    }

    pub(super) fn turn_update(&mut self, update: TurnUpdate, now: Duration) -> Vec<Effect> {
        if let Some(left) = self.left_turn.take() {
            return self.turn_left(left, update, now);
        }
        // The message's own turn took the thread: the server holds it
        // (`/undo`, `/retry`), and the watcher knows the turn as this
        // client's. A rejoin replays the start as an event.
        if let TurnUpdate::Started(parsed) | TurnUpdate::Event(parsed) = &update
            && let Event::TurnStarted { turn_id, .. } = &parsed.event
        {
            self.session.sent(OnServer::Yes);
            if let Some(turn_id) = turn_id {
                self.watch.own_named(turn_id);
            }
        }
        match update {
            TurnUpdate::Read => {
                if let Some(busy) = &mut self.busy {
                    busy.reading = false;
                }
                Vec::new()
            }
            TurnUpdate::Claimed => {
                if let Some(id) = self.claiming.take() {
                    self.session.thread_id = Some(id.clone());
                    self.watch.claimed(&id);
                    self.thread = Some(ThreadRef::unlisted(id.clone()));
                    // The panel is about this thread from now on.
                    return vec![Effect::RefreshOverview {
                        thread_id: id,
                        context: false,
                    }];
                }
                Vec::new()
            }
            TurnUpdate::Sent => {
                self.failing = false;
                if let Some(busy) = &mut self.busy {
                    busy.sent = true;
                }
                Vec::new()
            }
            // Never reduced: it tells the machine the turn holds the thread.
            TurnUpdate::Started(parsed) => {
                self.steer(now, |machine| machine.turn_event(&parsed.event))
            }
            TurnUpdate::Event(parsed) => {
                if let Some(busy) = &mut self.busy {
                    busy.saw_done |= matches!(parsed.event, Event::Done { .. });
                    busy.refused |= matches!(
                        &parsed.event,
                        Event::Error { code, .. } if code == IMAGES_NOT_QUEUED
                    );
                }
                self.taken_in(&parsed.event);
                self.title_from(&parsed);
                self.reduce(&parsed, now);
                let mut effects = match &parsed.event {
                    Event::TurnRewound {
                        prompt,
                        autonomous: false,
                        ..
                    } => self.messages_refused(prompt, now),
                    _ => Vec::new(),
                };
                effects.extend(self.steer(now, |machine| machine.turn_event(&parsed.event)));
                effects
            }
            TurnUpdate::Oversized => {
                self.warn(TOO_LARGE, now);
                Vec::new()
            }
            TurnUpdate::Rejoining { .. } => {
                self.say_rejoining();
                Vec::new()
            }
            TurnUpdate::Rejoined => {
                self.say("Rejoined the turn.", now);
                Vec::new()
            }
            TurnUpdate::Ended(end) => self.turn_ended(&end, now),
        }
    }

    /// The state takes an event of the turn on screen. An error it records
    /// is also said in the status bar, for as long as a notice shows; the
    /// transcript keeps it.
    pub(super) fn reduce(&mut self, parsed: &Parsed, now: Duration) {
        let known = self.session.errors.len();
        self.session.apply(parsed, now);
        let Some(error) = self.session.errors[known..].last() else {
            return;
        };
        let said = [&error.text, &error.code]
            .into_iter()
            .find(|text| !text.trim().is_empty())
            .map_or("Unknown error", |text| text.trim())
            .to_owned();
        let notice = StatusNotice {
            text: said,
            level: NoticeLevel::Error,
        };
        self.show_notice(notice, now);
    }

    /// A first turn names its thread; a thread that had a title keeps it.
    /// A turn sent on to another thread reports that thread's.
    pub(super) fn title_from(&mut self, parsed: &Parsed) {
        let untitled = self.title.is_none()
            && self
                .thread
                .as_ref()
                .is_none_or(|thread| thread.title.trim().is_empty());
        if let Event::Done {
            title,
            dispatched_to,
            ..
        } = &parsed.event
            && untitled
            && dispatched_to.is_empty()
            && !title.trim().is_empty()
        {
            self.title = Some(sanitize(title.trim()).into_owned());
        }
    }

    /// A turn's stream was lost and is being rejoined: said until something
    /// replaces it.
    pub(super) fn say_rejoining(&mut self) {
        self.notice = Some(TimedNotice {
            notice: StatusNotice {
                text: "Connection lost, rejoining the turn...".to_owned(),
                level: NoticeLevel::Warning,
            },
            until: None,
        });
    }

    fn turn_ended(&mut self, end: &TurnEnd, now: Duration) -> Vec<Effect> {
        let Some(busy) = self.busy.take() else {
            return Vec::new();
        };
        // A claim that never succeeded leaves no thread behind.
        self.claiming = None;
        if matches!(&self.notice, Some(timed) if timed.until.is_none()) {
            self.notice = None;
        }
        self.poll_soon(now);
        let left_queued = self.session.turn.status == TurnStatus::Queued;
        if !busy.saw_done {
            // Nothing on the wire ended the turn (the request failed, the
            // turn was lost, the stream was only an acknowledgement): end
            // it here, so the reply stops reading as in progress.
            self.session
                .apply(&Parsed::local_done(&busy.thread_id, JsonMap::new()), now);
        }
        if left_queued && !busy.saw_done {
            self.note_in_transcript(
                "The message is queued behind a turn already running on this thread. Its reply \
                 will be in the thread.",
            );
        }
        let unsent = end.delivery == Delivery::NotSent || busy.refused;
        if unsent {
            // The backend never took it: back where it can be sent again
            // (as typed, its files' tokens included), below whatever was
            // typed since and ahead of what waited behind it (handed back
            // next).
            self.hand_back(std::slice::from_ref(&busy.message));
        }
        // One whose turn showed itself is held already (above); any other
        // may not be in the thread, and is never taken back.
        self.session.sent(if unsent {
            OnServer::No
        } else {
            OnServer::Unsure
        });
        // Complete: what waits goes next. Stopped or failed: it comes back,
        // unsent (D72). The watcher first: a turn found meanwhile is looked
        // for before the next message takes the thread.
        let outcome = self.session.turn.outcome;
        let mut effects = self.own_ended(now);
        effects.extend(self.steer(now, |machine| machine.turn_ended(outcome)));
        effects
    }

    /// An update of the turn a switch left before its message reached the
    /// server. Once it has, the turn is let go and goes on there; if it
    /// ends first, what became of the message is said, naming its thread,
    /// and a message that never left comes back. Either way, what waited
    /// for the open thread goes out then.
    fn turn_left(&mut self, left: Busy, update: TurnUpdate, now: Duration) -> Vec<Effect> {
        let mut effects = Vec::new();
        let thread = sanitize(&left.thread_id);
        let note = match update {
            TurnUpdate::Sent => {
                effects.push(Effect::Release(left.id));
                keeps_running(&left.thread_id)
            }
            TurnUpdate::Ended(end) if end.delivery == Delivery::NotSent => {
                self.hand_back(std::slice::from_ref(&left.message));
                format!("The message for thread {thread} was not sent; it is back in the composer.")
            }
            TurnUpdate::Ended(_) => format!(
                "The message for thread {thread} may not have reached the backend; if it did, its \
                 reply will be in that thread."
            ),
            // Its claim, and its request's error, which its end follows:
            // the thread left's, not this one's.
            TurnUpdate::Read
            | TurnUpdate::Claimed
            | TurnUpdate::Started(_)
            | TurnUpdate::Event(_)
            | TurnUpdate::Oversized
            | TurnUpdate::Rejoining { .. }
            | TurnUpdate::Rejoined => {
                self.left_turn = Some(left);
                return effects;
            }
        };
        self.note_where_shown(note);
        effects.extend(self.release(now));
        effects
    }
}

/// The line for a turn this session stopped following on a thread switch.
pub(super) fn keeps_running(thread_id: &str) -> String {
    format!(
        "The turn on thread {} keeps running on the backend; its reply will be in that thread.",
        sanitize(thread_id)
    )
}
