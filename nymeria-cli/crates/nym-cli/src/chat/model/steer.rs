//! The session's side of the steering machine (`nym_core::steering`), the
//! one owner of every message typed for the thread: it decides whether a
//! message starts a turn, goes into the running one, or waits, and when one
//! comes back to the composer. The session feeds it what the streams and
//! the backend's answers say and carries out what it asks: start a turn,
//! send into one, withdraw, stop, hand texts back, show a notice, render a
//! sent message that became a turn of its own, let a stream go.

use std::path::PathBuf;
use std::time::Duration;

use nym_core::event::{Event, Parsed};
use nym_core::steering::{
    self, Level, Message, MessageId, Restored, STOP_REQUESTED, Steering, StopAnswer, Ticket,
    WithdrawAnswer,
};
use nym_core::text::sanitize;
use nym_protocol::{Delivery, StopOutcome, StopStatus, Withdrawal};
use nym_render::status::{NoticeLevel, StatusNotice};

use super::attach::{Attached, pill};
use super::{Busy, Chat, Effect, Phase, TOO_LARGE, TimedNotice, info};
use crate::turn_io::{TurnEnd, TurnRequest, TurnUpdate};

/// The notice a recall shows while its withdrawals are out. The machine says
/// nothing more when nothing came back and nothing is left queued, so the
/// session takes it down then.
const RECALLING: &str = "Taking queued messages back...";

/// A message sent into the running turn, while its own stream is read.
#[derive(Clone, Debug)]
pub(super) struct Steered {
    thread_id: String,
    text: String,
    /// Its request reached the server.
    sent: bool,
    /// A thread switch left it with the turn it was sent into: its stream
    /// is let go once its request has reached the server.
    let_go: bool,
}

impl Chat {
    /// The session cannot start a turn now: not connected, a thread or a
    /// connection still opening (also the watcher's drawing of one), a
    /// message for the thread left still on its way, a question of this
    /// client's own open, or leaving. (A rewind
    /// needs nothing here: it starts only with the machine empty, and
    /// nothing typed reaches the machine while it is out.)
    pub(super) fn held(&self) -> bool {
        self.phase != Phase::Ready
            || self.leaving.is_some()
            || self.switching.is_some()
            || self.watch_loading()
            || self.linking.is_some()
            || self.asking()
            || self.quitting.is_some()
    }

    /// One input for the machine, its hold brought up to date first, and
    /// what it asks carried out.
    pub(super) fn steer(
        &mut self,
        now: Duration,
        input: impl FnOnce(&mut Steering) -> Vec<steering::Effect>,
    ) -> Vec<Effect> {
        let mut acts = self.steering.hold(self.held());
        acts.extend(input(&mut self.steering));
        self.carried(acts, now)
    }

    /// What the machine asked, carried out. A message with files that came
    /// back (recalled, stopped, its thread left) is typed again with its
    /// tokens, so its files are not kept here.
    pub(super) fn carried(&mut self, acts: Vec<steering::Effect>, now: Duration) -> Vec<Effect> {
        let effects = self.carry_out(acts, now);
        let rows = self.steering.rows();
        self.attached
            .retain(|id, _| rows.iter().any(|row| row.id == *id));
        if self.steering.count() == 0
            && self
                .notice
                .as_ref()
                .is_some_and(|timed| timed.until.is_none() && timed.notice.text == RECALLING)
        {
            self.notice = None;
        }
        // A stop taken says nothing more once the turn it stopped is over
        // (its end is in the transcript).
        if !self.stop_at_rest
            && self.busy.is_none()
            && !self.steering.busy()
            && self
                .notice
                .as_ref()
                .is_some_and(|timed| timed.notice.text == STOP_REQUESTED)
        {
            self.notice = None;
        }
        effects
    }

    /// The session follows another thread (`change`: the machine's rename
    /// or switch). Made while held, so nothing typed for the thread before
    /// starts on the way; what may start afterwards starts on the new one.
    pub(super) fn steer_thread(
        &mut self,
        now: Duration,
        change: impl FnOnce(&mut Steering) -> Vec<steering::Effect>,
    ) -> Vec<Effect> {
        let mut acts = self.steering.hold(true);
        acts.extend(change(&mut self.steering));
        let mut effects = self.carried(acts, now);
        effects.extend(self.release(now));
        effects
    }

