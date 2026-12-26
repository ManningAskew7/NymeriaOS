//! The session's side of the watcher (`nym_core::watch`): turns this client
//! did not start on the open thread, shown live (D06, D136 to D138). The
//! machine decides; the session feeds it what the feed, the status reads
//! and the streams say, and carries out what it asks.
//!
//! - A thread opened (at launch, by a switch, or again in place) goes
//!   through one path ([`Chat::open_thread`]): steering, held, names the
//!   thread first, so a turn attached as it loads is that thread's, and
//!   nothing waiting goes anywhere on the way; then the history is drawn
//!   only when the machine says how (whole, or cut at a running turn's
//!   message), and while it waits for the history again nothing is sent
//!   ([`Chat::held`]).
//! - An attached turn's stream runs through the same pipeline as an own
//!   turn's (`turn_io::watch`, the rejoin rules of D67 to D70): its events
//!   are reduced, steer the machine, name the thread, and its `done` moves
//!   the context bar and the session's usage (D25).
//! - A turn on screen that this client did not start holds the thread for
//!   steering: a plain message goes into it, Ctrl+C stops it (D136), and
//!   leaving never asks (D137).
//! - Notices on the feed for the open thread are drawn once, and an event
//!   the client does not know is counted in the diagnostics.

use std::time::Duration;

use nym_core::anchor::{Anchors, trim_after};
use nym_core::event::{Event, JsonMap, Parsed, QueueKind, code};
use nym_core::history::session_from_history;
use nym_core::prompt::{Answer, Prompt, Sent};
use nym_core::state::{OnServer, Outcome};
use nym_core::watch::{self, FeedEvent, FollowEnd, Showing, StandIn, Status, Ticket};
use serde_json::Value;

use super::{Chat, Effect, Opened, TOO_LARGE};
use crate::turn_io::TurnUpdate;

/// What the loop does for the watcher and the prompts.
#[derive(Clone, Debug, PartialEq)]
pub enum WatchEffect {
    /// Wait `after`, read the thread's status, and report it as
    /// [`Heard::Looked`].
    Look {
        ticket: Ticket,
        thread_id: String,
        after: Duration,
    },
    /// Read the turn `turn_id` keyed by `ticket` (`turn_io::watch`): from
    /// its first payload when `from_seq` is `None` (drawn), else from
    /// `from_seq` only to learn its end. Report with [`Chat::watched_update`].
    Read {
        ticket: Ticket,
        thread_id: String,
        turn_id: String,
        from_seq: Option<u64>,
    },
    /// Stop reading the stream of `ticket`.
    Unread(Ticket),
    /// Load the history with its hidden anchors again, and report it as
    /// [`Heard::Reloaded`].
    Reload { ticket: Ticket, thread_id: String },
    /// Read the open thread again (history, status, overview) to show it
    /// again in place, and report it as [`Heard::Reopened`].
    Reopen { thread_id: String },
    /// Read the prompts waiting for this user, and report them as
    /// [`Heard::Prompts`].
    FetchPrompts,
    /// Send `answer` to `prompt` over REST, and report it as
    /// [`Heard::Answered`].
    Answer { prompt: Prompt, answer: Answer },
}

/// What the loop heard back for a [`WatchEffect`].
#[derive(Clone, Debug)]
pub enum Heard {
    Looked {
        ticket: Ticket,
        status: Option<Status>,
    },
    Reloaded {
        ticket: Ticket,
        history: Result<Value, String>,
    },
    Reopened(Box<Result<Opened, String>>),
    Prompts(Vec<Prompt>),
    Answered {
        prompt: Prompt,
        answer: Answer,
        sent: Sent,
    },
}

/// A turn this client did not start, on screen.
#[derive(Clone, Copy, Debug)]
pub(in crate::chat) struct Watched {
    /// Its stream; `None` for a turn drawn from the feed.
    ticket: Option<Ticket>,
    /// Its own end was drawn (`done`, an error, `task_completed`, a line
    /// that cuts it).
    ended: bool,
}

/// A thread's history, held until the watcher says how to draw it.
#[derive(Clone, Debug)]
pub(in crate::chat) struct Opening {
    thread_id: String,
    history: Value,
    /// The [`WatchEffect::Reload`] out for it.
    reload: Option<Ticket>,
    /// The transcript's first entries, kept above the history: what the
    /// opening itself said (a switch's command and its notes).
    above: usize,
    /// The transcript from this entry on came after the opening began, and
    /// is kept below the history.
    below: usize,
    /// Shown again in place: the session's usage, context and diagnostics
    /// stay.
    again: bool,
}

