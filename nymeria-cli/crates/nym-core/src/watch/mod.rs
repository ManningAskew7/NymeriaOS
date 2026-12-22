//! Watching the open thread for turns this client did not start: another
//! device's message, a scheduled task, a trigger (plan-m5 decisions 1 to 6,
//! behaviors W1 to W13).
//!
//! One machine per session, for the thread on screen. It decides whether
//! such a turn is looked for, attached, drawn from the account feed, or
//! only said, and it never lets a turn be drawn twice or text go without a
//! word:
//!
//! - **Looked for** ([`Effect::Look`], `GET /threads/{id}/status`): when a
//!   thread opens (the status read beside the history), when the feed
//!   comes up with nothing on screen (back after a loss, or for the first
//!   time: the status was read before it was listening), on `task_started`,
//!   on another device's `message_added`, and on turn output for a turn not
//!   on screen (a missed start). `message_added`, a missed start, and a
//!   history that ends at a message nothing has answered yet are looked for
//!   again after 0.4 s, 1 s and 2 s while nothing is found, since the turn
//!   may not exist yet. One lookup is out at a time; what arrives meanwhile
//!   joins it (and is looked for once more after it joined) or waits.
//! - **Attached** ([`Effect::Attach`]): a live turn, not truncated, not
//!   this client's, whose anchor (the message it answers) can be placed:
//!   the history on screen ends at it, or something stands in for it (the
//!   autonomous marker, or the echo of the feed's `message_added`). The
//!   turn is then read from its first payload (`turn::Rejoin::watch`). On
//!   thread open the history is first cut at the anchor ([`Effect::Show`]).
//!   An anchor on screen with more after it, one that cannot be placed, or
//!   any turn the screen does not end at found after the feed came back
//!   (whole turns may have run meanwhile) opens the thread again in place
//!   ([`Effect::Reopen`]). So does a message of another device's that
//!   waited behind a turn while others wait too: the turn it waited behind
//!   may have taken it in, so the turn found may answer another, and the
//!   thread is read rather than a guess echoed. A message the turn on screen
//!   showed taken in ([`Watch::taken_in`]) waits for nothing.
//! - **Drawn from the feed** ([`Effect::Draw`]): when `task_started` was
//!   seen and nothing could be attached; only that task's events, ended by
//!   its `task_completed` (or by a line when the feed drops).
//! - **Said** ([`Effect::Say`]): a live turn with no anchor, a truncated
//!   one, an anchor missing from the history loaded twice, a turn with no
//!   copy whose start was not seen, and too much kept while looking. The
//!   end is said too, from the feed's `task_completed` or a stream read
//!   silently ([`Effect::Follow`]).
//!
//! While a turn is attached, drawn from the feed, or this client's own is
//! on screen, feed events of turns change nothing (W8); the tasks of those
//! seen while a turn is attached are its own, so their late tail is no
//! missed start. A finished turn is never attached (W4). The feed's
//! prompts and unknown events are the session's, and so are its notices,
//! except one of a task looked for: it is kept with the task and drawn once
//! (N1) when the task's turn is drawn from the feed or said, never when its
//! stream (which carries its own) is attached.
//!
//! Pure: no I/O, no clock. Delays are values in effects; the session waits
//! them. Every request carries a [`Ticket`] and an answer with a stale one
//! is ignored, so a switch or an own turn can overtake anything.

mod note;
#[cfg(test)]
mod tests;

use std::collections::{HashSet, VecDeque};
use std::time::Duration;

use serde_json::Value;

use crate::anchor::Anchors;
use crate::event::{self, Event, Parsed};
use crate::form::truthy;
pub use note::{Cut, Note, Why, cut, marker};

/// The waits before each lookup of a turn that may not exist yet: at once,
/// then 0.4 s, 1 s and 2 s after the previous answer.
pub const LOOK_DELAYS: [Duration; 4] = [
    Duration::ZERO,
    Duration::from_millis(400),
    Duration::from_secs(1),
    Duration::from_secs(2),
];
/// Events of a task held while its lookup is out, at most...
pub const KEEP_EVENTS: usize = 2000;
/// ...and at most this many payload bytes; past either, the task is said,
/// not drawn.
pub const KEEP_BYTES: usize = 1 << 20;
/// Another device's messages waiting for their turn to be looked for.
const PENDING_MESSAGES: usize = 8;
/// Turns remembered as this client's own, or as dealt with; tasks dealt
/// with.
const REMEMBERED_TURNS: usize = 32;

/// Ties an answer to the request it answers.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct Ticket(u64);

/// The thread's status as the watcher reads it (`GET /threads/{id}/status`).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Status {
    /// The thread's current or most recent turn (the server keeps a
    /// finished one for 300 s).
    pub turn: Option<TurnView>,
}

/// The status block's `turn`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct TurnView {
    pub turn_id: String,
    /// `state == "live"`.
    pub live: bool,
    pub last_seq: u64,
    pub truncated: bool,
    /// The message the turn answers (`user_message_id`), its anchor.
    pub anchor: Option<String>,
    /// `holder_kind == "autonomous"`.
    pub autonomous: bool,
    /// `source_label`, "" when none.
    pub source_label: String,
}

/// One feed payload as the watcher reads it.
#[derive(Clone, Debug, PartialEq)]
pub struct FeedEvent {
    pub parsed: Parsed,
    /// A copy of another turn's event made for a queued prompt's stream.
    pub fanout: bool,
    /// The payload's `task_id`: whose turn it belongs to.
    pub task_id: String,
    /// The payload's length in bytes.
    pub size: usize,
}