    /// What waits may start now that something in its way is gone.
    pub(super) fn release(&mut self, now: Duration) -> Vec<Effect> {
        self.steer(now, |_| Vec::new())
    }

    /// A message, for the machine to start, send or keep, with the files
    /// it carries (read when its turn starts).
    pub(super) fn submit_message(
        &mut self,
        message: Message,
        files: Vec<PathBuf>,
        now: Duration,
    ) -> Vec<Effect> {
        let mut acts = self.steering.hold(self.held());
        let typed = message.typed.clone();
        let (id, submitted) = self.steering.submit(message);
        if !files.is_empty() {
            // Before its effects are carried out: it may start at once.
            self.attached.insert(id, Attached { typed, files });
        }
        acts.extend(submitted);
        self.carried(acts, now)
    }

    fn carry_out(&mut self, acts: Vec<steering::Effect>, now: Duration) -> Vec<Effect> {
        let mut effects = Vec::new();
        // The bar shows one notice: a warning outlasts what follows it in
        // the same answer.
        let mut warned = false;
        for act in acts {
            match act {
                steering::Effect::Start { id, text } => effects.extend(self.start(id, text, now)),
                steering::Effect::Send {
                    id,
                    thread_id,
                    text,
                } => {
                    self.steered.insert(
                        id,
                        Steered {
                            thread_id: thread_id.clone(),
                            text: text.clone(),
                            sent: false,
                            let_go: false,
                        },
                    );
                    effects.push(Effect::Send {
                        id,
                        request: TurnRequest {
                            thread_id,
                            message: text,
                            claim_first: false,
                            steered: true,
                            // Only text goes into a running turn.
                            files: Vec::new(),
                            comes_back: false,
                        },
                    });
                }
                steering::Effect::Withdraw {
                    ticket,
                    thread_id,
                    prompt_id,
                } => effects.push(Effect::Withdraw {
                    ticket,
                    thread_id,
                    prompt_id,
                }),
                steering::Effect::Stop { ticket, thread_id } => {
                    effects.push(Effect::Stop { ticket, thread_id });
                }
                steering::Effect::HandBack { texts } => effects.extend(self.returned(&texts)),
                steering::Effect::Notice { level, text } => {
                    let level = match level {
                        Level::Info if warned => {
                            self.keep_long(&info(&text));
                            continue;
                        }
                        Level::Info => NoticeLevel::Info,
                        Level::Warning => {
                            warned = true;
                            NoticeLevel::Warning
                        }
                    };
                    if text.ends_with("...") {
                        // "Stopping..." and its kind stay up until an
                        // answer replaces them.
                        self.notice = Some(TimedNotice {
                            notice: StatusNotice { text, level },
                            until: None,
                        });
                    } else {
                        self.set_notice(&text, level, now);
                    }
                }
                steering::Effect::Render {
                    id,
                    text,
                    events,
                    ended,
                } => effects.extend(self.render(id, text, events, ended, now)),
                steering::Effect::LetGo { id } => effects.extend(self.let_go(id)),
            }
        }
        effects
    }

    /// Texts the machine hands back. While leaving they cannot be sent in
    /// this session: they go to the history file, so Up finds them next
    /// time.
    fn returned(&mut self, texts: &[String]) -> Vec<Effect> {
        self.hand_back(texts);
        if self.quitting.is_none() {
            return Vec::new();
        }
        self.kept(texts)
    }

    /// Echoes the message (its files as pills), opens its reply and starts
    /// the driver, which reads the files. A turn started elsewhere still
    /// drawn is cut first, with a line.
    fn start(&mut self, id: MessageId, message: String, now: Duration) -> Vec<Effect> {
        let Attached { typed, files } = self.attached.remove(&id).unwrap_or_else(|| Attached {
            typed: message.clone(),
            files: Vec::new(),
        });
        let mut effects = self.own_started(now);
        let (thread_id, claim_first) = match &self.thread {
            Some(thread) => (thread.id.clone(), false),
            None => {
                let id = self.new_thread_id();
                self.claiming = Some(id.clone());
                (id, true)
            }
        };
        let pills = files.iter().map(|path| pill(path)).collect();
        self.session.start_turn(&message, pills, now);
        if !files.is_empty() {
            self.session.typed(&typed);
        }
        let mut busy = Busy::new(id, thread_id.clone(), typed, false);
        busy.reading = !files.is_empty();
        self.busy = Some(busy);
        self.stop_said = None;
        effects.push(Effect::Send {
            id,
            request: TurnRequest {
                thread_id,
                message,
                claim_first,
                steered: false,
                files,
                comes_back: true,
            },
        });
        effects
    }