/// How a thread comes to be the session's.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Arrival {
    /// The thread the launch's connection (or a first `/login`) opened:
    /// what was typed while it loaded was typed for it, and goes there.
    Launch,
    /// A switch: what waited was typed for the thread left and comes back
    /// (D95).
    Switch,
    /// Opened again in place: the transcript from this entry on came after
    /// the reopen began.
    Again(usize),
}

impl Chat {
    /// Opens `thread_id` with its `history` and `status` as read, and draws
    /// the history as the machine says. Whatever the session's transcript
    /// holds now is above the history (a switch's command and notes), except
    /// that shown again in place, the history replaces what came before
    /// `Arrival::Again`'s entry. Steering is held, and learns the thread,
    /// before the watcher can attach a turn (the guide's last trap): that
    /// turn is then the thread's, and what waited goes nowhere else. The
    /// caller lets the hold go (`release`) once the rest of the opening is
    /// done.
    pub(super) fn open_thread(
        &mut self,
        thread_id: &str,
        history: Value,
        status: Option<Status>,
        arrival: Arrival,
        now: Duration,
    ) -> Vec<Effect> {
        let mut acts = self.steering.hold(true);
        match arrival {
            Arrival::Launch => acts.extend(self.steering.thread_named(thread_id)),
            Arrival::Switch => acts.extend(self.steering.thread_switched(thread_id)),
            Arrival::Again(_) => {}
        }
        let mut effects = self.carried(acts, now);
        // What the screen left is above it, ended there or not.
        self.forget_watched();
        let again = matches!(arrival, Arrival::Again(_));
        if !again {
            self.prompts_thread_opened(thread_id);
        }
        let mut load = None;
        for effect in self.watch.open(thread_id) {
            match effect {
                watch::Effect::Load { ticket } => load = Some(ticket),
                other => effects.extend(self.carry_watch(vec![other], now)),
            }
        }
        let Some(ticket) = load else {
            return effects;
        };
        let anchors = Anchors::of(&history);
        let held = self.session.transcript.len();
        let (above, below) = match arrival {
            Arrival::Again(kept_from) => (0, kept_from),
            Arrival::Launch | Arrival::Switch => (held, held),
        };
        self.opening = Some(Opening {
            thread_id: thread_id.to_owned(),
            history,
            reload: None,
            above,
            below,
            again,
        });
        let answer = self.watch.loaded(ticket, status, &anchors);
        effects.extend(self.carry_watch(answer, now));
        effects.push(Effect::Watch(WatchEffect::FetchPrompts));
        effects
    }

    /// What the machine asked, carried out, and the turn on screen brought
    /// in step with what it now shows.
    pub(super) fn carry_watch(
        &mut self,
        effects: Vec<watch::Effect>,
        now: Duration,
    ) -> Vec<Effect> {
        let mut out = Vec::new();
        for effect in effects {
            match effect {
                // Only `Watch::open` asks it, answered in `open_thread`.
                watch::Effect::Load { .. } => {}
                watch::Effect::Reload { ticket } => {
                    if let Some(opening) = &mut self.opening {
                        opening.reload = Some(ticket);
                        out.push(Effect::Watch(WatchEffect::Reload {
                            ticket,
                            thread_id: opening.thread_id.clone(),
                        }));
                    }
                }
                watch::Effect::Show { trim_at } => out.extend(self.show(trim_at.as_deref())),
                watch::Effect::Look { ticket, after } => {
                    if let Some(thread_id) = self.watched_thread() {
                        out.push(Effect::Watch(WatchEffect::Look {
                            ticket,
                            thread_id,
                            after,
                        }));
                    }
                }
                watch::Effect::Attach {
                    ticket,
                    turn_id,
                    stand_in,
                } => out.extend(self.attach(ticket, turn_id, stand_in, now)),
                watch::Effect::Follow {
                    ticket,
                    turn_id,
                    from_seq,
                } => {
                    if let Some(thread_id) = self.watched_thread() {
                        self.following = Some((ticket, FollowEnd::Lost));
                        out.push(Effect::Watch(WatchEffect::Read {
                            ticket,
                            thread_id,
                            turn_id,
                            from_seq: Some(from_seq),
                        }));
                    }
                }
                watch::Effect::Release { ticket } => {
                    if self
                        .following
                        .as_ref()
                        .is_some_and(|(held, _)| *held == ticket)
                    {
                        self.following = None;
                    }
                    out.push(Effect::Watch(WatchEffect::Unread(ticket)));
                }
                watch::Effect::Draw(parsed) => out.extend(self.watched_event(&parsed, now)),
                watch::Effect::Say(note) => {
                    let thread_id = self.watched_thread().unwrap_or_default();
                    self.note_in_transcript(&note.line(&thread_id));
                }
                watch::Effect::Reopen => {
                    if let Some(thread_id) = self.watched_thread() {
                        self.reopening = Some(self.session.transcript.len());
                        out.push(Effect::Watch(WatchEffect::Reopen { thread_id }));
                    }
                }
            }
        }
        out.extend(self.sync_watched(now));
        out
    }