impl FeedEvent {
    /// Reads one feed payload. The `fanout` mark and `task_id` are on the
    /// raw payload only, so they are read here, before it becomes a typed
    /// event; `fanout` with Python's truth.
    #[must_use]
    pub fn read(payload: &str) -> Option<Self> {
        let (fanout, task_id, parsed) = match event::read_object(payload)? {
            Ok(raw) => {
                let task_id = raw.get("task_id").and_then(Value::as_str);
                (
                    truthy(raw.get("fanout")),
                    task_id.unwrap_or_default().to_owned(),
                    event::typed(raw, None),
                )
            }
            Err(diagnostic) => (false, String::new(), diagnostic),
        };
        Some(Self {
            parsed,
            fanout,
            task_id,
            size: payload.len(),
        })
    }
}

/// What stands in for the parts of a turn its attach stream lacks (it
/// replays the assistant's side only).
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // One at a time, consumed at once.
pub enum StandIn {
    /// The history on screen ends at the turn's message.
    Nothing,
    /// Reduce this `task_started` first: the autonomous marker.
    Marker(Parsed),
    /// Echo this as the user's message first (`Session::start_turn`): the
    /// feed's `message_added` of another device.
    Echo(String),
}

/// How a stream read silently ([`Effect::Follow`]) ended.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum FollowEnd {
    /// The turn's `done`.
    Done,
    /// The turn's `error`, with its words.
    Failed(String),
    /// The stream ended or failed without the turn's end.
    Lost,
}

/// What the session does for the watcher.
#[derive(Clone, Debug, PartialEq)]
pub enum Effect {
    /// Load the thread's history with hidden anchors and read its status,
    /// side by side; report both with [`Watch::loaded`].
    Load { ticket: Ticket },
    /// Load the history again (hidden anchors included); report it with
    /// [`Watch::reloaded`].
    Reload { ticket: Ticket },
    /// Draw the loaded history: whole, or cut after the message `trim_at`
    /// (`anchor::trim_after`). Comes before anything else is drawn.
    Show { trim_at: Option<String> },
    /// Wait `after`, read the thread's status, and report it with
    /// [`Watch::looked`] (`None` when it could not be read).
    Look { ticket: Ticket, after: Duration },
    /// Draw `stand_in`, then the turn from its first payload: its stream
    /// through `turn::Rejoin::watch`, every event reduced as an own turn's.
    /// When that is over (its end, or the rejoin rules gave it up), report
    /// [`Watch::attach_ended`].
    Attach {
        ticket: Ticket,
        turn_id: String,
        stand_in: StandIn,
    },
    /// Read the turn's stream from `from_seq` without drawing it, only to
    /// learn when it ends; report with [`Watch::followed`].
    Follow {
        ticket: Ticket,
        turn_id: String,
        from_seq: u64,
    },
    /// Stop reading the stream of this ticket ([`Effect::Attach`] or
    /// [`Effect::Follow`]); its later reports are ignored.
    Release { ticket: Ticket },
    /// Reduce this event into the transcript: a turn drawn from the feed,
    /// or the line that ends one.
    Draw(Parsed),
    /// Say this.
    Say(Note),
    /// The screen is out of date with the thread: open it again in place,
    /// as a switch to it does (start the screen again, then
    /// [`Watch::open`]).
    Reopen,
}

/// What the watcher has on the thread, for the status bar, steering and
/// leaving.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Showing {
    /// No turn this client knows of runs on the thread.
    Nothing,
    /// A turn this client did not start is on screen (attached, or drawn
    /// from the feed).
    Watched,
    /// A turn runs on the thread and is not shown.
    NotShown,
    /// This client's own turn is on screen.
    Own,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Feed {
    /// Not up yet since the session began.
    Unknown,
    Up,
    Down,
}

#[derive(Clone, Debug)]
enum State {
    /// No thread open.
    Closed,
    /// Waiting for the thread's history and status (`ticket`), for the
    /// history again with `turn` the live turn whose anchor it lacked, or
    /// (`ticket` none) for the session to open the thread again.
    Opening {
        ticket: Option<Ticket>,
        turn: Option<TurnView>,
        /// An own turn began before the history was drawn.
        own: bool,
    },
    Idle,
    Looking(Box<Looking>),
    Own,
    Attached {
        ticket: Ticket,
        /// A task whose `task_started` came while it was attached: a turn
        /// after it, whose events are not its tail.
        newer: Option<String>,
    },
    FeedDrawn {
        task_id: String,
    },
    NotShown {
        /// The task whose `task_completed` ends it.
        task_id: Option<String>,
        /// The stream that tells its end.
        follow: Option<Ticket>,
    },
}

/// A lookup out, and what it is for.
#[derive(Clone, Debug)]
struct Looking {
    ticket: Ticket,
    /// Lookups answered so far.
    tries: usize,
    /// Another device's message: its text stands in for the user's side.
    message: Option<String>,
    /// That message waited behind something (a turn on screen, a lookup
    /// out): a turn may have taken it in.
    waited: bool,
    task: Option<Task>,
    /// The feed came back: a turn whose anchor is not on screen means the
    /// screen missed something.
    feed_back: bool,
    /// The history on screen ends at a message nothing has answered yet:
    /// its turn may not exist yet.
    unanswered: bool,
    /// Lookups to make at least: one more after a trigger joined, since
    /// the answer out may have been read before it.
    min_tries: usize,
    /// The last answer showed a finished turn that was never shown.
    unseen: bool,
    /// The last answer's turn id, any state.
    last_turn: Option<String>,
}