    /// A sent message became a turn of its own: echoed, then its stream so
    /// far, then the rest of it, as the turn on screen.
    fn render(
        &mut self,
        id: MessageId,
        text: String,
        events: Vec<Parsed>,
        ended: bool,
        now: Duration,
    ) -> Vec<Effect> {
        self.steered.remove(&id);
        let thread_id = self.command_thread();
        let mut effects = self.own_started(now);
        self.session.start_turn(&text, Vec::new(), now);
        self.busy = Some(Busy::new(id, thread_id, text, true));
        self.stop_said = None;
        for parsed in events {
            let update = if matches!(parsed.event, Event::TurnStarted { .. }) {
                TurnUpdate::Started(parsed)
            } else {
                TurnUpdate::Event(parsed)
            };
            effects.extend(self.turn_update(update, now));
        }
        if ended {
            let end = TurnEnd {
                delivery: Delivery::Answered,
            };
            effects.extend(self.turn_update(TurnUpdate::Ended(end), now));
        }
        effects
    }

    fn let_go(&mut self, id: MessageId) -> Vec<Effect> {
        match self.steered.get_mut(&id) {
            Some(steered) if steered.sent => {
                self.steered.remove(&id);
                vec![Effect::Release(id)]
            }
            Some(steered) => {
                steered.let_go = true;
                Vec::new()
            }
            // Its stream is over.
            None => Vec::new(),
        }
    }

    /// An update of a sent message's own stream.
    pub(super) fn steered_update(
        &mut self,
        id: MessageId,
        update: TurnUpdate,
        now: Duration,
    ) -> Vec<Effect> {
        match update {
            TurnUpdate::Sent => {
                let Some(steered) = self.steered.get_mut(&id) else {
                    return Vec::new();
                };
                steered.sent = true;
                if steered.let_go {
                    self.steered.remove(&id);
                    return vec![Effect::Release(id)];
                }
                Vec::new()
            }
            TurnUpdate::Started(parsed) | TurnUpdate::Event(parsed) => {
                self.steer(now, |machine| machine.queued_event(id, &parsed))
            }
            TurnUpdate::Ended(end) => {
                let Some(steered) = self.steered.remove(&id) else {
                    return Vec::new();
                };
                if !steered.let_go {
                    return self.steer(now, |machine| machine.queued_end(id));
                }
                if end.delivery == Delivery::NotSent {
                    // Let go with the thread left, yet it never left here.
                    self.hand_back(std::slice::from_ref(&steered.text));
                    self.note_where_shown(format!(
                        "A message for thread {} was not sent; it is back in the composer.",
                        sanitize(&steered.thread_id)
                    ));
                }
                Vec::new()
            }
            TurnUpdate::Oversized => {
                self.warn(TOO_LARGE, now);
                Vec::new()
            }
            TurnUpdate::Read
            | TurnUpdate::Claimed
            | TurnUpdate::Rejoining { .. }
            | TurnUpdate::Rejoined => Vec::new(),
        }
    }

    /// Asks the backend to stop whatever holds the thread: this client's
    /// turn, one started elsewhere that is on screen (Ctrl+C stops it too),
    /// or (by `/stop` at rest) one that is not shown.
    pub(super) fn request_stop(&mut self, now: Duration) -> Vec<Effect> {
        if self.busy.is_none() && self.thread.is_none() {
            self.say("Nothing is running.", now);
            return Vec::new();
        }
        if self.steering.stop_out().is_none() {
            self.stop_at_rest = self.busy.is_none() && !self.steering.busy();
        }
        self.steer(now, Steering::stop_asked)
    }

