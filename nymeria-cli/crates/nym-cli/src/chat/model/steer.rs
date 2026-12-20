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
    self, Level, Message, MessageId, Restored, Steering, StopAnswer, Ticket, WithdrawAnswer,
};
use nym_core::text::sanitize;
use nym_protocol::{Delivery, StopOutcome, StopStatus, Withdrawal};
use nym_render::status::{NoticeLevel, StatusNotice};

use super::attach::{Attached, pill};
use super::{Busy, Chat, Effect, NOTICE_TTL, Phase, TimedNotice};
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
    /// connection still opening, a message for the thread left still on its
    /// way, a question of this client's own open, a rewind out, or leaving.
    pub(super) fn held(&self) -> bool {
        self.phase != Phase::Ready
            || self.leaving.is_some()
            || self.switching.is_some()
            || self.linking.is_some()
            || self.asking()
            || self.rewinding.is_some()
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
    fn carried(&mut self, acts: Vec<steering::Effect>, now: Duration) -> Vec<Effect> {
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
                        Level::Info if warned => continue,
                        Level::Info => NoticeLevel::Info,
                        Level::Warning => {
                            warned = true;
                            NoticeLevel::Warning
                        }
                    };
                    // "Stopping..." and its kind stay up until an answer
                    // replaces them.
                    let until = (!text.ends_with("...")).then_some(now + NOTICE_TTL);
                    self.notice = Some(TimedNotice {
                        notice: StatusNotice { text, level },
                        until,
                    });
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
        let count = self.hand_back(texts);
        let Some(quitting) = &mut self.quitting else {
            return Vec::new();
        };
        quitting.returned += count;
        texts
            .iter()
            .filter(|text| self.composer.remember(text))
            .map(|text| Effect::Remember(text.clone()))
            .collect()
    }

    /// Echoes the message (its files as pills), opens its reply and starts
    /// the driver, which reads the files.
    fn start(&mut self, id: MessageId, message: String, now: Duration) -> Vec<Effect> {
        let Attached { typed, files } = self.attached.remove(&id).unwrap_or_else(|| Attached {
            typed: message.clone(),
            files: Vec::new(),
        });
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
        self.busy = Some(Busy::new(id, thread_id.clone(), typed, false));
        self.late_stop = false;
        vec![Effect::Send {
            id,
            request: TurnRequest {
                thread_id,
                message,
                claim_first,
                steered: false,
                files,
            },
        }]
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
        self.session.start_turn(&text, Vec::new(), now);
        self.busy = Some(Busy::new(id, thread_id, text, true));
        self.late_stop = false;
        let mut effects = Vec::new();
        for parsed in events {
            let update = if matches!(parsed.event, Event::TurnStarted { .. }) {
                TurnUpdate::Started(parsed)
            } else {
                TurnUpdate::Event(parsed)
            };
            effects.extend(self.turn(update, now));
        }
        if ended {
            let end = TurnEnd {
                delivery: Delivery::Answered,
            };
            effects.extend(self.turn(TurnUpdate::Ended(end), now));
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
                    self.note_in_transcript(&format!(
                        "A message for thread {} was not sent; it is back in the composer.",
                        sanitize(&steered.thread_id)
                    ));
                }
                Vec::new()
            }
            TurnUpdate::Oversized => {
                self.warn(
                    "The backend sent a message too large to read; it was skipped.",
                    now,
                );
                Vec::new()
            }
            TurnUpdate::Claimed | TurnUpdate::Rejoining { .. } | TurnUpdate::Rejoined => Vec::new(),
        }
    }

    /// The turn on screen has shown itself. A stop that found nothing
    /// running before it did is asked again now (deviation D74).
    pub(super) fn saw_event(&mut self, now: Duration) -> Vec<Effect> {
        let Some(busy) = &mut self.busy else {
            return Vec::new();
        };
        busy.saw_event = true;
        if !std::mem::take(&mut self.late_stop) {
            return Vec::new();
        }
        self.steer(now, Steering::stop_asked)
    }

    /// Asks the backend to stop whatever holds the thread: this client's
    /// turn, or (by `/stop` at rest) one started elsewhere, a scheduled task
    /// or another device's, which this build does not draw.
    pub(super) fn request_stop(&mut self, now: Duration) -> Vec<Effect> {
        if self.busy.is_none() && self.thread.is_none() {
            self.say("Nothing is running.", now);
            return Vec::new();
        }
        self.steer(now, Steering::stop_asked)
    }

    /// The backend answered the stop that carried `ticket` (`Err`: it could
    /// not be asked).
    pub fn stopped(
        &mut self,
        ticket: Ticket,
        answer: Result<StopOutcome, String>,
        now: Duration,
    ) -> Vec<Effect> {
        let mine = self.steering.stop_out() == Some(ticket);
        // This client's request may not have become a turn yet, so the stop
        // missed it: asked again when the turn shows itself (D74).
        let early = mine && self.busy.as_ref().is_some_and(|busy| !busy.saw_event);
        let answer = match answer {
            Ok(outcome) => {
                let idle = outcome.status == StopStatus::Idle;
                if mine {
                    self.late_stop = early && idle;
                }
                Some(StopAnswer {
                    idle: idle && !early,
                    restored: outcome
                        .restored_prompts
                        .into_iter()
                        .map(|prompt| Restored {
                            prompt_id: prompt.prompt_id.unwrap_or_default(),
                            text: prompt.text,
                        })
                        .collect(),
                })
            }
            Err(_) => {
                if mine {
                    self.late_stop = early;
                }
                None
            }
        };
        if mine && let Some(quitting) = &mut self.quitting {
            quitting.outcome = Some(
                match &answer {
                    None => {
                        "Could not reach the backend to stop the turn; it may still be running."
                    }
                    Some(_) if self.late_stop => {
                        "The stop came before the turn started; the turn may still run."
                    }
                    Some(answer) if answer.idle => "Nothing was running on the thread.",
                    Some(_) => "The turn was stopped.",
                }
                .to_owned(),
            );
        }
        let mut effects = self.steer(now, |machine| machine.stop_answered(ticket, answer));
        effects.extend(self.leave_once_answered());
        effects
    }

    /// The backend answered the withdrawal that carried `ticket` (`Err`: it
    /// could not be asked).
    pub fn withdrawn(
        &mut self,
        ticket: Ticket,
        answer: Result<Withdrawal, String>,
        now: Duration,
    ) -> Vec<Effect> {
        let answer = match answer {
            Ok(Withdrawal::Withdrawn) => WithdrawAnswer::Withdrawn,
            Ok(Withdrawal::NotQueued) => WithdrawAnswer::NotQueued,
            Err(_) => WithdrawAnswer::Failed,
        };
        if self.steering.stop_out() == Some(ticket)
            && let Some(quitting) = &mut self.quitting
        {
            // A stop asked while this client's request was queued behind
            // another client's turn (D107). Not queued any more: the stop
            // that follows answers.
            quitting.outcome = match answer {
                WithdrawAnswer::Withdrawn => Some(
                    "The message was taken back out of the queue; the turn ahead of it keeps \
                     running."
                        .to_owned(),
                ),
                WithdrawAnswer::NotQueued => None,
                WithdrawAnswer::Failed => Some(
                    "Could not take the message back; it is still queued on the server.".to_owned(),
                ),
            };
        }
        let mut effects = self.steer(now, |machine| machine.withdraw_answered(ticket, answer));
        effects.extend(self.leave_once_answered());
        effects
    }
}

impl Busy {
    const fn new(id: MessageId, thread_id: String, message: String, sent: bool) -> Self {
        Self {
            id,
            thread_id,
            message,
            sent,
            saw_event: false,
            saw_done: false,
            rejoining: false,
            refused: false,
        }
    }
}