    /// The thread the watcher has open.
    fn watched_thread(&self) -> Option<String> {
        self.thread.as_ref().map(|thread| thread.id.clone())
    }

    /// Draws the history held for the opening thread: whole, or cut after
    /// the message `trim_at`, between what the opening keeps above it and
    /// what came after the opening began.
    fn show(&mut self, trim_at: Option<&str>) -> Vec<Effect> {
        let Some(opening) = self.opening.take() else {
            return Vec::new();
        };
        let history = trim_at
            .and_then(|anchor| trim_after(&opening.history, anchor))
            .unwrap_or(opening.history);
        let mut session = session_from_history(&history, Some(&opening.thread_id));
        let earlier = std::mem::take(&mut self.session);
        if opening.again {
            session.usage = earlier.usage;
            session.context_stats = earlier.context_stats;
            session.model = earlier.model;
            session.diagnostics = earlier.diagnostics;
        }
        let mut transcript = earlier.transcript;
        let after = transcript.split_off(opening.below.min(transcript.len()));
        transcript.truncate(opening.above);
        transcript.append(&mut session.transcript);
        transcript.extend(after);
        session.transcript = transcript;
        session.settle_all();
        self.session = session;
        // Shown again, or read twice: the screen may have drawn something
        // since it was opened, so it prints again from the welcome panel.
        if opening.again || opening.reload.is_some() {
            vec![Effect::NewThread]
        } else {
            Vec::new()
        }
    }

    /// Draws what stands in for the turn's start, then reads its stream.
    fn attach(
        &mut self,
        ticket: Ticket,
        turn_id: String,
        stand_in: StandIn,
        now: Duration,
    ) -> Vec<Effect> {
        let Some(thread_id) = self.watched_thread() else {
            return Vec::new();
        };
        match stand_in {
            // The history ends at its message: the reply is timed from here.
            StandIn::Nothing => self.session.turn.started_at = Some(now),
            StandIn::Marker(marker) => {
                self.session.apply(&marker, now);
            }
            // Another device's message: the server holds it, so `/undo`
            // and `/retry` can name it.
            StandIn::Echo(text) => {
                self.session.start_turn(&text, Vec::new(), now);
                self.session.sent(OnServer::Yes);
            }
        }
        self.watched = Some(Watched {
            ticket: Some(ticket),
            ended: false,
        });
        self.stop_said = None;
        let mut effects = vec![Effect::Watch(WatchEffect::Read {
            ticket,
            thread_id: thread_id.clone(),
            turn_id,
            from_seq: None,
        })];
        effects.extend(self.steer_watched(&thread_id, now));
        effects
    }

    /// The turn on screen that this client did not start follows the
    /// machine: one drawn from the feed begins, or one ended or let go.
    fn sync_watched(&mut self, now: Duration) -> Vec<Effect> {
        let shown = self.watch.showing() == Showing::Watched;
        match (shown, self.watched.is_some(), self.watched_thread()) {
            (true, false, Some(thread_id)) => {
                self.watched = Some(Watched {
                    ticket: None,
                    ended: false,
                });
                self.stop_said = None;
                self.steer_watched(&thread_id, now)
            }
            (false, true, _) => self.watched_over(now),
            _ => Vec::new(),
        }
    }

    /// Steering learns of the turn on screen on `thread_id`, and only then
    /// is its hold brought up to date: a turn drawn as the thread finishes
    /// loading is in place before what was typed meanwhile may go, which
    /// then goes into it rather than ahead of it as a turn of its own.
    fn steer_watched(&mut self, thread_id: &str, now: Duration) -> Vec<Effect> {
        let mut acts = self.steering.watched(thread_id);
        acts.extend(self.steering.hold(self.held()));
        self.carried(acts, now)
    }

    /// The watched turn is over on screen: its reply is closed if nothing
    /// on the wire closed it, and what waited for it goes on.
    fn watched_over(&mut self, now: Duration) -> Vec<Effect> {
        let Some(watched) = self.watched.take() else {
            return Vec::new();
        };
        self.poll_soon(now);
        if !watched.ended
            && let Some(thread_id) = self.watched_thread()
        {
            self.session
                .apply(&Parsed::local_done(&thread_id, JsonMap::new()), now);
        }
        let outcome = match self.session.turn.outcome {
            Outcome::None => Outcome::Complete,
            outcome => outcome,
        };
        self.steer(now, |machine| machine.watched_ended(outcome))
    }