    /// The backend answered the stop that carried `ticket` (`Err`: it
    /// could not be asked). The machine decides what it means; a stop that
    /// came before the turn took the thread is its to send again (D74).
    pub fn stopped(
        &mut self,
        ticket: Ticket,
        answer: Result<StopOutcome, String>,
        now: Duration,
    ) -> Vec<Effect> {
        let leaving = self.answered_for_leaving(ticket);
        let mine = leaving || self.steering.stop_out() == Some(ticket);
        let answer = answer.ok().map(|outcome| StopAnswer {
            idle: outcome.status == StopStatus::Idle,
            restored: outcome
                .restored_prompts
                .into_iter()
                .map(|prompt| Restored {
                    prompt_id: prompt.prompt_id.unwrap_or_default(),
                    text: prompt.text,
                })
                .collect(),
        });
        let said = match &answer {
            None => COULD_NOT_STOP,
            Some(answer) if answer.idle => NOTHING_RAN,
            Some(_) => STOPPED,
        };
        let mut effects = self.steer(now, |machine| machine.stop_answered(ticket, answer));
        if mine {
            // Still to be sent, or sent again: the stop came too early.
            let again = self.steering.stop_out().is_some() || self.steering.stop_wanted();
            let said = if again && said == NOTHING_RAN {
                TOO_EARLY
            } else {
                said
            };
            self.stop_said = Some(said.to_owned());
        }
        effects.extend(self.leave_once_answered());
        effects
    }

    /// Whether Down takes the queued messages back now, for the panel that
    /// lists them: not while a form, the slash panel or a menu below it has
    /// the key, nor while they are on their way back.
    pub fn down_recalls(&mut self) -> bool {
        let context = self.context();
        self.steering.can_recall() && !self.panel_open() && self.composer.down_recalls(&context)
    }

    /// The backend answered the withdrawal that carried `ticket` (`Err`: it
    /// failed, with what the failure says of the request reaching it).
    pub fn withdrawn(
        &mut self,
        ticket: Ticket,
        answer: Result<Withdrawal, Delivery>,
        now: Duration,
    ) -> Vec<Effect> {
        let answer = match answer {
            Ok(Withdrawal::Withdrawn) => WithdrawAnswer::Withdrawn,
            Ok(Withdrawal::NotQueued) => WithdrawAnswer::NotQueued,
            Err(Delivery::NotSent) => WithdrawAnswer::Unreached,
            Err(Delivery::Unanswered | Delivery::Answered) => WithdrawAnswer::Failed,
        };
        let leaving = self.answered_for_leaving(ticket);
        if leaving || self.steering.stop_out() == Some(ticket) {
            // A stop asked while this client's request was queued behind
            // another client's turn (D107). Not queued any more: the stop
            // that may follow says what became of the turn.
            self.stop_said = Some(
                match answer {
                    WithdrawAnswer::Withdrawn => TAKEN_BACK,
                    WithdrawAnswer::NotQueued => LEFT_THE_QUEUE,
                    WithdrawAnswer::Unreached => STILL_QUEUED,
                    WithdrawAnswer::Failed => NOT_TAKEN_BACK,
                }
                .to_owned(),
            );
        }
        let mut effects = self.steer(now, |machine| machine.withdraw_answered(ticket, answer));
        effects.extend(self.leave_once_answered());
        effects
    }
}

/// What the answer to the user's stop says on the way out.
const COULD_NOT_STOP: &str =
    "Could not reach the backend to stop the turn; it may still be running.";
const NOTHING_RAN: &str = "Nothing was running.";
const TOO_EARLY: &str = "The stop came before the turn started; the turn may still run.";
const STOPPED: &str = "The turn was stopped.";
const TAKEN_BACK: &str =
    "The message was taken back out of the queue; the turn ahead of it keeps running.";
const LEFT_THE_QUEUE: &str = "The message was already picked up; its reply will be in the thread.";
const STILL_QUEUED: &str = "Could not take the message back; it is still queued on the backend.";
const NOT_TAKEN_BACK: &str = "Could not take the message back; it may still be queued.";

impl Busy {
    const fn new(id: MessageId, thread_id: String, message: String, sent: bool) -> Self {
        Self {
            id,
            thread_id,
            message,
            sent,
            saw_done: false,
            rejoining: false,
            refused: false,
            reading: false,
        }
    }
}