/// A task seen on the feed while its turn is looked for.
#[derive(Clone, Debug)]
struct Task {
    id: String,
    /// Its `task_started` was seen: `kept` holds every event of it since,
    /// that first, until the feed drops or the bound is passed.
    started: bool,
    kept: Vec<Parsed>,
    bytes: usize,
    /// More was sent than is held: nothing is kept any more.
    overflow: bool,
    /// The feed dropped while it was kept: what came after is missing, so
    /// nothing more is kept.
    cut: bool,
    /// Its `task_completed` was seen, kept or not.
    ended: bool,
    /// Its notices (also in `kept` while that holds everything): drawn
    /// with the line that says the turn, if it is said rather than drawn.
    notices: Vec<Parsed>,
}

impl Task {
    fn started(id: &str) -> Self {
        Self {
            id: id.to_owned(),
            started: true,
            kept: Vec::new(),
            bytes: 0,
            overflow: false,
            cut: false,
            ended: false,
            notices: Vec::new(),
        }
    }

    fn missed(id: &str) -> Self {
        Self {
            started: false,
            ..Self::started(id)
        }
    }

    fn keep(&mut self, event: &FeedEvent) {
        if !self.started || self.overflow || self.cut {
            return;
        }
        self.bytes += event.size;
        if self.kept.len() >= KEEP_EVENTS || self.bytes > KEEP_BYTES {
            self.overflow = true;
            self.kept.clear();
            return;
        }
        self.kept.push(event.parsed.clone());
    }

    fn notice(&mut self, event: &FeedEvent) {
        self.keep(event);
        if self.notices.len() < KEEP_EVENTS {
            self.notices.push(event.parsed.clone());
        }
    }

    /// What was kept runs to the turn's end.
    fn complete(&self) -> bool {
        matches!(
            self.kept.last(),
            Some(Parsed {
                event: Event::TaskCompleted { .. },
                ..
            })
        )
    }
}

/// The trigger that starts a lookup.
enum Trigger {
    /// Another device's message, and whether it waited behind something.
    Message(String, bool),
    Task(Task),
    FeedBack,
    /// The feed's first connection: the status the thread opened with was
    /// read before it listened.
    FirstFeed,
    /// The history drawn ends at a message nothing has answered yet; the
    /// status read beside it was the first lookup.
    Unanswered,
}

/// What a status answer shows, as far as attaching goes.
enum Seen {
    Unreadable,
    /// No turn, a turn of this client's, one already dealt with, or a
    /// finished one whose message is on screen.
    Nothing {
        turn_id: Option<String>,
    },
    /// A finished turn that was never shown.
    Unseen {
        turn_id: String,
    },
    Live(TurnView),
}

/// The watcher of one session's open thread.
#[derive(Clone, Debug)]
pub struct Watch {
    thread: Option<String>,
    state: State,
    feed: Feed,
    /// Anchors on screen.
    known: HashSet<String>,
    /// The anchor the screen ends at: nothing was drawn after it.
    tail: Option<String>,
    /// Turns this client started, on the thread open (a turn a switch let
    /// go is watched like anyone's when its thread is opened again).
    own: VecDeque<String>,
    /// Turns attached, said, or drawn from the feed: never again.
    dealt: VecDeque<String>,
    /// Tasks whose turn was attached, drawn from the feed or said: their
    /// later feed events start nothing.
    tasks: VecDeque<String>,
    /// Another device's messages whose turns are still to be looked for.
    /// Each waited behind something, so a turn may have taken it in.
    messages: VecDeque<String>,
    next_ticket: u64,
}

impl Default for Watch {
    fn default() -> Self {
        Self::new()
    }
}

impl Watch {
    /// No thread open yet.
    #[must_use]
    pub fn new() -> Self {
        Self {
            thread: None,
            state: State::Closed,
            feed: Feed::Unknown,
            known: HashSet::new(),
            tail: None,
            own: VecDeque::new(),
            dealt: VecDeque::new(),
            tasks: VecDeque::new(),
            messages: VecDeque::new(),
            next_ticket: 0,
        }
    }

    /// What is on the thread now.
    #[must_use]
    pub fn showing(&self) -> Showing {
        match self.state {
            State::Attached { .. } | State::FeedDrawn { .. } => Showing::Watched,
            State::NotShown { .. } => Showing::NotShown,
            State::Own => Showing::Own,
            State::Opening { own: true, .. } => Showing::Own,
            _ => Showing::Nothing,
        }
    }

    /// The task whose turn is drawn from the feed, if one is.
    #[must_use]
    pub fn feed_task(&self) -> Option<&str> {
        match &self.state {
            State::FeedDrawn { task_id } => Some(task_id),
            _ => None,
        }
    }

    /// This client's own turn made the thread `thread_id` (none was open):
    /// it is on screen, and the thread is watched from now on.
    pub fn claimed(&mut self, thread_id: &str) {
        if matches!(self.state, State::Closed) {
            self.thread = Some(thread_id.to_owned());
            self.state = State::Own;
        }
    }

    /// The thread could not be loaded for [`Effect::Reopen`]: the screen
    /// stays as it was, and so does what the watcher knows of it.
    pub fn reopen_failed(&mut self) -> Vec<Effect> {
        if !matches!(self.state, State::Opening { ticket: None, .. }) {
            return Vec::new();
        }
        self.state = State::Idle;
        self.settle()
    }