    /// One event of the watched turn: its stream's, or drawn from the feed.
    fn watched_event(&mut self, parsed: &nym_core::event::Parsed, now: Duration) -> Vec<Effect> {
        if let Some(watched) = &mut self.watched {
            watched.ended |= matches!(
                parsed.event,
                Event::Done { .. } | Event::Error { .. } | Event::TaskCompleted { .. }
            );
        }
        self.taken_in(&parsed.event);
        self.title_from(parsed);
        self.reduce(parsed, now);
        let mut effects = match &parsed.event {
            // Also a scheduled turn's: a message sent into it from here is
            // this client's own.
            Event::TurnRewound { prompt, .. } => self.messages_refused(prompt, now),
            _ => Vec::new(),
        };
        effects.extend(self.steer(now, |machine| machine.turn_event(&parsed.event)));
        effects
    }

    /// An update of the stream the watcher keyed `ticket`: the turn on
    /// screen's, or one read to learn its end. A stream let go says
    /// nothing more.
    pub fn watched_update(
        &mut self,
        ticket: Ticket,
        update: TurnUpdate,
        now: Duration,
    ) -> Vec<Effect> {
        if let Some((followed, end)) = &mut self.following
            && *followed == ticket
        {
            match update {
                TurnUpdate::Event(parsed) => match parsed.event {
                    Event::Done { .. } => *end = FollowEnd::Done,
                    Event::Error { code, content, .. } if code != code::TURN_LOST => {
                        *end = FollowEnd::Failed(content);
                    }
                    _ => {}
                },
                TurnUpdate::Ended(_) => {
                    let end = end.clone();
                    self.following = None;
                    let effects = self.watch.followed(ticket, end);
                    return self.carry_watch(effects, now);
                }
                _ => {}
            }
            return Vec::new();
        }
        if self.watched.and_then(|watched| watched.ticket) != Some(ticket) {
            return Vec::new();
        }
        let effects = match update {
            TurnUpdate::Event(parsed) => self.watched_event(&parsed, now),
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
            TurnUpdate::Ended(_) => {
                if matches!(&self.notice, Some(timed) if timed.until.is_none()) {
                    self.notice = None;
                }
                let effects = self.watch.attach_ended(ticket);
                self.carry_watch(effects, now)
            }
            TurnUpdate::Read | TurnUpdate::Claimed | TurnUpdate::Sent | TurnUpdate::Started(_) => {
                Vec::new()
            }
        };
        let mut effects = effects;
        effects.extend(self.leave_once_answered());
        effects
    }

    /// What the loop heard back for the watcher or the prompts.
    pub fn heard(&mut self, heard: Heard, now: Duration) -> Vec<Effect> {
        let effects = match heard {
            Heard::Looked { ticket, status } => {
                let effects = self.watch.looked(ticket, status);
                self.carry_watch(effects, now)
            }
            Heard::Reloaded { ticket, history } => self.reloaded(ticket, history, now),
            Heard::Reopened(result) => self.thread_reopened(*result, now),
            Heard::Prompts(prompts) => {
                for prompt in prompts {
                    self.prompt_arrived(prompt, now);
                }
                Vec::new()
            }
            Heard::Answered {
                prompt,
                answer,
                sent,
            } => {
                self.prompt_answered(&prompt, answer, &sent);
                Vec::new()
            }
        };
        self.open_waiting_prompt(now);
        effects
    }

    /// The history of a [`WatchEffect::Reload`]. One that could not be read
    /// is taken as the first load again: the turn's message is missing
    /// from it, so the turn is said rather than drawn.
    fn reloaded(
        &mut self,
        ticket: Ticket,
        history: Result<Value, String>,
        now: Duration,
    ) -> Vec<Effect> {
        let Some(opening) = self
            .opening
            .as_mut()
            .filter(|opening| opening.reload == Some(ticket))
        else {
            return Vec::new();
        };
        if let Ok(history) = history {
            opening.history = history;
        }
        let anchors = Anchors::of(&opening.history);
        let effects = self.watch.reloaded(ticket, &anchors);
        let mut effects = self.carry_watch(effects, now);
        // Nothing waited behind it but the hold.
        effects.extend(self.release(now));
        effects
    }

