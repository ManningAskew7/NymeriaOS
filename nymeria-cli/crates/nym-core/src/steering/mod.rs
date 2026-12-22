//! Steering: what becomes of every message typed while a turn runs.
//!
//! The port of the Python client's `triggers/cli/steering.py`
//! (`SteeringQueue`) together with the parts of `repl_runtime.py` and
//! `app.py` that decide which messages go that way, the local queue, the
//! stop and the recall. One owner for both kinds of queued message, so
//! "each comes back to the composer at most once" has one place to hold:
//!
//! - **Sent**: a plain message typed while the turn on screen holds the
//!   thread goes to the backend at once ([`Effect::Send`], a second
//!   `POST /chat`). The running turn absorbs it at its next tool boundary,
//!   or it arrives past the last drain and runs as a turn of its own.
//! - **Waiting here**: a message with attachments or a leading `@` or `/`,
//!   anything typed behind one, anything typed while an earlier sent
//!   message is unanswered (one at a time: two in flight can race a turn's
//!   closing phase), and anything typed while no turn on screen is known to
//!   hold the thread. It runs as a turn of its own ([`Effect::Start`]) once
//!   nothing is ahead of it.
//!
//! Two streams report on every sent message, on separate connections and so
//! in either order: its own ([`Steering::queued_event`], narrowed by
//! [`QueueObserver`]) and the turn on screen ([`Steering::turn_event`]).
//! Each fact has one authority. "The transcript shows it" is the turn on
//! screen's alone (its `prompt_injected`): the message leaves the panel
//! then. "A turn absorbed it" can come from either. "The composer has it
//! back" happens here, once per message, whichever of a stop, a withdrawal
//! or the message's own stream reports it first, and never for a message a
//! turn picked up. Nothing queued when a stop was asked is ever sent.
//!
//! Pure: no I/O and no clock. Nothing here depends on time: a request that
//! never answers is ended by the protocol's own limits, which report it as
//! the end of its stream. Every input returns the effects to carry out, in
//! order; answers come back with the [`Ticket`] their request carried.

mod observer;
#[cfg(test)]
mod proptests;
#[cfg(test)]
mod tests;

use std::collections::{HashSet, VecDeque};

use observer::{Observed, QueueObserver};

use crate::event::{Event, Parsed, QueueKind, code};
use crate::pytext;
use crate::state::Outcome;

/// Why a message comes back, as the notice ends: "Message returned to the
/// composer: {reason}". The Python client's words.
const STOPPED: &str = "the turn was stopped.";
const TURN_ENDED: &str = "the turn ended before it could pick it up.";
const UNCONFIRMED: &str =
    "the turn ended without confirming it was delivered. Check the thread before resending.";
const DROPPED: &str =
    "the connection dropped before the backend confirmed it. Check the thread before resending.";
/// A withdrawal answered after a thread switch (this client's own reason).
const TAKEN_BACK: &str = "it was taken back out of the queue.";
/// The notice of a stop the backend took when nothing came back with it.
/// It says nothing once the turn it stopped is over, so the session takes
/// it down then.
pub const STOP_REQUESTED: &str = "Stop requested.";
/// The notice a recall shows while its withdrawals are out. The machine says
/// nothing more when nothing came back and nothing is left queued, so the
/// session takes it down then.
pub const RECALLING: &str = "Taking queued messages back...";
/// The request on screen left the queue before it could be withdrawn, and
/// this client stops nothing for it.
const PICKED_UP: &str = "Already picked up: its reply will be in the thread.";

/// One message submitted to the machine.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct MessageId(u64);

/// Ties an answer to the request it answers ([`Effect::Withdraw`],
/// [`Effect::Stop`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct Ticket(u64);

/// A message typed into the composer.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Message {
    /// What is sent, and what the queued panel lists (`@file` tokens
    /// already taken out).
    pub text: String,
    /// What comes back to the composer while it still waits here: the line
    /// as typed, `@file` tokens kept, so a resend carries its files.
    pub typed: String,
    /// It carries files, which the backend's queue cannot hold.
    pub attachments: bool,
}

impl Message {
    /// A plain message, typed as sent.
    #[must_use]
    pub fn new(text: &str) -> Self {
        Self {
            text: text.to_owned(),
            typed: text.to_owned(),
            attachments: false,
        }
    }

    /// Whether the backend's queue can carry it into a running turn: text
    /// only, and not a leading `@` (the backend may dispatch it to another
    /// thread) or `/` (a command, which the session sends as its own turn).
    fn steerable(&self) -> bool {
        let lead = self.text.trim_start_matches(pytext::is_space);
        !self.attachments && !lead.starts_with('@') && !lead.starts_with('/')
    }
}

/// A notice's level.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Level {
    Info,
    Warning,
}

/// A prompt a stop's answer took out of the queue.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Restored {
    /// Empty when the backend named none.
    pub prompt_id: String,
    pub text: String,
}

/// The backend's answer to [`Effect::Stop`].
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct StopAnswer {
    /// Nothing was running on the thread.
    pub idle: bool,
    /// Every user prompt it took out of the queue: this client's and
    /// other clients' (they come back too: losing text is worse than
    /// showing it twice).
    pub restored: Vec<Restored>,
}

/// The backend's answer to [`Effect::Withdraw`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum WithdrawAnswer {
    /// It was still queued and is out now, unread.
    Withdrawn,
    /// No longer queued (`prompt_not_queued`): a turn or a stop took it,
    /// and its own stream says which.
    NotQueued,
    /// The request did not reach the backend: it is still queued.
    Unreached,
    /// Any other failure: the request may have arrived, so nobody can say
    /// whether it is still queued.
    Failed,
}

/// What the session does for the machine.
#[derive(Clone, Debug, PartialEq)]
pub enum Effect {
    /// Start a turn for this message on the thread: echo it, send it,
    /// render its stream (its events go to [`Steering::turn_event`], its
    /// end to [`Steering::turn_ended`]).
    Start { id: MessageId, text: String },
    /// Send this message into the running turn: a second `POST /chat` to
    /// `thread_id`, never echoed. Every event of its stream goes to
    /// [`Steering::queued_event`], `turn_started` included, and its end to
    /// [`Steering::queued_end`].
    Send {
        id: MessageId,
        thread_id: String,
        text: String,
    },
    /// `DELETE /threads/{thread_id}/queue/{prompt_id}`; the answer goes to
    /// [`Steering::withdraw_answered`].
    Withdraw {
        ticket: Ticket,
        thread_id: String,
        prompt_id: String,
    },
    /// `POST /threads/{thread_id}/stop`; the answer (`None` when it could
    /// not be asked) goes to [`Steering::stop_answered`].
    Stop { ticket: Ticket, thread_id: String },
    /// Put these texts back in the composer, below its draft, oldest first
    /// (trimmed, none blank).
    HandBack { texts: Vec<String> },
    /// Show this in the status bar.
    Notice { level: Level, text: String },
    /// A sent message became a turn of its own and is rendered now: echo
    /// `text`, then `events` (its stream so far) as the turn on screen,
    /// then the rest of its stream. `ended`: its stream is over already,
    /// so the turn ends after `events`. From here its events and end go to
    /// [`Steering::turn_event`] and [`Steering::turn_ended`].
    Render {
        id: MessageId,
        text: String,
        events: Vec<Parsed>,
        ended: bool,
    },
    /// Stop reading this request's stream once it has reached the server:
    /// it stays with the turn on the thread left.
    LetGo { id: MessageId },
}