    /// The thread `thread_id` is opened, switched to, or opened again: the
    /// session loads it. Whatever was followed on the screen left is let
    /// go; this client's own turn stays on screen when its thread is opened
    /// again in place.
    pub fn open(&mut self, thread_id: &str) -> Vec<Effect> {
        let mut effects = self.release();
        let same = self.thread.as_deref() == Some(thread_id);
        let own = same && self.showing() == Showing::Own;
        if !same {
            self.messages.clear();
        }
        // A turn of this client's not on screen is one a switch let go: it
        // is watched like any other's now. The one on screen is named last.
        let on_screen = self.own.back().cloned().filter(|_| own);
        self.own.clear();
        self.own.extend(on_screen);
        self.thread = Some(thread_id.to_owned());
        // A new screen: what the old one showed is above it.
        self.known.clear();
        self.tail = None;
        self.dealt.clear();
        let ticket = self.ticket();
        self.state = State::Opening {
            ticket: Some(ticket),
            turn: None,
            own,
        };
        effects.push(Effect::Load { ticket });
        effects
    }

    /// The thread is left with none opened in its place (or the
    /// connection changed): whatever was followed is let go, and turns of
    /// this client's are forgotten as on any thread opened.
    pub fn left(&mut self) -> Vec<Effect> {
        let effects = self.release();
        *self = Self {
            feed: self.feed,
            next_ticket: self.next_ticket,
            ..Self::new()
        };
        effects
    }

    /// The history and status of [`Effect::Load`]: `status` `None` when it
    /// could not be read, `anchors` those of the history as loaded.
    pub fn loaded(
        &mut self,
        ticket: Ticket,
        status: Option<Status>,
        anchors: &Anchors,
    ) -> Vec<Effect> {
        let State::Opening {
            ticket: Some(expected),
            turn: None,
            own,
        } = self.state
        else {
            return Vec::new();
        };
        if expected != ticket {
            return Vec::new();
        }
        if own {
            return self.show_under_own(anchors);
        }
        match self.see(status.as_ref()) {
            Seen::Live(turn) if !turn.truncated && turn.anchor.is_some() => {
                let anchor = turn.anchor.clone().unwrap_or_default();
                if anchors.contains(&anchor) {
                    return self.show_cut(anchors, &turn);
                }
                let ticket = self.ticket();
                self.state = State::Opening {
                    ticket: Some(ticket),
                    turn: Some(turn),
                    own: false,
                };
                vec![Effect::Reload { ticket }]
            }
            Seen::Live(turn) => {
                let why = if turn.truncated {
                    Why::Truncated
                } else {
                    Why::NoAnchor
                };
                let mut effects = self.show_whole(anchors, State::Idle);
                effects.extend(self.not_shown(why, Some(&turn), None));
                effects
            }
            _ => {
                let answered = status
                    .as_ref()
                    .and_then(|status| status.turn.as_ref())
                    .and_then(|turn| turn.anchor.clone());
                let mut effects = self.show_whole(anchors, State::Idle);
                if self.tail.is_some() && self.tail != answered {
                    effects.extend(self.look(Trigger::Unanswered));
                } else {
                    effects.extend(self.settle());
                }
                effects
            }
        }
    }

    /// The history of [`Effect::Reload`].
    pub fn reloaded(&mut self, ticket: Ticket, anchors: &Anchors) -> Vec<Effect> {
        let State::Opening {
            ticket: Some(expected),
            turn: Some(turn),
            own,
        } = &self.state
        else {
            return Vec::new();
        };
        if *expected != ticket {
            return Vec::new();
        }
        if *own {
            return self.show_under_own(anchors);
        }
        let turn = turn.clone();
        if turn
            .anchor
            .as_deref()
            .is_some_and(|anchor| anchors.contains(anchor))
        {
            return self.show_cut(anchors, &turn);
        }
        let mut effects = self.show_whole(anchors, State::Idle);
        effects.extend(self.not_shown(Why::AnchorMissing, Some(&turn), None));
        effects
    }

    /// The answer to [`Effect::Look`]; `None` when the status could not be
    /// read.
    pub fn looked(&mut self, ticket: Ticket, status: Option<Status>) -> Vec<Effect> {
        let State::Looking(looking) = &self.state else {
            return Vec::new();
        };
        if looking.ticket != ticket {
            return Vec::new();
        }
        let State::Looking(mut looking) = std::mem::replace(&mut self.state, State::Idle) else {
            unreachable!("matched above")
        };
        looking.tries += 1;
        let seen = match &status {
            None => Seen::Unreadable,
            Some(status) => self.see(Some(status)),
        };
        looking.unseen = false;
        looking.last_turn = None;
        match seen {
            Seen::Live(turn) => return self.place(*looking, turn),
            Seen::Unseen { turn_id } => {
                looking.unseen = true;
                looking.last_turn = Some(turn_id);
            }
            Seen::Nothing { turn_id } => looking.last_turn = turn_id,
            Seen::Unreadable => {}
        }
        if looking.tries < looking.limit() {
            let ticket = self.ticket();
            looking.ticket = ticket;
            let after = LOOK_DELAYS[looking.tries];
            self.state = State::Looking(looking);
            return vec![Effect::Look { ticket, after }];
        }
        self.conclude(*looking)
    }