    /// The thread read again for [`WatchEffect::Reopen`]: shown again in
    /// place, unless a switch took the screen meanwhile. One that could not
    /// be read leaves the screen as it was.
    fn thread_reopened(&mut self, result: Result<Opened, String>, now: Duration) -> Vec<Effect> {
        let Some(kept_from) = self.reopening.take() else {
            return Vec::new();
        };
        let mut effects = match result {
            Ok(opened) if self.watched_thread().as_deref() == Some(opened.thread.id.as_str()) => {
                self.overview = Some(opened.overview);
                let thread_id = opened.thread.id;
                self.open_thread(
                    &thread_id,
                    opened.history,
                    opened.status,
                    Arrival::Again(kept_from),
                    now,
                )
            }
            Ok(_) => Vec::new(),
            Err(_) => {
                let effects = self.watch.reopen_failed();
                self.carry_watch(effects, now)
            }
        };
        effects.extend(self.release(now));
        effects
    }

    /// The watcher is opening the thread, or opening it again: nothing is
    /// sent until it is drawn.
    pub(super) fn watch_loading(&self) -> bool {
        self.opening.is_some() || self.reopening.is_some()
    }

    /// This client's own turn starts on screen.
    pub(super) fn own_started(&mut self, now: Duration) -> Vec<Effect> {
        let effects = self.watch.own_started();
        self.carry_watch(effects, now)
    }

    /// This client's own turn is over on screen.
    pub(super) fn own_ended(&mut self, now: Duration) -> Vec<Effect> {
        let effects = self.watch.own_ended();
        self.carry_watch(effects, now)
    }

    /// The connection changed, or the thread was left with none in its
    /// place: whatever the watcher followed is let go. Steering has let go
    /// of the thread first (its switch clears the turn on screen).
    pub(super) fn watch_left(&mut self, now: Duration) -> Vec<Effect> {
        self.forget_watched();
        let effects = self.watch.left();
        let effects = self.carry_watch(effects, now);
        self.opening = None;
        self.reopening = None;
        effects
    }

    /// The watched turn is no longer this screen's (a thread opened, or a
    /// connection change): nothing more of it is drawn here. Steering lets
    /// it go with the thread change that comes first; a thread opened again
    /// in place had nothing watched (the watcher attaches nothing while it
    /// waits for the reopen).
    fn forget_watched(&mut self) {
        self.following = None;
        self.watched = None;
    }

    /// A turn on screen (this client's, or one watched) showed another
    /// device's message taken in: no turn of its own is looked for.
    pub(super) fn taken_in(&mut self, event: &Event) {
        let Event::PromptQueue {
            kind: QueueKind::PromptInjected,
            prompts,
            ..
        } = event
        else {
            return;
        };
        for prompt in prompts {
            if prompt.get("source").and_then(Value::as_str) == Some("user")
                && let Some(text) = prompt.get("text").and_then(Value::as_str)
            {
                self.watch.taken_in(text);
            }
        }
    }

    /// A feed event for the open thread, for the machine; and whether it
    /// asked anything (so the screen may have changed).
    pub(super) fn feed_watch(&mut self, item: &FeedEvent, now: Duration) -> (Vec<Effect>, bool) {
        let effects = self.watch.feed(item);
        let asked = !effects.is_empty();
        (self.carry_watch(effects, now), asked)
    }

    /// A notice on the feed for the open thread (N1). The stream of a turn
    /// on screen carries its own: the feed's copy is drawn when its turn is
    /// the one drawn from the feed, when its turn is not shown, or when it
    /// belongs to no turn; then a notice with a key is drawn once in the
    /// turn's part of the transcript whichever copy comes first, and one
    /// without a key only while no turn is on screen.
    pub(super) fn feed_notice(&mut self, item: &FeedEvent, now: Duration) -> bool {
        let Event::Notice { dedupe_key, .. } = &item.parsed.event else {
            return false;
        };
        let draw = if item.task_id.is_empty() {
            !dedupe_key.is_empty() || !self.running()
        } else {
            self.watch.feed_task() == Some(item.task_id.as_str())
                || self.watch.showing() == Showing::NotShown
        };
        if draw {
            self.session.apply(&item.parsed, now);
        }
        draw
    }

    /// An event the client does not know on the feed, for the open thread
    /// (U1): counted in the diagnostics, unless it belongs to a turn whose
    /// stream is on screen, which counts its own.
    pub(super) fn feed_unknown(&mut self, item: &FeedEvent, now: Duration) -> bool {
        let counted =
            item.task_id.is_empty() || self.watch.feed_task() == Some(item.task_id.as_str());
        if counted {
            self.session.apply(&item.parsed, now);
        }
        counted
    }
}