/// One row of the queued panel.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Row<'a> {
    pub id: MessageId,
    pub text: &'a str,
    /// Sent to the backend; otherwise it waits here.
    pub sent: bool,
}

/// A message sent into a running turn (Python's `SteeredPrompt`).
#[derive(Clone, Debug)]
struct Sent {
    id: MessageId,
    text: String,
    thread_id: String,
    observer: QueueObserver,
    /// In the queued panel (Python's `_pending`).
    listed: bool,
    /// A stop's own stream restore arrived while this client's stop is out:
    /// the stop's answer reports it (Python's `_stopped_unreported`).
    parked: bool,
    /// A thread switch left it with the turn it was sent into.
    let_go: bool,
    /// Its stream is over.
    ended: bool,
    /// Rendered as a turn of its own: the session has its stream now.
    rendered: bool,
    /// The backend has said what it is: queued, a turn, or refused.
    answered: bool,
    prompt_id: String,
    queue_thread_id: String,
    /// A turn picked it up.
    absorbed: bool,
    /// A withdrawal found the backend no longer queues it, and its own
    /// stream has yet to say what took it out.
    left_queue: bool,
    handed_back: bool,
    /// Its stream died after the receipt; the backend may still hold it.
    observer_lost: bool,
    /// Its stream died before any receipt and it came back for that: a
    /// stop's answer that names its text with an id no message claims is
    /// this message, already returned.
    unseen: bool,
    /// This client asked to stop the turn it was sent into.
    stop_requested: bool,
    /// It took the thread after that stop: a stop for its turn is out, and
    /// its stream has not shown yet whether anything of it ran.
    halting: bool,
    /// A recall's withdrawal for it is out.
    recalling: bool,
    /// Its own stream said a withdrawal took it out.
    withdrawn: bool,
    /// It took the thread: `turn` holds that turn's events until rendered.
    promoted: bool,
    turn: Vec<Parsed>,
}

impl Sent {
    fn new(id: MessageId, text: String, thread_id: String) -> Self {
        Self {
            id,
            text,
            thread_id,
            observer: QueueObserver::default(),
            listed: true,
            parked: false,
            let_go: false,
            ended: false,
            rendered: false,
            answered: false,
            prompt_id: String::new(),
            queue_thread_id: String::new(),
            absorbed: false,
            left_queue: false,
            handed_back: false,
            observer_lost: false,
            unseen: false,
            stop_requested: false,
            halting: false,
            recalling: false,
            withdrawn: false,
            promoted: false,
            turn: Vec::new(),
        }
    }

    /// Whether the backend may still hold it unread in its queue.
    fn still_queued(&self) -> bool {
        self.listed
            && !self.prompt_id.is_empty()
            && !self.promoted
            && !(self.absorbed || self.left_queue || self.handed_back)
    }
}

/// A message waiting here.
#[derive(Clone, Debug)]
struct Waiting {
    id: MessageId,
    text: String,
    typed: String,
    steerable: bool,
}

/// The turn on screen.
#[derive(Clone, Debug)]
struct Screen {
    thread_id: String,
    /// The message it answers, as typed (its `@file` tokens kept): what
    /// comes back when its request is withdrawn.
    text: String,
    /// Its stream said its request took the thread (`turn_started`, not
    /// after `dispatched`): the turn a message sent now queues behind.
    holds: bool,
    dispatched: bool,
    /// Its own request is queued behind another client's turn: its prompt
    /// id and the queue that holds it.
    queued: Option<(String, String)>,
    /// The user's stop came before its request took the thread (a
    /// withdrawal found it gone from the queue, or the stop found nothing
    /// running): stop it once it takes the thread (`turn_started`). The
    /// turn ahead picking the request up cancels it.
    stop_wanted: bool,
    /// The stop out was asked before its request took the thread, so an
    /// answer that found nothing running came too early (deviation D74).
    stop_early: bool,
    /// A turn this client did not start ([`Steering::watched`]).
    watched: bool,
}

impl Screen {
    fn new(thread_id: String, text: String) -> Self {
        Self {
            thread_id,
            text,
            holds: false,
            dispatched: false,
            queued: None,
            stop_wanted: false,
            stop_early: false,
            watched: false,
        }
    }
}

/// What a withdrawal is for.
#[derive(Clone, Debug)]
enum Purpose {
    Recall(MessageId),
    TakeBack(MessageId),
    /// The turn on screen's own request, queued behind another turn.
    Own(String),
}

/// The turn on screen ended: what it left is being settled (Python's
/// `next_turn`).
#[derive(Clone, Debug)]
struct Settle {
    outcome: Outcome,
    /// Messages its end stranded in the queue, taken back one at a time.
    take_back: Option<TakeBack>,
}

#[derive(Clone, Debug)]
struct TakeBack {
    queue: VecDeque<MessageId>,
    out: Option<Ticket>,
}

/// Down: everything queued back to the composer.
#[derive(Clone, Debug)]
struct Recall {
    /// The sent messages listed at the key press, oldest first.
    snapshot: Vec<MessageId>,
    /// The messages waiting here at the key press.
    waiting_here: Vec<MessageId>,
    next: usize,
    out: Option<Ticket>,
    /// Sent messages on their way back, by any route, while it is out,
    /// with their texts.
    returned: Vec<(MessageId, String)>,
    /// Why those that did not come back by a withdrawal came back: said
    /// once the recall is over, so a warning to check the thread survives.
    reasons: Vec<String>,
    /// How many withdrawals failed, and whether all of them for want of a
    /// way to the backend ([`WithdrawAnswer::Unreached`]).
    failed: usize,
    all_unreached: bool,
}

/// The steering machine: see the module documentation.
#[derive(Clone, Debug)]
pub struct Steering {
    /// The thread the session shows: messages go there.
    thread_id: String,
    next: u64,
    screen: Option<Screen>,
    settle: Option<Settle>,
    /// The last turn ended stopped or failed, and what waited behind it has
    /// not been dealt with yet (deviation D72: it comes back, unsent).
    failed_turn: bool,
    sent: Vec<Sent>,
    waiting: Vec<Waiting>,
    /// The turn on screen is being stopped: nothing more is sent into it.
    paused: bool,
    /// This client's stop is out.
    stop: Option<Ticket>,
    /// Stops for a turn a sent message became after that stop.
    late_stops: Vec<(Ticket, MessageId)>,
    /// Stops asked for a thread since left: their answers still return
    /// what they took out of the queue.
    stale_stops: Vec<Ticket>,
    withdrawals: Vec<(Ticket, Purpose)>,
    /// A stop asked while the turn on screen's own request was only queued
    /// became this withdrawal.
    own_withdrawal: Option<Ticket>,
    recall: Option<Recall>,
    /// Prompt ids whose text is back in the composer, and prompt ids a
    /// turn on screen showed absorbed: reports that reach this client ahead
    /// of, or apart from, the message they belong to.
    restored_ids: HashSet<String>,
    shown_ids: HashSet<String>,
    /// Prompts a stop's answer returned that no message here has claimed:
    /// another client's, or one of ours whose receipt is still on the wire.
    unclaimed: Vec<Restored>,
    /// The session cannot start a turn now (not connected, switching,
    /// signing in): what waits here stays.
    held: bool,
    /// Something a waiting message may be sent on changed (Python's
    /// `on_change`).
    changed: bool,
    effects: Vec<Effect>,
}