    /// One payload of the account feed.
    pub fn feed(&mut self, item: &FeedEvent) -> Vec<Effect> {
        if item.fanout
            || self.thread.is_none()
            || item.parsed.thread_id.as_deref() != self.thread.as_deref()
        {
            return Vec::new();
        }
        if let State::Attached { newer, .. } = &mut self.state {
            // One turn runs on a thread at a time: a task seen while one is
            // attached is that turn, its feed copy (later than its stream,
            // maybe), unless it started meanwhile.
            if matches!(item.parsed.event, Event::TaskStarted { .. }) {
                newer.get_or_insert_with(|| item.task_id.clone());
            } else if newer.as_deref() != Some(item.task_id.as_str()) {
                remember(&mut self.tasks, &item.task_id);
            }
        }
        match &item.parsed.event {
            Event::TaskStarted { task_id, .. } => self.task_started(task_id, item),
            Event::TaskCompleted { task_id, .. } => self.task_completed(task_id, item),
            Event::Diagnostic {
                source_type,
                payload,
                ..
            } if source_type == "message_added" => {
                let role = event::text(payload.get("role"));
                if role.is_empty() || role == "user" {
                    self.message_added(&event::text(payload.get("content")))
                } else {
                    Vec::new()
                }
            }
            Event::Notice { .. } => {
                if let State::Looking(looking) = &mut self.state
                    && let Some(task) = looking
                        .task
                        .as_mut()
                        .filter(|task| !task.id.is_empty() && task.id == item.task_id)
                {
                    task.notice(item);
                }
                Vec::new()
            }
            Event::Interactive { .. }
            | Event::Diagnostic { .. }
            | Event::TurnStarted { .. }
            | Event::TurnAttach { .. }
            | Event::TurnReplayGap { .. } => Vec::new(),
            Event::Thinking { .. }
            | Event::Response { .. }
            | Event::ToolCall { .. }
            | Event::ToolCallDelta { .. }
            | Event::ToolResult { .. } => self.turn_event(item, true),
            _ => self.turn_event(item, false),
        }
    }

    /// The feed is connected again (or for the first time). Coming back
    /// with nothing on screen, it looks for what the loss hid (W13). Up for
    /// the first time with a thread drawn, it looks once too: the thread's
    /// status was read before the feed listened, so a turn may have started
    /// in between. With a turn on screen there is nothing to look for (one
    /// turn runs on a thread at a time), and a loading thread's status read
    /// is its lookup.
    pub fn feed_up(&mut self) -> Vec<Effect> {
        match (std::mem::replace(&mut self.feed, Feed::Up), &mut self.state) {
            (Feed::Down, State::Idle) => self.look(Trigger::FeedBack),
            (Feed::Down, State::Looking(looking)) => {
                looking.feed_back = true;
                Vec::new()
            }
            (Feed::Unknown, State::Idle) => self.look(Trigger::FirstFeed),
            _ => Vec::new(),
        }
    }

    /// The feed is down; the session's listener keeps trying.
    pub fn feed_down(&mut self) -> Vec<Effect> {
        self.feed = Feed::Down;
        match &mut self.state {
            State::FeedDrawn { .. } => {
                let thread = self.thread.clone().unwrap_or_default();
                self.state = State::Idle;
                let mut effects = vec![Effect::Draw(cut(&thread, Cut::FeedLost))];
                effects.extend(self.settle());
                effects
            }
            State::Looking(looking) => {
                if let Some(task) = &mut looking.task {
                    task.cut = true;
                }
                Vec::new()
            }
            State::NotShown {
                task_id,
                follow: Some(_),
            } => {
                *task_id = None;
                Vec::new()
            }
            State::NotShown { follow: None, .. } => {
                self.state = State::Idle;
                let mut effects = vec![Effect::Say(Note::LostTrack)];
                effects.extend(self.settle());
                effects
            }
            _ => Vec::new(),
        }
    }

    /// A request of this client's takes the thread (or will): its own turn
    /// is on screen from now. A turn watched until now stops being drawn
    /// (the session sends nothing while one is: steering waits for it).
    pub fn own_started(&mut self) -> Vec<Effect> {
        let thread = self.thread.clone().unwrap_or_default();
        let mut effects = Vec::new();
        match std::mem::replace(&mut self.state, State::Own) {
            State::Closed => self.state = State::Closed,
            State::Opening { ticket, turn, .. } => {
                self.state = State::Opening {
                    ticket,
                    turn,
                    own: true,
                };
            }
            State::Attached { ticket, .. } => {
                effects.push(Effect::Release { ticket });
                effects.push(Effect::Draw(cut(&thread, Cut::Superseded)));
            }
            State::FeedDrawn { .. } => effects.push(Effect::Draw(cut(&thread, Cut::Superseded))),
            State::NotShown {
                follow: Some(ticket),
                ..
            } => effects.push(Effect::Release { ticket }),
            State::Looking(looking) => {
                if let Some(message) = looking.message {
                    self.messages.push_front(message);
                }
            }
            State::Idle | State::Own | State::NotShown { follow: None, .. } => {}
        }
        if !matches!(self.state, State::Opening { .. } | State::Closed) {
            self.tail = None;
        }
        effects
    }

    /// The id the server gave this client's own turn (`turn_started`).
    pub fn own_named(&mut self, turn_id: &str) {
        remember(&mut self.own, turn_id);
    }

    /// The turn on screen took in a message of another device's (its
    /// stream's `prompt_injected`, `text` as sent): that message has no turn
    /// of its own to look for. The oldest waiting with that text goes.
    pub fn taken_in(&mut self, text: &str) {
        if let Some(at) = self.messages.iter().position(|message| message == text) {
            self.messages.remove(at);
        }
    }

    /// This client's own turn is over on screen.
    pub fn own_ended(&mut self) -> Vec<Effect> {
        match &mut self.state {
            State::Own => {
                self.state = State::Idle;
                self.settle()
            }
            State::Opening { own, .. } => {
                *own = false;
                Vec::new()
            }
            _ => Vec::new(),
        }
    }