impl Steering {
    /// The machine for a session whose messages go to `thread_id` (the
    /// open thread, or the one the first message will claim).
    #[must_use]
    pub fn new(thread_id: &str) -> Self {
        Self {
            thread_id: thread_id.to_owned(),
            next: 0,
            screen: None,
            settle: None,
            failed_turn: false,
            sent: Vec::new(),
            waiting: Vec::new(),
            paused: false,
            stop: None,
            late_stops: Vec::new(),
            stale_stops: Vec::new(),
            withdrawals: Vec::new(),
            own_withdrawal: None,
            recall: None,
            restored_ids: HashSet::new(),
            shown_ids: HashSet::new(),
            unclaimed: Vec::new(),
            held: false,
            changed: false,
            effects: Vec::new(),
        }
    }

    /// The queued panel, in delivery order: sent messages first (they are
    /// older), then those waiting here.
    #[must_use]
    pub fn rows(&self) -> Vec<Row<'_>> {
        let sent = self.sent.iter().filter(|s| s.listed).map(|s| Row {
            id: s.id,
            text: &s.text,
            sent: true,
        });
        let waiting = self.waiting.iter().map(|w| Row {
            id: w.id,
            text: &w.text,
            sent: false,
        });
        sent.chain(waiting).collect()
    }

    /// How many messages are queued (the status bar's count, and whether
    /// Down recalls).
    #[must_use]
    pub fn count(&self) -> usize {
        self.sent.iter().filter(|s| s.listed).count() + self.waiting.len()
    }

    /// A turn is on screen, or the one that ended is still being settled:
    /// the prompt reads as busy.
    #[must_use]
    pub fn busy(&self) -> bool {
        self.screen.is_some() || self.settle.is_some()
    }

    /// The ticket of the stop the user asked for, while its answer is out:
    /// the [`Effect::Stop`], or the [`Effect::Withdraw`] a stop became
    /// (deviation D107). A stop asked for a thread since left is not it.
    #[must_use]
    pub const fn stop_out(&self) -> Option<Ticket> {
        match self.stop {
            Some(ticket) => Some(ticket),
            None => self.own_withdrawal,
        }
    }

    /// The user's stop is not out, but is still to be sent: it goes when
    /// the turn on screen takes the thread (deviations D74, D107).
    #[must_use]
    pub fn stop_wanted(&self) -> bool {
        self.screen
            .as_ref()
            .is_some_and(|screen| screen.stop_wanted)
    }

    /// Whether a message a turn took in is one this client sent into it, by
    /// the id it was queued under. One whose receipt is still on its way
    /// here is known by its `text`.
    #[must_use]
    pub fn sent_from_here(&self, prompt_id: &str, text: &str) -> bool {
        self.sent.iter().any(|sent| {
            if sent.answered {
                !prompt_id.is_empty() && sent.prompt_id == prompt_id
            } else {
                sent.text == text
            }
        })
    }

    /// The session can (`false`) or cannot (`true`) start a turn now. While
    /// held nothing is sent either, not even into the turn on screen: the
    /// thread or the turn the session shows may be about to change. What
    /// waited goes on when the hold is let go.
    pub fn hold(&mut self, held: bool) -> Vec<Effect> {
        self.changed |= self.held && !held;
        self.held = held;
        self.finish()
    }

    /// A message was submitted: started now when nothing runs, sent into
    /// the running turn when it can go that way, else kept here.
    pub fn submit(&mut self, message: Message) -> (MessageId, Vec<Effect>) {
        let id = self.new_id();
        let steerable = message.steerable();
        if self.waiting.is_empty() && self.can_steer(steerable) {
            self.send(id, message.text);
        } else {
            self.waiting.push(Waiting {
                id,
                text: message.text,
                typed: message.typed,
                steerable,
            });
        }
        (id, self.finish())
    }

    /// An event of the turn on screen's stream (`turn_started` included).
    pub fn turn_event(&mut self, event: &Event) -> Vec<Effect> {
        let Some(screen) = self.screen.as_mut() else {
            return self.finish();
        };
        let mut stop_now = false;
        let mut stop_dropped = false;
        let mut injected: Option<&[String]> = None;
        match event {
            Event::Dispatched { .. } => screen.dispatched = true,
            Event::TurnStarted { .. } if !screen.dispatched => {
                screen.holds = true;
                screen.queued = None;
                stop_now = std::mem::take(&mut screen.stop_wanted);
            }
            Event::PromptQueue {
                kind: QueueKind::PromptQueued,
                prompt_id,
                queue_thread_id,
                ..
            } if !screen.holds && !prompt_id.is_empty() => {
                let queue = if queue_thread_id.is_empty() {
                    screen.thread_id.clone()
                } else {
                    queue_thread_id.clone()
                };
                screen.queued = Some((prompt_id.clone(), queue));
            }
            Event::PromptQueue {
                kind: QueueKind::PromptInjected,
                prompt_ids,
                ..
            } => {
                // Its own request picked up by the turn it waited behind:
                // that turn now works on it, so a stop stops that turn.
                if screen
                    .queued
                    .as_ref()
                    .is_some_and(|(own, _)| prompt_ids.contains(own))
                {
                    screen.queued = None;
                    stop_dropped = std::mem::take(&mut screen.stop_wanted);
                }
                injected = Some(prompt_ids);
            }
            _ => {}
        }
        if let Some(prompt_ids) = injected {
            self.note_injected(prompt_ids);
        }
        if stop_dropped {
            // The bar may still promise that stop.
            self.notice(Level::Info, PICKED_UP);
        }
        if stop_now {
            self.stop_now();
        }
        self.finish()
    }

    /// The turn on screen is over (its stream ended), with the outcome the
    /// session's reducer gave it.
    pub fn turn_ended(&mut self, outcome: Outcome) -> Vec<Effect> {
        if self.screen.take().is_some() {
            self.settle = Some(Settle {
                outcome,
                take_back: None,
            });
        }
        self.finish()
    }

    /// A turn this client did not start is on screen on `thread_id` (D136): it
    /// holds the thread, so a plain message is sent into it and listed, a stop
    /// stops it, and what cannot go that way waits for its end
    /// ([`Steering::watched_ended`]). While a turn is on screen or being
    /// settled it changes nothing: what is typed then waits and starts a turn
    /// of its own, which queues behind it. A turn on another thread than the
    /// one messages go to changes nothing either: the session names the thread
    /// first ([`Steering::thread_switched`], [`Steering::thread_named`]), so
    /// nothing is ever sent or stopped on a thread the screen does not show.
    pub fn watched(&mut self, thread_id: &str) -> Vec<Effect> {
        if thread_id == self.thread_id && !self.busy() {
            let mut screen = Screen::new(self.thread_id.clone(), String::new());
            screen.holds = true;
            screen.watched = true;
            self.screen = Some(screen);
            self.turn_started();
            self.changed = true;
        }
        self.finish()
    }

    /// The turn of [`Steering::watched`] is over on screen, with the outcome
    /// the session's reducer gave it; another turn on screen is not it.
    pub fn watched_ended(&mut self, outcome: Outcome) -> Vec<Effect> {
        if self.screen.as_ref().is_some_and(|screen| screen.watched) {
            return self.turn_ended(outcome);
        }
        self.finish()
    }

    /// An event of a sent message's own stream.
    pub fn queued_event(&mut self, id: MessageId, parsed: &Parsed) -> Vec<Effect> {
        let Some(index) = self.index(id) else {
            return self.finish();
        };
        let item = &mut self.sent[index];
        if item.rendered || item.let_go {
            return self.finish();
        }
        let Some(observed) = item.observer.accept(&parsed.event) else {
            return self.finish();
        };
        if item.promoted {
            item.turn.push(parsed.clone());
            if item.halting {
                self.halting(index, &parsed.event);
            }
        } else {
            match observed {
                Observed::Failed { code, content } => self.failed(index, &code, &content),
                Observed::TookThread => self.took_the_thread(index, parsed),
                Observed::Receipt {
                    prompt_id,
                    queue_thread_id,
                } => self.receipt(index, prompt_id, queue_thread_id),
                Observed::PickedUp => self.sent[index].absorbed = true,
                // After a halted turn came back: nothing of it is shown.
                Observed::Turn => {}
            }
        }
        self.answer(index);
        self.finish()
    }

    /// A sent message's own stream is over.
    pub fn queued_end(&mut self, id: MessageId) -> Vec<Effect> {
        let Some(index) = self.index(id) else {
            return self.finish();
        };
        if !(self.sent[index].rendered || self.sent[index].let_go) {
            if let Some(Observed::Failed { code, content }) = self.sent[index].observer.finish() {
                self.failed(index, &code, &content);
            }
            // Ended with no stop reaching it: whatever it did is shown.
            self.sent[index].halting = false;
            self.answer(index);
        }
        self.sent[index].ended = true;
        self.finish()
    }

    /// Ctrl+C, Escape or `/stop`. A repeat while a stop is out is
    /// swallowed. While the turn on screen's own request is only queued
    /// behind another client's turn, that request is withdrawn instead and
    /// the other turn keeps running (deviation D107).
    pub fn stop_asked(&mut self) -> Vec<Effect> {
        if self.stop.is_some() || self.own_withdrawal.is_some() {
            return self.finish();
        }
        let own = self
            .screen
            .as_ref()
            .filter(|screen| !screen.holds)
            .and_then(|screen| {
                screen
                    .queued
                    .clone()
                    .map(|queued| (queued, screen.text.clone()))
            });
        match own {
            Some(((prompt_id, thread_id), text)) => {
                let ticket = self.new_ticket();
                self.withdrawals.push((ticket, Purpose::Own(text)));
                self.own_withdrawal = Some(ticket);
                self.notice(Level::Info, "Taking the message back out of the queue...");
                self.effects.push(Effect::Withdraw {
                    ticket,
                    thread_id,
                    prompt_id,
                });
            }
            None => self.stop_now(),
        }
        self.finish()
    }

    /// The backend answered a stop (`None`: it could not be asked).
    pub fn stop_answered(&mut self, ticket: Ticket, answer: Option<StopAnswer>) -> Vec<Effect> {
        if self.stop == Some(ticket) {
            self.finish_stop(answer);
        } else if let Some(at) = self.late_stops.iter().position(|(t, _)| *t == ticket) {
            let (_, id) = self.late_stops.remove(at);
            self.late_stop_answered(id, answer);
        } else if let Some(at) = self.stale_stops.iter().position(|t| *t == ticket) {
            self.stale_stops.remove(at);
            self.returned_late(answer);
        }
        self.finish()
    }

    /// The backend answered a withdrawal.
    pub fn withdraw_answered(&mut self, ticket: Ticket, answer: WithdrawAnswer) -> Vec<Effect> {
        let Some(at) = self.withdrawals.iter().position(|(t, _)| *t == ticket) else {
            return self.finish();
        };
        let (_, purpose) = self.withdrawals.remove(at);
        match purpose {
            Purpose::TakeBack(id) => {
                let current = self
                    .settle
                    .as_mut()
                    .and_then(|settle| settle.take_back.as_mut())
                    .filter(|take_back| take_back.out == Some(ticket));
                match current {
                    Some(take_back) => {
                        take_back.out = None;
                        self.took_back(id, answer);
                    }
                    None => self.withdrawn_after_switch(id, answer),
                }
            }
            Purpose::Recall(id) => {
                let current = self
                    .recall
                    .as_mut()
                    .filter(|recall| recall.out == Some(ticket));
                match current {
                    Some(recall) => {
                        recall.out = None;
                        recall.next += 1;
                        self.recalled(id, answer);
                    }
                    None => self.withdrawn_after_switch(id, answer),
                }
            }
            Purpose::Own(text) => self.own_withdrawn(ticket, text, answer),
        }
        self.finish()
    }

    /// Whether [`Self::recall_asked`] brings anything back now.
    pub fn can_recall(&self) -> bool {
        self.recall.is_none() && self.stop.is_none() && self.count() > 0
    }

    /// Down with something queued: everything queued comes back to the
    /// composer, what the backend holds withdrawn first. Ignored while a
    /// recall or a stop (which returns the whole queue itself) is out.
    pub fn recall_asked(&mut self) -> Vec<Effect> {
        if !self.can_recall() {
            return self.finish();
        }
        self.notice(Level::Info, RECALLING);
        self.recall = Some(Recall {
            snapshot: self
                .sent
                .iter()
                .filter(|s| s.listed)
                .map(|s| s.id)
                .collect(),
            waiting_here: self.waiting.iter().map(|w| w.id).collect(),
            next: 0,
            out: None,
            returned: Vec::new(),
            reasons: Vec::new(),
            failed: 0,
            all_unreached: true,
        });
        self.finish()
    }

    /// The session now shows `thread_id`. What waited here comes back (it
    /// was typed for the thread left, deviation D95); messages sent into
    /// the turn left stay queued with it and are let go (deviation D106).
    /// Answers still out keep returning what they take out of a queue.
    pub fn thread_switched(&mut self, thread_id: &str) -> Vec<Effect> {
        if thread_id == self.thread_id {
            return self.finish();
        }
        self.thread_id = thread_id.to_owned();
        // What a recall had gathered comes back now; a withdrawal of it
        // still out returns its own text when answered.
        let (mut texts, reasons) = match self.recall.take() {
            Some(recall) => (Self::gathered(&recall), recall.reasons),
            None => (Vec::new(), Vec::new()),
        };
        for index in 0..self.sent.len() {
            if std::mem::take(&mut self.sent[index].parked) && !self.sent[index].handed_back {
                self.mark_handed_back(index);
                texts.push(self.sent[index].text.clone());
            }
        }
        texts.extend(self.waiting.drain(..).map(|w| w.typed));
        let mut stays = 0;
        for index in 0..self.sent.len() {
            let item = &mut self.sent[index];
            if item.listed {
                item.listed = false;
                stays += 1;
            }
            // One back in the composer is settled: its stream ends here.
            if !item.ended && !item.rendered && !item.let_go && !item.handed_back {
                item.let_go = true;
                self.effects.push(Effect::LetGo { id: item.id });
            }
        }
        self.screen = None;
        self.settle = None;
        self.own_withdrawal = None;
        self.failed_turn = false;
        self.paused = false;
        self.stale_stops.extend(self.stop.take());
        self.stale_stops
            .extend(self.late_stops.drain(..).map(|(ticket, _)| ticket));
        let count = self.hand_back_texts(texts);
        if count > 0 {
            self.notice(Level::Info, &returned_line(count));
        }
        for reason in reasons {
            self.notice(
                Level::Warning,
                &format!("Message returned to the composer: {reason}"),
            );
        }
        if stays > 0 {
            let line = if stays == 1 {
                "1 queued message stays with the turn on the thread left; its reply will be in that thread."
                    .to_owned()
            } else {
                format!(
                    "{stays} queued messages stay with the turn on the thread left; their replies will be in that thread."
                )
            };
            self.notice(Level::Info, &line);
        }
        self.finish()
    }

    /// The thread the session's messages go to has a name now, and nothing
    /// was typed for another: the thread the launch's connection opened.
    /// What waits here stays and goes there, unlike after
    /// [`Steering::thread_switched`].
    pub fn thread_named(&mut self, thread_id: &str) -> Vec<Effect> {
        thread_id.clone_into(&mut self.thread_id);
        self.finish()
    }

    // Internals, in the order of a message's life.

    fn new_id(&mut self) -> MessageId {
        self.next += 1;
        MessageId(self.next)
    }

    fn new_ticket(&mut self) -> Ticket {
        self.next += 1;
        Ticket(self.next)
    }

    fn index(&self, id: MessageId) -> Option<usize> {
        self.sent.iter().position(|s| s.id == id)
    }

    fn listed(&self) -> impl Iterator<Item = &Sent> {
        self.sent.iter().filter(|s| s.listed)
    }

    /// A sent message has not been told yet what the backend made of it.
    fn unanswered(&self) -> bool {
        self.listed().any(|s| !s.answered)
    }

    fn can_steer(&self, steerable: bool) -> bool {
        steerable
            && !self.held
            && !self.paused
            && self.recall.is_none()
            && !self.unanswered()
            && self
                .screen
                .as_ref()
                .is_some_and(|screen| screen.holds && screen.thread_id == self.thread_id)
    }

    fn send(&mut self, id: MessageId, text: String) {
        let thread_id = self
            .screen
            .as_ref()
            .map_or_else(|| self.thread_id.clone(), |screen| screen.thread_id.clone());
        self.effects.push(Effect::Send {
            id,
            thread_id: thread_id.clone(),
            text: text.clone(),
        });
        self.sent.push(Sent::new(id, text, thread_id));
        self.changed = true;
    }

    fn start(&mut self, id: MessageId, text: String, typed: String) {
        self.screen = Some(Screen::new(self.thread_id.clone(), typed));
        self.turn_started();
        self.effects.push(Effect::Start { id, text });
    }

    /// A turn starts rendering: what belonged to the previous one is over.
    fn turn_started(&mut self) {
        self.paused = false;
        self.failed_turn = false;
        if self.listed().all(|s| s.answered) {
            // Every message sent so far knows its id: nothing left to
            // match. `restored_ids` stays: a late turn's stop can still be
            // out, and its answer is matched against it.
            self.shown_ids.clear();
            self.unclaimed.clear();
        }
        let referenced: HashSet<MessageId> = self
            .withdrawals
            .iter()
            .filter_map(|(_, purpose)| match purpose {
                Purpose::Recall(id) | Purpose::TakeBack(id) => Some(*id),
                Purpose::Own(_) => None,
            })
            .chain(self.late_stops.iter().map(|(_, id)| *id))
            .collect();
        self.sent.retain(|s| {
            s.listed
                || s.parked
                || s.unseen
                || !(s.ended || s.rendered || s.let_go)
                || referenced.contains(&s.id)
        });
    }

    fn answer(&mut self, index: usize) {
        if !self.sent[index].answered {
            self.sent[index].answered = true;
            // The next message waiting here may go now.
            self.changed = true;
        }
    }

    fn receipt(&mut self, index: usize, prompt_id: String, queue_thread_id: String) {
        let item = &mut self.sent[index];
        item.queue_thread_id = queue_thread_id;
        if self.restored_ids.contains(&prompt_id) {
            // A stop's answer named it first: its text is in the composer.
            item.handed_back = true;
            self.unclaimed
                .retain(|prompt| prompt.prompt_id != prompt_id);
            item.prompt_id = prompt_id;
            self.drop_row(index);
        } else if self.shown_ids.contains(&prompt_id) {
            // The turn on screen was ahead: the transcript shows it.
            item.absorbed = true;
            item.prompt_id = prompt_id;
            self.drop_row(index);
        } else {
            item.prompt_id = prompt_id;
        }
    }

    /// Too late to be absorbed, it became a turn of its own.
    fn took_the_thread(&mut self, index: usize, parsed: &Parsed) {
        let item = &mut self.sent[index];
        item.promoted = true;
        item.turn.push(parsed.clone());
        if item.stop_requested {
            // The stop overtook it on the wire and found nothing to take
            // back; then the stopped turn let go of the thread. Stop this
            // turn as well; its stream says whether that came in time.
            item.halting = true;
            let (id, thread_id) = (item.id, item.thread_id.clone());
            let ticket = self.new_ticket();
            self.late_stops.push((ticket, id));
            self.effects.push(Effect::Stop { ticket, thread_id });
        }
    }

    /// An event of a turn that started after the stop meant to catch it.
    fn halting(&mut self, index: usize, event: &Event) {
        match event {
            // Some of it ran before the stop got there: it is shown as the
            // stopped turn it is.
            Event::Response { .. } | Event::ToolCall { .. } | Event::ToolResult { .. } => {
                self.sent[index].halting = false;
            }
            Event::Error { code, .. } if code == code::CANCELLED => {
                let item = &mut self.sent[index];
                item.halting = false;
                item.promoted = false;
                item.turn.clear();
                self.hand_back(index, STOPPED);
            }
            _ => {}
        }
    }

    /// Its stream ended it before any turn picked it up.
    fn failed(&mut self, index: usize, error: &str, content: &str) {
        let item = &mut self.sent[index];
        if item.handed_back || item.absorbed {
            return;
        }
        if error == code::WITHDRAWN && item.recalling {
            // The recall whose request is out reports it, in order with
            // the rest.
            item.withdrawn = true;
            return;
        }
        if error == code::QUEUE_OBSERVER_LOST && !item.prompt_id.is_empty() && !item.left_queue {
            // Only the view is gone; the backend may still hold it. The
            // turn's stream reports its pickup and a stop its restore; the
            // turn's end takes it back when neither came.
            item.observer_lost = true;
            return;
        }
        let reason = if error == code::RESTORED {
            // Whoever stopped the turn, it is winding down now.
            self.paused = true;
            if self.stop.is_some() {
                // This client's stop is out: its answer reports it.
                self.sent[index].parked = true;
                self.drop_row(index);
                return;
            }
            STOPPED.to_owned()
        } else if error != code::QUEUE_OBSERVER_LOST {
            if content.is_empty() { error } else { content }.to_owned()
        } else if !item.prompt_id.is_empty() {
            UNCONFIRMED.to_owned()
        } else if let Some(at) = self.unclaimed.iter().position(|p| p.text == item.text) {
            // A stop's answer returned it before its receipt could say so.
            let prompt = self.unclaimed.remove(at);
            self.sent[index].prompt_id = prompt.prompt_id;
            self.mark_handed_back(index);
            return;
        } else {
            item.unseen = true;
            DROPPED.to_owned()
        };
        self.hand_back(index, &reason);
    }

    /// The text goes back once: a withdrawal and the stream of the message
    /// it withdrew both end up here, in either order.
    fn hand_back(&mut self, index: usize, reason: &str) {
        if !self.sent[index].handed_back {
            self.mark_handed_back(index);
            if let Some(recall) = self.recall.as_mut() {
                // The recall out returns it with the rest, in order, and
                // says why after its own line.
                recall
                    .returned
                    .push((self.sent[index].id, self.sent[index].text.clone()));
                if !recall.reasons.iter().any(|known| known == reason) {
                    recall.reasons.push(reason.to_owned());
                }
                return;
            }
            let text = self.sent[index].text.clone();
            self.hand_back_texts(vec![text]);
        }
        self.notice(
            Level::Warning,
            &format!("Message returned to the composer: {reason}"),
        );
    }

    /// Its text is on its way to the composer: no later report repeats it.
    fn mark_handed_back(&mut self, index: usize) {
        let item = &mut self.sent[index];
        item.handed_back = true;
        if !item.prompt_id.is_empty() {
            self.restored_ids.insert(item.prompt_id.clone());
        }
        self.drop_row(index);
    }

    fn drop_row(&mut self, index: usize) {
        if std::mem::take(&mut self.sent[index].listed) {
            self.changed = true;
        }
    }

    /// The turn on screen absorbed these prompts: the transcript shows
    /// them.
    fn note_injected(&mut self, prompt_ids: &[String]) {
        self.shown_ids
            .extend(prompt_ids.iter().filter(|id| !id.is_empty()).cloned());
        for index in 0..self.sent.len() {
            let item = &self.sent[index];
            if item.listed && !item.prompt_id.is_empty() && prompt_ids.contains(&item.prompt_id) {
                self.sent[index].absorbed = true;
                self.drop_row(index);
            }
        }
    }

    fn stop_now(&mut self) {
        self.notice(Level::Info, "Stopping...");
        self.paused = true;
        for item in self.sent.iter_mut().filter(|s| s.listed) {
            item.stop_requested = true;
        }
        let thread_id = match self.screen.as_mut() {
            Some(screen) => {
                // This stop covers one that was wanted.
                screen.stop_wanted = false;
                screen.stop_early = !screen.holds && !screen.dispatched;
                screen.thread_id.clone()
            }
            None => self.thread_id.clone(),
        };
        let ticket = self.new_ticket();
        self.stop = Some(ticket);
        self.effects.push(Effect::Stop { ticket, thread_id });
    }

    /// This client's stop answered: everything it found queued, and
    /// everything waiting here, comes back; nothing is sent. One asked
    /// before the turn on screen took the thread that found nothing running
    /// (or could not be asked) came too early: it goes again once the turn
    /// has the thread (deviation D74).
    fn finish_stop(&mut self, answer: Option<StopAnswer>) {
        self.stop = None;
        let found_nothing = answer.as_ref().is_none_or(|answer| answer.idle);
        let (mut again, mut retried) = (false, false);
        if let Some(screen) = self.screen.as_mut()
            && std::mem::take(&mut screen.stop_early)
            && found_nothing
        {
            retried = true;
            if screen.holds {
                again = true;
            } else {
                screen.stop_wanted = true;
            }
        }
        let (outcome, level) = match &answer {
            None => (
                "Could not reach the backend to stop the turn",
                Level::Warning,
            ),
            Some(answer) if answer.idle && !retried => {
                ("Nothing is running on this thread", Level::Info)
            }
            Some(_) => (STOP_REQUESTED.trim_end_matches('.'), Level::Info),
        };
        let restored = answer.map(|answer| answer.restored).unwrap_or_default();
        let mut texts = self.returned_by_stop(&restored);
        for index in 0..self.sent.len() {
            if std::mem::take(&mut self.sent[index].parked) && !self.sent[index].handed_back {
                self.mark_handed_back(index);
                texts.push(self.sent[index].text.clone());
            }
        }
        texts.extend(self.waiting.drain(..).map(|w| w.typed));
        let count = self.hand_back_texts(texts);
        let line = if count > 0 {
            format!(
                "{outcome}; {count} queued message{} returned to the composer.",
                plural(count)
            )
        } else {
            format!("{outcome}.")
        };
        self.notice(level, &line);
        if again {
            // The turn took the thread while the answer was on its way.
            self.stop_now();
        }
    }

    /// Texts of a stop's answer not back in the composer yet. Prompts are
    /// matched by id. One no message here carries yet is another client's,
    /// or one of ours whose receipt is still on the wire (the receipt
    /// settles it, or a lost stream claims it by text): its text comes back
    /// either way. The exception is one of ours whose stream died before its
    /// receipt: it came back then, so its text is not returned again.
    fn returned_by_stop(&mut self, restored: &[Restored]) -> Vec<String> {
        let mut texts = Vec::new();
        for prompt in restored {
            if !prompt.prompt_id.is_empty() {
                if !self.restored_ids.insert(prompt.prompt_id.clone()) {
                    continue; // an earlier report already put it back
                }
                if let Some(index) = self
                    .sent
                    .iter()
                    .position(|s| (s.listed || s.parked) && s.prompt_id == prompt.prompt_id)
                {
                    self.mark_handed_back(index);
                } else if let Some(index) = self
                    .sent
                    .iter()
                    .position(|s| s.unseen && s.text == prompt.text)
                {
                    // Returned when its stream died before its receipt.
                    let item = &mut self.sent[index];
                    item.unseen = false;
                    item.prompt_id = prompt.prompt_id.clone();
                    continue;
                } else {
                    self.unclaimed.push(prompt.clone());
                }
            }
            texts.push(prompt.text.clone());
        }
        texts
    }

    /// A stop for a turn a sent message became after this client's stop.
    fn late_stop_answered(&mut self, id: MessageId, answer: Option<StopAnswer>) {
        match answer {
            // Not stopped: the turn runs, so it is shown.
            None => {
                if let Some(index) = self.index(id) {
                    self.sent[index].halting = false;
                }
            }
            // A stop is the thread's: it also names what was queued behind
            // that turn.
            Some(answer) => self.returned_late(Some(answer)),
        }
    }

    fn returned_late(&mut self, answer: Option<StopAnswer>) {
        let restored = answer.map(|answer| answer.restored).unwrap_or_default();
        let texts = self.returned_by_stop(&restored);
        if !texts.is_empty() {
            self.hand_back_texts(texts);
            self.notice(
                Level::Warning,
                &format!("Message returned to the composer: {STOPPED}"),
            );
        }
    }

    /// A withdrawal taken out at the turn's end (Python's `_take_back`).
    fn took_back(&mut self, id: MessageId, answer: WithdrawAnswer) {
        let Some(index) = self.index(id) else {
            return;
        };
        let item = &self.sent[index];
        match answer {
            WithdrawAnswer::Withdrawn => self.hand_back(index, TURN_ENDED),
            // Its own stream settled it while the request was out.
            _ if item.absorbed || !item.listed => {}
            WithdrawAnswer::Unreached | WithdrawAnswer::Failed => {
                self.hand_back(index, UNCONFIRMED);
            }
            WithdrawAnswer::NotQueued if item.observer_lost => self.hand_back(index, UNCONFIRMED),
            WithdrawAnswer::NotQueued => self.sent[index].left_queue = true,
        }
    }

    /// A recall's withdrawal answered.
    fn recalled(&mut self, id: MessageId, answer: WithdrawAnswer) {
        let Some(index) = self.index(id) else {
            return;
        };
        let item = &mut self.sent[index];
        item.recalling = false;
        if item.handed_back || item.absorbed {
            // A stop or a turn settled it while the request was out.
        } else if answer == WithdrawAnswer::Withdrawn || item.withdrawn {
            self.mark_handed_back(index);
            if let Some(recall) = self.recall.as_mut() {
                recall.returned.push((id, self.sent[index].text.clone()));
            }
        } else if let WithdrawAnswer::Unreached | WithdrawAnswer::Failed = answer {
            if let Some(recall) = self.recall.as_mut() {
                recall.failed += 1;
                recall.all_unreached &= answer == WithdrawAnswer::Unreached;
            }
        } else if !item.observer_lost {
            // A turn or a stop took it; its own stream says which.
            item.left_queue = true;
        }
    }

    /// A withdrawal whose recall or settling a thread switch ended: what it
    /// took out of the queue still comes back.
    fn withdrawn_after_switch(&mut self, id: MessageId, answer: WithdrawAnswer) {
        if answer != WithdrawAnswer::Withdrawn {
            return;
        }
        if let Some(index) = self.index(id)
            && !self.sent[index].handed_back
        {
            self.sent[index].recalling = false;
            self.hand_back(index, TAKEN_BACK);
        }
    }

    /// The turn on screen's own request, withdrawn from behind another
    /// client's turn (deviation D107).
    fn own_withdrawn(&mut self, ticket: Ticket, text: String, answer: WithdrawAnswer) {
        let current = self.own_withdrawal == Some(ticket);
        if current {
            self.own_withdrawal = None;
        }
        match answer {
            WithdrawAnswer::Withdrawn => {
                let mut texts = vec![text];
                if current {
                    texts.extend(self.waiting.drain(..).map(|w| w.typed));
                }
                let count = self.hand_back_texts(texts);
                if let Some(screen) = self.screen.as_mut() {
                    screen.queued = None;
                }
                self.notice(
                    Level::Info,
                    &format!(
                        "Taken back out of the queue; {count} message{} returned to the composer. The turn \
                         ahead of it keeps running.",
                        plural(count)
                    ),
                );
            }
            _ if !current => {}
            WithdrawAnswer::NotQueued => {
                let holds = self.screen.as_ref().is_some_and(|screen| screen.holds);
                if holds {
                    // It took the thread meanwhile: the user asked to stop it.
                    self.stop_now();
                } else if let Some(screen) = self.screen.as_mut() {
                    // One sent on to another thread takes no thread here:
                    // there is no turn start to wait for. Nor does one the
                    // turn ahead took in while the withdrawal was out (its
                    // `prompt_injected` let go of `queued`): a stop now
                    // would stop that turn.
                    screen.stop_wanted = !screen.dispatched && screen.queued.is_some();
                    let said = if screen.stop_wanted {
                        "Already picked up: it is stopped when it starts."
                    } else {
                        PICKED_UP
                    };
                    self.notice(Level::Info, said);
                }
            }
            WithdrawAnswer::Unreached => {
                self.notice(Level::Warning, "Still queued: the backend did not answer.");
            }
            WithdrawAnswer::Failed => self.notice(
                Level::Warning,
                "Could not take the message back; it may still be queued.",
            ),
        }
    }

    /// Nothing is left to render: name what a turn absorbed out of sight.
    /// Delivered, so it must not come back.
    fn report_absorbed_elsewhere(&mut self) {
        let mut count = 0;
        for index in 0..self.sent.len() {
            if self.sent[index].listed && self.sent[index].absorbed {
                self.drop_row(index);
                count += 1;
            }
        }
        if count > 0 {
            let subject = if count == 1 {
                "A queued message was".to_owned()
            } else {
                format!("{count} queued messages were")
            };
            self.notice(
                Level::Warning,
                &format!(
                    "{subject} picked up by a turn this terminal is not showing. The reply is in the thread."
                ),
            );
        }
    }

    /// Hands `texts` back, trimmed, blank ones dropped; returns how many.
    fn hand_back_texts(&mut self, texts: Vec<String>) -> usize {
        let texts: Vec<String> = texts
            .into_iter()
            .map(|text| text.trim().to_owned())
            .filter(|text| !text.is_empty())
            .collect();
        let count = texts.len();
        if count > 0 {
            self.effects.push(Effect::HandBack { texts });
        }
        count
    }

    fn notice(&mut self, level: Level, text: &str) {
        self.effects.push(Effect::Notice {
            level,
            text: text.to_owned(),
        });
    }

    /// Runs whatever the input unblocked, then hands over the effects.
    fn finish(&mut self) -> Vec<Effect> {
        loop {
            let mut moved = false;
            if std::mem::take(&mut self.changed) {
                moved |= self.pump();
            }
            moved |= self.advance_recall();
            moved |= self.advance_settle();
            moved |= self.send_what_waited();
            if !moved && !self.changed {
                break;
            }
        }
        std::mem::take(&mut self.effects)
    }

    /// Sends what waits here into the running turn, oldest first, once
    /// nothing sent is unanswered; the first that cannot go stops the rest.
    fn pump(&mut self) -> bool {
        let mut moved = false;
        while let Some(first) = self.waiting.first() {
            if !self.can_steer(first.steerable) {
                break;
            }
            let first = self.waiting.remove(0);
            self.send(first.id, first.text);
            moved = true;
        }
        moved
    }

    fn advance_recall(&mut self) -> bool {
        let Some(recall) = self.recall.as_ref() else {
            return false;
        };
        if recall.out.is_some() {
            return false;
        }
        let mut next = recall.next;
        while let Some(&id) = self.recall.as_ref().and_then(|r| r.snapshot.get(next)) {
            match self.index(id) {
                // A message just sent has no id to withdraw until its
                // receipt arrives.
                Some(index) if !self.sent[index].answered => {
                    if let Some(recall) = self.recall.as_mut() {
                        recall.next = next;
                    }
                    return false;
                }
                Some(index) if self.sent[index].still_queued() => {
                    self.sent[index].recalling = true;
                    let ticket = self.withdraw(index, Purpose::Recall(id));
                    if let Some(recall) = self.recall.as_mut() {
                        recall.next = next;
                        recall.out = Some(ticket);
                    }
                    return true;
                }
                _ => next += 1,
            }
        }
        self.finish_recall();
        true
    }

    /// The texts a recall has gathered, in the order they were queued.
    fn gathered(recall: &Recall) -> Vec<String> {
        let mut returned = recall.returned.clone();
        returned.sort_by_key(|(id, _)| {
            recall
                .snapshot
                .iter()
                .position(|queued| queued == id)
                .unwrap_or(recall.snapshot.len())
        });
        returned.into_iter().map(|(_, text)| text).collect()
    }

    fn finish_recall(&mut self) {
        let Some(recall) = self.recall.take() else {
            return;
        };
        let mut texts = Self::gathered(&recall);
        // A stop that began meanwhile returns what waits here itself, after
        // what the backend held.
        if self.stop.is_none() {
            let (taken, kept): (Vec<Waiting>, Vec<Waiting>) = std::mem::take(&mut self.waiting)
                .into_iter()
                .partition(|w| recall.waiting_here.contains(&w.id));
            self.waiting = kept;
            texts.extend(taken.into_iter().map(|w| w.typed));
        }
        let count = self.hand_back_texts(texts);
        let returned = format!(
            "{count} queued message{} returned to the composer.",
            plural(count)
        );
        if recall.failed > 0 {
            let one = recall.failed == 1;
            let subject = if one {
                "a queued message".to_owned()
            } else {
                format!("{} queued messages", recall.failed)
            };
            let kept = if !recall.all_unreached {
                let they = if one { "it" } else { "they" };
                format!("Could not take {subject} back; {they} may still be queued.")
            } else {
                let they_are = if one { "it is" } else { "they are" };
                format!(
                    "Could not reach the backend to take {subject} back; {they_are} still queued."
                )
            };
            let returned = if count > 0 {
                format!("{returned} ")
            } else {
                String::new()
            };
            self.notice(Level::Warning, &format!("{returned}{kept}"));
        } else if count > 0 {
            self.notice(Level::Info, &returned);
        } else if self.count() > 0 {
            self.notice(
                Level::Info,
                "The running turn has already taken what was queued.",
            );
        }
        for reason in recall.reasons {
            self.notice(
                Level::Warning,
                &format!("Message returned to the composer: {reason}"),
            );
        }
        // What was typed during it may go now.
        self.changed = true;
    }

    fn withdraw(&mut self, index: usize, purpose: Purpose) -> Ticket {
        let item = &self.sent[index];
        let thread_id = if item.queue_thread_id.is_empty() {
            item.thread_id.clone()
        } else {
            item.queue_thread_id.clone()
        };
        let prompt_id = item.prompt_id.clone();
        let ticket = self.new_ticket();
        self.withdrawals.push((ticket, purpose));
        self.effects.push(Effect::Withdraw {
            ticket,
            thread_id,
            prompt_id,
        });
        ticket
    }

    /// The turn on screen ended: settle what it left, one step at a time
    /// (Python's `next_turn`). A message that took the thread renders next;
    /// one still queued and older than it has no turn left to absorb it in
    /// order and is taken back; one the backend no longer queues is waited
    /// for until its own stream says why.
    fn advance_settle(&mut self) -> bool {
        let Some(settle) = self.settle.as_mut() else {
            return false;
        };
        if let Some(take_back) = settle.take_back.as_mut() {
            if take_back.out.is_some() {
                return false;
            }
            match take_back.queue.pop_front() {
                None => settle.take_back = None,
                Some(id) => {
                    if let Some(index) = self.index(id) {
                        let ticket = self.withdraw(index, Purpose::TakeBack(id));
                        if let Some(take_back) = self
                            .settle
                            .as_mut()
                            .and_then(|settle| settle.take_back.as_mut())
                        {
                            take_back.out = Some(ticket);
                        }
                    }
                }
            }
            return true;
        }
        let listed: Vec<usize> = (0..self.sent.len())
            .filter(|&i| self.sent[i].listed)
            .collect();
        let turn = listed
            .iter()
            .copied()
            .find(|&i| self.sent[i].promoted && !self.sent[i].halting);
        if turn.is_none()
            && listed
                .iter()
                .any(|&i| !self.sent[i].answered || self.sent[i].halting)
        {
            return false;
        }
        let stranded: VecDeque<MessageId> = listed
            .iter()
            .copied()
            .take_while(|&i| Some(i) != turn)
            .filter(|&i| {
                let item = &self.sent[i];
                !item.prompt_id.is_empty() && !(item.absorbed || item.left_queue)
            })
            .map(|i| self.sent[i].id)
            .collect();
        if !stranded.is_empty() {
            if let Some(settle) = self.settle.as_mut() {
                settle.take_back = Some(TakeBack {
                    queue: stranded,
                    out: None,
                });
            }
            return true;
        }
        if let Some(index) = turn {
            self.render(index);
            return true;
        }
        if listed
            .iter()
            .any(|&i| self.sent[i].left_queue && !self.sent[i].absorbed)
        {
            return false;
        }
        self.report_absorbed_elsewhere();
        let outcome = self.settle.take().map(|settle| settle.outcome);
        self.failed_turn = matches!(outcome, Some(Outcome::Cancelled | Outcome::Error));
        true
    }

    fn render(&mut self, index: usize) {
        self.drop_row(index);
        self.settle = None;
        let item = &mut self.sent[index];
        item.rendered = true;
        let (id, text, events, ended) = (
            item.id,
            item.text.clone(),
            std::mem::take(&mut item.turn),
            item.ended,
        );
        // This client asked to stop the turn it was sent into: that stop,
        // or the late one sent when it took the thread, is this turn's.
        let stopping = item.stop_requested || self.stop.is_some();
        self.screen = Some(Screen::new(item.thread_id.clone(), text.clone()));
        self.turn_started();
        self.paused = stopping;
        self.effects.push(Effect::Render {
            id,
            text,
            events,
            ended,
        });
    }

    /// Nothing runs and nothing is being returned: the oldest message
    /// waiting here starts as a turn of its own. After a turn that was
    /// stopped or failed, everything waiting comes back instead and none is
    /// sent (deviation D72).
    fn send_what_waited(&mut self) -> bool {
        if self.busy()
            || self.held
            || self.stop.is_some()
            || self.recall.is_some()
            || self.own_withdrawal.is_some()
        {
            return false;
        }
        if self.waiting.is_empty() {
            self.failed_turn = false;
            return false;
        }
        if std::mem::take(&mut self.failed_turn) {
            let texts = self.waiting.drain(..).map(|w| w.typed).collect();
            let count = self.hand_back_texts(texts);
            if count > 0 {
                self.notice(Level::Info, &returned_line(count));
            }
            return true;
        }
        let first = self.waiting.remove(0);
        self.start(first.id, first.text, first.typed);
        true
    }
}

fn plural(count: usize) -> &'static str {
    if count == 1 { "" } else { "s" }
}

fn returned_line(count: usize) -> String {
    format!(
        "{count} queued message{} returned to the composer.",
        plural(count)
    )
}