    /// The turn of [`Effect::Attach`] is over on screen: it ended, or the
    /// rejoin rules gave it up and said so.
    pub fn attach_ended(&mut self, ticket: Ticket) -> Vec<Effect> {
        match self.state {
            State::Attached {
                ticket: attached, ..
            } if attached == ticket => {
                self.state = State::Idle;
                self.settle()
            }
            _ => Vec::new(),
        }
    }

    /// How the stream of [`Effect::Follow`] ended.
    pub fn followed(&mut self, ticket: Ticket, end: FollowEnd) -> Vec<Effect> {
        let State::NotShown {
            task_id,
            follow: Some(following),
        } = &mut self.state
        else {
            return Vec::new();
        };
        if *following != ticket {
            return Vec::new();
        }
        let note = match end {
            FollowEnd::Done => Note::Ended { error: None },
            FollowEnd::Failed(error) => Note::Ended { error: Some(error) },
            FollowEnd::Lost if task_id.is_some() => {
                // Its task's end on the feed can still tell.
                self.state = State::NotShown {
                    task_id: task_id.take(),
                    follow: None,
                };
                return Vec::new();
            }
            FollowEnd::Lost => Note::LostTrack,
        };
        self.state = State::Idle;
        let mut effects = vec![Effect::Say(note)];
        effects.extend(self.settle());
        effects
    }

    fn task_started(&mut self, task_id: &str, item: &FeedEvent) -> Vec<Effect> {
        if self.tasks.iter().any(|dealt| dealt == task_id) {
            return Vec::new();
        }
        let thread = self.thread.clone().unwrap_or_default();
        let mut effects = Vec::new();
        match &mut self.state {
            State::Idle => {}
            State::Looking(looking) => {
                if looking.task.is_none() {
                    let mut task = Task::started(task_id);
                    task.keep(item);
                    looking.task = Some(task);
                    looking.joined();
                }
                return Vec::new();
            }
            // One turn at a time on a thread: another task's start means
            // the one on screen is over, its end still on the way.
            State::FeedDrawn { task_id: drawn } if drawn != task_id => {
                effects.push(Effect::Draw(cut(&thread, Cut::Superseded)));
            }
            State::NotShown {
                task_id: said,
                follow,
            } if said.as_deref() != Some(task_id) => {
                if let Some(ticket) = follow {
                    effects.push(Effect::Release { ticket: *ticket });
                }
                effects.push(Effect::Say(Note::Ended { error: None }));
            }
            _ => return Vec::new(),
        }
        self.state = State::Idle;
        let mut task = Task::started(task_id);
        task.keep(item);
        effects.extend(self.look(Trigger::Task(task)));
        effects
    }

    fn task_completed(&mut self, task_id: &str, item: &FeedEvent) -> Vec<Effect> {
        let effects = match &mut self.state {
            State::Looking(looking) => {
                if let Some(task) = looking.task.as_mut().filter(|task| task.id == task_id) {
                    task.keep(item);
                    task.ended = true;
                }
                return Vec::new();
            }
            State::FeedDrawn { task_id: drawn } if drawn == task_id => {
                self.state = State::Idle;
                let mut effects = vec![Effect::Draw(item.parsed.clone())];
                effects.extend(self.settle());
                return effects;
            }
            State::NotShown {
                task_id: Some(said),
                follow,
            } if said == task_id => {
                let release = follow.map(|ticket| Effect::Release { ticket });
                let Event::TaskCompleted {
                    error,
                    error_message,
                    content,
                    ..
                } = &item.parsed.event
                else {
                    unreachable!("called for a task_completed")
                };
                let note = Note::Ended {
                    error: error.then(|| {
                        if error_message.is_empty() {
                            content.clone()
                        } else {
                            error_message.clone()
                        }
                    }),
                };
                release
                    .into_iter()
                    .chain([Effect::Say(note)])
                    .collect::<Vec<_>>()
            }
            _ => return Vec::new(),
        };
        self.state = State::Idle;
        let mut effects = effects;
        effects.extend(self.settle());
        effects
    }

    fn message_added(&mut self, content: &str) -> Vec<Effect> {
        match &mut self.state {
            State::Closed => Vec::new(),
            State::Idle => self.look(Trigger::Message(content.to_owned(), false)),
            State::Looking(looking) if looking.message.is_none() => {
                looking.message = Some(content.to_owned());
                looking.waited = true;
                Vec::new()
            }
            _ => {
                if self.messages.len() == PENDING_MESSAGES {
                    self.messages.pop_front();
                }
                self.messages.push_back(content.to_owned());
                Vec::new()
            }
        }
    }

    /// An event of a task's turn: output (`output`), or anything else it
    /// says (usage, compaction, retries, queue moves).
    fn turn_event(&mut self, item: &FeedEvent, output: bool) -> Vec<Effect> {
        // Output of a task already dealt with is no missed start.
        let missed = output && !self.tasks.iter().any(|dealt| *dealt == item.task_id);
        match &mut self.state {
            State::Idle if missed => self.look(Trigger::Task(Task::missed(&item.task_id))),
            State::Looking(looking) => {
                match &mut looking.task {
                    Some(task) if task.id == item.task_id => task.keep(item),
                    None if missed => looking.task = Some(Task::missed(&item.task_id)),
                    _ => {}
                }
                Vec::new()
            }
            State::FeedDrawn { task_id } if *task_id == item.task_id => {
                vec![Effect::Draw(item.parsed.clone())]
            }
            _ => Vec::new(),
        }
    }

    /// Starts a lookup for `trigger`, at once.
    fn look(&mut self, trigger: Trigger) -> Vec<Effect> {
        let ticket = self.ticket();
        let mut looking = Looking {
            ticket,
            tries: 0,
            message: None,
            waited: false,
            task: None,
            feed_back: false,
            unanswered: false,
            min_tries: 0,
            unseen: false,
            last_turn: None,
        };
        match trigger {
            Trigger::Message(text, waited) => {
                looking.message = Some(text);
                looking.waited = waited;
            }
            Trigger::Task(task) => looking.task = Some(task),
            Trigger::FeedBack => looking.feed_back = true,
            Trigger::FirstFeed => {}
            Trigger::Unanswered => {
                looking.unanswered = true;
                looking.tries = 1;
            }
        }
        let after = LOOK_DELAYS[looking.tries];
        self.state = State::Looking(Box::new(looking));
        vec![Effect::Look { ticket, after }]
    }

    /// Nothing is on screen any more: look for what waited.
    fn settle(&mut self) -> Vec<Effect> {
        if !matches!(self.state, State::Idle) {
            return Vec::new();
        }
        match self.messages.pop_front() {
            Some(message) => self.look(Trigger::Message(message, true)),
            None => Vec::new(),
        }
    }

    /// A live turn found by a lookup: attach it when its anchor can be
    /// placed, else open the thread again or say it.
    fn place(&mut self, looking: Looking, turn: TurnView) -> Vec<Effect> {
        if let Some(task) = &looking.task {
            remember(&mut self.tasks, &task.id);
        }
        let Some(anchor) = turn.anchor.clone().filter(|_| !turn.truncated) else {
            self.return_message(looking.message);
            return match looking.task {
                // Its start was seen: the feed has all of it.
                Some(task) if task.started && !task.overflow => {
                    remember(&mut self.dealt, &turn.turn_id);
                    self.draw_from_feed(task)
                }
                task => {
                    let why = if turn.truncated {
                        Why::Truncated
                    } else {
                        Why::NoAnchor
                    };
                    self.not_shown(why, Some(&turn), task)
                }
            };
        };
        let thread = self.thread.clone().unwrap_or_default();
        let stand_in = if self.tail.as_deref() == Some(anchor.as_str()) {
            if turn.autonomous {
                StandIn::Marker(marker(&thread, &turn.source_label))
            } else {
                StandIn::Nothing
            }
        } else if self.known.contains(&anchor) || looking.feed_back {
            self.return_message(looking.message);
            return self.reopen();
        } else if turn.autonomous {
            StandIn::Marker(marker(&thread, &turn.source_label))
        } else if looking.waited && !self.messages.is_empty() {
            // The message waited behind a turn that may have taken it in,
            // and others wait behind it: this turn may answer any of them.
            self.return_message(looking.message);
            return self.reopen();
        } else if let Some(text) = looking.message.clone() {
            StandIn::Echo(text)
        } else {
            return self.reopen();
        };
        if !matches!(stand_in, StandIn::Echo(_)) {
            // Its message's turn is still to come.
            self.return_message(looking.message);
        }
        self.attach(&turn, stand_in)
    }

    /// The lookups found no live turn to attach.
    fn conclude(&mut self, looking: Looking) -> Vec<Effect> {
        if let Some(task) = &looking.task {
            remember(&mut self.tasks, &task.id);
        }
        // The status names a turn this screen has: attached, drawn, said,
        // this client's own, or in the history drawn.
        let shown = looking.last_turn.is_some() && !looking.unseen;
        let mut effects = Vec::new();
        match looking.task {
            Some(task) if task.started && !task.overflow => {
                if let Some(turn_id) = &looking.last_turn {
                    remember(&mut self.dealt, turn_id);
                }
                return self.draw_from_feed(task);
            }
            // Output whose start was not seen, while the thread's turn is
            // one shown here: that turn's feed copy, arriving after its
            // stream ended. Every turn has a buffer before its task's start
            // is published, so a new task's turn would be the one named.
            Some(_) if shown => {}
            Some(task) if task.ended || looking.unseen => {
                effects.push(Effect::Say(Note::RanUnseen));
                effects.extend(task.notices.into_iter().map(Effect::Draw));
            }
            Some(task) => {
                let why = if task.overflow {
                    Why::TooLong
                } else {
                    Why::NoBuffer
                };
                return self.not_shown(why, None, Some(task));
            }
            None if looking.unseen => effects.push(Effect::Say(Note::RanUnseen)),
            None => {}
        }
        if looking.unseen
            && let Some(turn_id) = &looking.last_turn
        {
            remember(&mut self.dealt, turn_id);
        }
        effects.extend(self.settle());
        effects
    }

    /// Draws a task's turn from its kept events, and its later ones as
    /// they come.
    fn draw_from_feed(&mut self, task: Task) -> Vec<Effect> {
        let thread = self.thread.clone().unwrap_or_default();
        let complete = task.complete();
        let mut effects: Vec<Effect> = task.kept.into_iter().map(Effect::Draw).collect();
        if complete {
            effects.extend(self.settle());
        } else if task.cut {
            effects.push(Effect::Draw(cut(&thread, Cut::FeedLost)));
            effects.extend(self.settle());
        } else {
            self.state = State::FeedDrawn { task_id: task.id };
        }
        effects
    }

    fn attach(&mut self, turn: &TurnView, stand_in: StandIn) -> Vec<Effect> {
        remember(&mut self.dealt, &turn.turn_id);
        if let Some(anchor) = &turn.anchor {
            self.known.insert(anchor.clone());
        }
        self.tail = None;
        let ticket = self.ticket();
        self.state = State::Attached {
            ticket,
            newer: None,
        };
        vec![Effect::Attach {
            ticket,
            turn_id: turn.turn_id.clone(),
            stand_in,
        }]
    }

    /// Says a running turn rather than drawing it, then what of it was
    /// kept that is drawn anyway (its notices, N1).
    fn not_shown(&mut self, why: Why, turn: Option<&TurnView>, task: Option<Task>) -> Vec<Effect> {
        let mut effects = vec![Effect::Say(Note::NotShown {
            why,
            source: turn
                .map(|turn| turn.source_label.clone())
                .unwrap_or_default(),
        })];
        let task_id = task.map(|task| {
            effects.extend(task.notices.into_iter().map(Effect::Draw));
            task.id
        });
        let follow = turn.map(|turn| {
            remember(&mut self.dealt, &turn.turn_id);
            let ticket = self.ticket();
            effects.push(Effect::Follow {
                ticket,
                turn_id: turn.turn_id.clone(),
                from_seq: turn.last_seq,
            });
            ticket
        });
        self.state = State::NotShown { task_id, follow };
        effects
    }

    fn reopen(&mut self) -> Vec<Effect> {
        self.state = State::Opening {
            ticket: None,
            turn: None,
            own: false,
        };
        vec![Effect::Reopen]
    }

    /// Draws the history as loaded under this client's own turn, which
    /// began while it loaded: nothing else is attached.
    fn show_under_own(&mut self, anchors: &Anchors) -> Vec<Effect> {
        let effects = self.show_whole(anchors, State::Own);
        self.tail = None;
        effects
    }

    /// Draws the history as loaded; `then` is the state after.
    fn show_whole(&mut self, anchors: &Anchors, then: State) -> Vec<Effect> {
        self.known = anchors.ids().iter().cloned().collect();
        self.tail = anchors
            .ids()
            .last()
            .filter(|last| anchors.ends_at(last))
            .cloned();
        self.state = then;
        vec![Effect::Show { trim_at: None }]
    }

    /// Draws the history cut after `turn`'s anchor, then attaches the turn.
    fn show_cut(&mut self, anchors: &Anchors, turn: &TurnView) -> Vec<Effect> {
        let anchor = turn.anchor.clone().unwrap_or_default();
        let kept = anchors
            .ids()
            .iter()
            .position(|id| *id == anchor)
            .map_or(0, |index| index + 1);
        self.known = anchors.ids()[..kept].iter().cloned().collect();
        self.tail = Some(anchor.clone());
        let stand_in = if turn.autonomous {
            StandIn::Marker(marker(
                self.thread.as_deref().unwrap_or_default(),
                &turn.source_label,
            ))
        } else {
            StandIn::Nothing
        };
        let mut effects = vec![Effect::Show {
            trim_at: Some(anchor),
        }];
        effects.extend(self.attach(turn, stand_in));
        effects
    }

    /// What a status shows. A finished turn is never attached (W4), nor a
    /// turn of this client's, nor one already dealt with.
    fn see(&self, status: Option<&Status>) -> Seen {
        let Some(turn) = status
            .and_then(|status| status.turn.as_ref())
            .filter(|turn| !turn.turn_id.is_empty())
        else {
            return Seen::Nothing { turn_id: None };
        };
        let turn_id = turn.turn_id.clone();
        if self.own.contains(&turn_id) || self.dealt.contains(&turn_id) {
            return Seen::Nothing {
                turn_id: Some(turn_id),
            };
        }
        if turn.live {
            return Seen::Live(turn.clone());
        }
        match &turn.anchor {
            Some(anchor) if !self.known.contains(anchor) => Seen::Unseen { turn_id },
            _ => Seen::Nothing {
                turn_id: Some(turn_id),
            },
        }
    }

    /// Lets go of the stream open on the thread, if any.
    fn release(&mut self) -> Vec<Effect> {
        match self.state {
            State::Attached { ticket, .. }
            | State::NotShown {
                follow: Some(ticket),
                ..
            } => vec![Effect::Release { ticket }],
            _ => Vec::new(),
        }
    }

    /// A message whose turn was not the one found goes back to wait.
    fn return_message(&mut self, message: Option<String>) {
        if let Some(message) = message {
            self.messages.push_front(message);
        }
    }

    fn ticket(&mut self) -> Ticket {
        self.next_ticket += 1;
        Ticket(self.next_ticket)
    }
}

impl Looking {
    /// Lookups to make before giving up: a turn that may not exist yet (a
    /// message's, a missed start's, the unanswered message's at open) is
    /// looked for again, and so is anything that joined the lookup out.
    fn limit(&self) -> usize {
        let again = self.message.is_some()
            || self.unanswered
            || self.task.as_ref().is_some_and(|task| !task.started);
        let limit = if again { LOOK_DELAYS.len() } else { 1 };
        limit.max(self.min_tries).min(LOOK_DELAYS.len())
    }

    /// A task's start joined while a lookup is out, whose answer may have
    /// been read before it happened: one more lookup is made after it. (A
    /// message or a missed start that joins is looked for again anyway.)
    fn joined(&mut self) {
        self.min_tries = self.min_tries.max(self.tries + 2);
    }
}

fn remember(turns: &mut VecDeque<String>, turn_id: &str) {
    if turn_id.is_empty() || turns.iter().any(|known| known == turn_id) {
        return;
    }
    if turns.len() == REMEMBERED_TURNS {
        turns.pop_front();
    }
    turns.push_back(turn_id.to_owned());
}
