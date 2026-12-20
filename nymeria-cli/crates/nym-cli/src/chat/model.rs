//! The chat session as a state machine: everything the session knows and
//! every decision it makes, with no I/O and no clock of its own.
//!
//! The loop around it (`chat/mod.rs`) feeds it what happened (a key, an
//! update from the loader, from the running turn, from the feed, the answer
//! to a stop request, time passing) and carries out the [`Effect`]s it
//! returns. Time comes in as `now`, a duration from the session's start, the
//! same clock the reducer is given.
//!
//! What milestone 2 does with a message typed while a turn runs: it waits
//! here, in [`Chat::queue`], and is sent when the turn completes. A stop or a
//! failed turn hands waiting messages back to the composer and sends none
//! (backlog #16). Sending into the running turn arrives with milestone 4.
//! Everything handed back goes through [`Chat::hand_back`]: into the
//! composer, or, while a form has it, into the chat draft the form put
//! aside, which comes back when the form closes.
//!
//! Slash commands (milestone 3) are in two parts of their own:
//! `model/commands.rs` routes a submitted line, runs the client's own
//! commands, forwards the rest one at a time and applies what comes back
//! (output, state hints, forms, a thread switch); `model/panels.rs` is the
//! slash panel and an open form, the two panels under the composer that
//! take some of its keys. The client's own commands that are more than a
//! line have files of their own: `model/appearance.rs` (`/theme`,
//! `/toolicon`, `/statusbar`), `model/inspect.rs` (`/details`, `/copy`,
//! `/transcript`, `/artifacts open`), `model/link.rs` (`/login`,
//! `/logout`, `/reconnect`, `/account switch`), `model/files.rs`
//! (`/export`, `/import`, `/artifacts download`), `model/doctor.rs`
//! (`/doctor terminal`, `/doctor api`).

use std::collections::{BTreeMap, VecDeque};
use std::time::Duration;

use nym_core::command::{Catalog, SlashPanel};
use nym_core::composer::{Composer, Context, History, Key, Outcome as KeyOutcome};
use nym_core::event::{Event, InteractiveKind, JsonMap, Parsed};
use nym_core::state::{Entry, MessageStatus, Outcome, Phase as ReplyPhase, Session, TurnStatus};
use nym_core::text::sanitize;
use nym_protocol::{Delivery, Identity, StopOutcome, StopStatus, ThreadOverview};
use nym_render::status::{
    Activity, ActivityPhase, Connection as LinkState, LayoutChange, NoticeLevel, StatusBarLayout,
    StatusNotice,
};
use nym_render::theme::DEFAULT_TOOL_ICON;
use nym_render::{Theme, TranscriptOptions};
use nym_term::caps::TerminalInfo;
use serde_json::Value;

use self::commands::{CatalogState, CommandLine, Pending, Switching};
pub use self::files::{DownloadRequest, ExportRequest};
pub use self::link::{Link, LinkOutcome, Linked};
use self::panels::OpenForm;
use super::escape::{EscapeFilter, Filtered};
use crate::look::{Appearance, AppearanceEdit};
use crate::threads::ThreadRef;
use crate::turn_io::{TurnEnd, TurnRequest, TurnUpdate};

mod appearance;
mod commands;
mod doctor;
mod files;
mod inspect;
mod link;
mod panels;

/// How long a status notice shows.
pub const NOTICE_TTL: Duration = Duration::from_secs(6);
/// The spinner's frame time, and how often a busy bar is repainted.
pub const SPINNER_TICK: Duration = Duration::from_millis(100);
/// How often a busy bar is repainted with animation off: its elapsed time
/// shows whole seconds.
pub const SECOND_TICK: Duration = Duration::from_secs(1);
/// A reply that has streamed text and then gone quiet this long is
/// finishing up; one still waiting for its first output this long, on a
/// model call that does not reason, is composing a tool call.
const QUIET_TYPING: Duration = Duration::from_millis(1500);
const QUIET_PROCESSING: Duration = Duration::from_millis(1000);

/// Where the launch stands.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    Connecting,
    /// Not connected; the loader keeps trying.
    Waiting,
    /// Not connected, and only the user can change that.
    Stuck,
    Ready,
    /// Connected once, then `/logout`: the transcript stays, nothing can be
    /// sent until `/login` or `/reconnect`.
    SignedOut,
}

/// What the loop must do for the session.
#[derive(Clone, Debug, PartialEq)]
pub enum Effect {
    /// Start the turn driver.
    Send(TurnRequest),
    /// Ask the backend to stop the thread's turn.
    Stop {
        thread_id: String,
    },
    /// Print the transcript again.
    Replay,
    /// Clear the screen and scrollback and start from the welcome panel.
    Clear,
    Quit,
    /// Run the external editor on this text.
    OpenEditor(String),
    /// Hand the terminal to a pager on the whole transcript, and report
    /// with [`Chat::paged`].
    OpenPager,
    /// Save a look change in `cli.json` (read again first) and report with
    /// [`Chat::customized`]. `line` is the command as echoed, `done` what
    /// it did.
    Customize {
        line: String,
        edit: AppearanceEdit,
        done: String,
    },
    /// Append a line to the history file.
    Remember(String),
    /// An agent's tool asked to read or change this client's status bar:
    /// decide against the saved layout, save, answer, and report a change
    /// back with [`Chat::layout_changed`].
    CliConfig {
        command_id: String,
        command_type: String,
        args: JsonMap,
    },
    /// Run a slash command on the server (`POST /commands/execute`), the
    /// line exactly as given, and report with [`Chat::command_done`].
    Execute {
        line: CommandLine,
        thread_id: String,
    },
    /// Fetch the command catalog (`GET /commands`) and report with
    /// [`Chat::catalog_fetched`].
    FetchCatalog,
    /// Keep these catalog entries on disk for this backend and identity.
    SaveCatalog(Vec<Value>),
    /// Read this thread (history and overview) and report with
    /// [`Chat::thread_opened`].
    OpenThread {
        thread_id: String,
    },
    /// Read the thread's overview again and report with
    /// [`Chat::overview_refreshed`]. `context`: its context figures changed.
    RefreshOverview {
        thread_id: String,
        context: bool,
    },
    /// Another thread is on screen: reprint from the welcome panel.
    NewThread,
    /// Stop reading the turn's stream: the running one, or the one a
    /// switch left that has now reached the server. The turn goes on
    /// running on the server.
    Detach,
    /// Change the connection (`/login`, `/reconnect`, `/account switch`):
    /// prove the new one, and report with [`Chat::linked`]. Until then the
    /// session goes on as it is.
    Link(Link),
    /// `/logout`: forget the saved login, then disconnect, and report with
    /// [`Chat::signed_out`].
    Logout,
    /// Write the thread to a file and report with [`Chat::local_done`].
    Export(ExportRequest),
    /// Read an exported file, claim a new thread under its title, and
    /// report with [`Chat::imported`].
    Import {
        path: String,
        thread_id: String,
    },
    /// Save a workspace artifact here and report with
    /// [`Chat::local_done`].
    Download(DownloadRequest),
    /// Time `GET /health` and report with [`Chat::health_checked`].
    Health,
}

/// What the loader, the feed and the stop request report, as the model
/// takes them.
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // One at a time, passed along and consumed at once.
pub enum FeedItem {
    /// The feed is connected.
    Up,
    /// The feed is down; the listener keeps trying.
    Down,
    /// One event of the account's feed. `fanout` marks a copy of another
    /// turn's event made for a queued prompt's stream.
    Event { parsed: Parsed, fanout: bool },
}

/// The thread on screen and what the server said about it when it was
/// opened.
#[derive(Clone, Debug)]
pub struct Opened {
    pub thread: ThreadRef,
    pub session: Session,
    pub overview: Result<ThreadOverview, String>,
}

/// What a finished connection brings.
#[derive(Clone, Debug)]
pub struct Connected {
    pub identity: Identity,
    pub latency_ms: u64,
    pub warnings: Vec<String>,
    /// As `GET /health` reported it; empty when it did not.
    pub backend_version: String,
    pub opened: Option<Opened>,
}

/// A command of this client's out on work of its own: a connection change,
/// a file, a health check.
#[derive(Clone, Debug, PartialEq, Eq)]
struct Running {
    /// What the transcript echoes above its answer.
    echo: String,
    /// The words that name it, for the bar.
    words: String,
}

/// The terminal as the launch found it, for `/copy` and `/doctor
/// terminal`. Nothing here was asked of the terminal.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Terminal {
    pub info: TerminalInfo,
    /// `TERM`, as set.
    pub term: String,
    /// The terminal program the environment names.
    pub program: Option<&'static str>,
    pub columns: u16,
    pub rows: u16,
}

impl Default for Terminal {
    fn default() -> Self {
        Self {
            info: TerminalInfo::conservative(),
            term: String::new(),
            program: None,
            columns: 0,
            rows: 0,
        }
    }
}

/// The turn this client is running.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Busy {
    pub thread_id: String,
    /// The message as sent, to hand back when the backend never took it.
    pub message: String,
    /// The backend took the message: its stream opened.
    sent: bool,
    /// The stream has delivered an event.
    saw_event: bool,
    /// The stream delivered its own `done`.
    saw_done: bool,
    /// The stream was lost and the driver is rejoining the turn.
    pub rejoining: bool,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
struct StopState {
    /// The thread a stop request on its way was asked for; further presses
    /// send nothing. An answer for any other thread is one asked before a
    /// thread switch, and changes nothing here.
    asked: Option<String>,
    /// The backend said nothing was running, yet this client's request has
    /// not started its turn: ask again when the turn shows itself.
    late: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct TimedNotice {
    notice: StatusNotice,
    /// `None`: until something replaces or clears it.
    until: Option<Duration>,
}

pub struct Chat {
    pub phase: Phase,
    /// The backend address as the user gave or saved it, cleaned.
    pub api_url: String,
    /// The user the session acts as (`default`: the token's own).
    pub user_id: String,
    /// Who the backend said this is, and how fast it answered.
    pub identity: Option<Identity>,
    pub latency_ms: Option<u64>,
    /// The thread on screen; `None` for a new thread before its first
    /// message was taken.
    pub thread: Option<ThreadRef>,
    /// The thread's title as this session heard it change (a first turn
    /// named the thread, the feed reported a rename); `None` while what the
    /// server said when the thread was opened still stands.
    pub title: Option<String>,
    pub overview: Option<Result<ThreadOverview, String>>,
    pub session: Session,
    pub composer: Composer,
    /// Messages waiting for the connection or for the running turn to
    /// complete, oldest first.
    pub queue: VecDeque<String>,
    pub busy: Option<Busy>,
    /// A turn of the thread a switch left, whose message had not reached
    /// the server: listened to until it does (then let go) or ends. Nothing
    /// is sent meanwhile, so its request is never cut short.
    leaving: Option<Busy>,
    pub options: TranscriptOptions,
    pub layout: StatusBarLayout,
    /// The colors in use, and the overrides they come from (`cli.json`
    /// `theme`).
    pub theme: Theme,
    colors: BTreeMap<String, String>,
    /// `cli.json` as the look commands name it; `None` without a home
    /// directory, when a change lasts for the session only.
    pub config_path: Option<String>,
    /// The terminal, as detected (what becomes of a clipboard write here,
    /// among the rest).
    pub terminal: Terminal,
    /// The clipboard write `/copy` asked for, for the next frame.
    clipboard_out: Option<String>,
    /// The feed's state once connected; the launch's before.
    pub feed_down: bool,
    /// The feed's last error line that was about no thread, so that a
    /// repeating one is said once.
    feed_error: Option<String>,
    /// Lines to print above everything else, in order, each once.
    notes: Vec<String>,
    /// How many of `notes` the screen has taken.
    notes_taken: usize,
    stop: StopState,
    notice: Option<TimedNotice>,
    escape: EscapeFilter,
    /// The width the composer is laid out at, for Up and Down.
    pub composer_width: usize,
    animation: bool,
    new_id: fn() -> String,
    /// The id a new thread is being claimed under.
    claiming: Option<String>,
    /// The id of the thread this session will claim with its first message
    /// while it has none: chosen once, and also the thread a command run
    /// before then is sent with.
    new_thread: Option<String>,
    /// A command run before the first message changed that thread (its
    /// result carried a hint about it): the server holds it now.
    new_thread_written: bool,
    /// The commands this session knows; empty (only the client's own) until
    /// one is cached or fetched.
    pub catalog: Catalog,
    catalog_state: CatalogState,
    /// What `GET /health` said the backend's version is.
    pub backend_version: String,
    panel: SlashPanel,
    form: Option<OpenForm>,
    /// Numbers the forms opened, so a result knows whether the form it
    /// answers is still the one on screen.
    forms_opened: u64,
    /// Commands typed and not yet run, oldest first. They run one at a time.
    commands: VecDeque<Pending>,
    /// The command the server is running for this session.
    command_out: Option<Pending>,
    /// A thread a command switched to, while it loads.
    switching: Option<Switching>,
    /// The reasoning label a command's state hint set (`None` inside: off),
    /// over what the overview said.
    pub reasoning_hint: Option<Option<String>>,
    /// A connection change on its way: nothing is sent until it answers.
    linking: Option<Running>,
    /// A file or health command of this client's on its way.
    local: Option<Running>,
}

impl Chat {
    pub fn new(
        api_url: String,
        history: History,
        appearance: Appearance,
        animation: bool,
        new_id: fn() -> String,
    ) -> Self {
        let mut chat = Self {
            phase: Phase::Connecting,
            api_url,
            user_id: "default".to_owned(),
            identity: None,
            latency_ms: None,
            thread: None,
            title: None,
            overview: None,
            session: Session::new(None),
            composer: Composer::new(history),
            queue: VecDeque::new(),
            busy: None,
            leaving: None,
            options: TranscriptOptions::default(),
            layout: StatusBarLayout::default(),
            theme: Theme::default(),
            colors: BTreeMap::new(),
            config_path: None,
            terminal: Terminal::default(),
            clipboard_out: None,
            feed_down: false,
            feed_error: None,
            notes: Vec::new(),
            notes_taken: 0,
            stop: StopState::default(),
            notice: None,
            escape: EscapeFilter::default(),
            composer_width: 0,
            animation,
            new_id,
            claiming: None,
            new_thread: None,
            new_thread_written: false,
            catalog: Catalog::default(),
            catalog_state: CatalogState::default(),
            backend_version: String::new(),
            panel: SlashPanel::default(),
            form: None,
            forms_opened: 0,
            commands: VecDeque::new(),
            command_out: None,
            switching: None,
            reasoning_hint: None,
            linking: None,
            local: None,
        };
        chat.set_appearance(appearance);
        chat
    }

    // ----- what the screen reads -------------------------------------------

    /// Notes not yet printed, marked as taken.
    pub fn take_notes(&mut self) -> Vec<String> {
        let fresh = self.notes[self.notes_taken..].to_vec();
        self.notes_taken = self.notes.len();
        fresh
    }

    /// Every note, for a replay.
    pub fn notes(&self) -> &[String] {
        &self.notes
    }

    /// The composer's context right now. A form's step takes no history
    /// and no suggestion, and masks a secret; a usage hint shown after a
    /// command takes the suggestion's place, and no key accepts it.
    pub fn context(&self) -> Context {
        let form = self.form.as_ref().map(|open| &open.form);
        Context {
            busy: self.busy.is_some(),
            history: form.is_none(),
            suggest: form.is_none() && self.usage_hint().is_empty(),
            secret: form.is_some_and(nym_core::form::Form::is_secret),
            width: self.composer_width,
        }
    }

    /// The notice for the status bar, if one is showing.
    pub fn notice(&self, now: Duration) -> Option<StatusNotice> {
        if let Some(timed) = &self.notice
            && timed.until.is_none_or(|until| now < until)
        {
            return Some(timed.notice.clone());
        }
        if let Some(out) = &self.command_out {
            // The command's words only: an argument may be a secret.
            let waiting = self.commands.len();
            return Some(info(&if waiting == 0 {
                format!("Running {}...", out.words)
            } else {
                format!("Running {} ({waiting} more waiting)...", out.words)
            }));
        }
        if let Some(running) = self.linking.as_ref().or(self.local.as_ref()) {
            return Some(info(&format!("Running {}...", running.words)));
        }
        match self.phase {
            Phase::Connecting => Some(info(&format!("Connecting to {}...", self.api_url))),
            Phase::Waiting => Some(info("Waiting for the backend")),
            Phase::Stuck | Phase::Ready | Phase::SignedOut => None,
        }
    }

    pub fn connection(&self) -> LinkState {
        match self.phase {
            Phase::Connecting => LinkState::Unknown,
            Phase::Waiting | Phase::Stuck | Phase::SignedOut => LinkState::Disconnected,
            Phase::Ready if self.feed_down => LinkState::Disconnected,
            Phase::Ready => LinkState::Ok {
                latency_ms: self.latency_ms,
            },
        }
    }

    /// What the activity segment says.
    pub fn activity(&self, now: Duration) -> Activity {
        if self.busy.is_none() {
            return Activity::Ready;
        }
        let since = self.session.turn.started_at.unwrap_or(now);
        let working = |phase, detail: String| Activity::Working {
            phase,
            elapsed: now.saturating_sub(since),
            detail,
        };
        if self.session.turn.status == TurnStatus::Queued {
            let holder = self
                .session
                .turn
                .queue
                .as_ref()
                .map(|queue| queue.holder.as_str())
                .filter(|holder| !holder.is_empty());
            return working(
                ActivityPhase::Waiting,
                holder.map_or_else(String::new, |holder| format!("thread lock: {holder}")),
            );
        }
        if self.session.turn.compacting.is_some() {
            return working(ActivityPhase::Compacting, String::new());
        }
        let reply = self
            .session
            .segment()
            .iter()
            .rev()
            .find_map(|entry| match entry {
                Entry::Assistant(message) => Some(message),
                _ => None,
            });
        let Some(reply) = reply.filter(|reply| reply.status == MessageStatus::Streaming) else {
            return Activity::Busy;
        };
        let quiet = now.saturating_sub(reply.phase_since);
        let phase = match reply.phase {
            ReplyPhase::Typing if quiet >= QUIET_TYPING => ActivityPhase::Finalizing,
            ReplyPhase::Processing if quiet >= QUIET_PROCESSING && !reply.reasoning_call => {
                ActivityPhase::Formulating
            }
            ReplyPhase::Processing => ActivityPhase::Processing,
            ReplyPhase::Thinking => ActivityPhase::Thinking,
            ReplyPhase::Typing => ActivityPhase::Typing,
            ReplyPhase::Formulating => ActivityPhase::Formulating,
            ReplyPhase::Waiting => ActivityPhase::Waiting,
            ReplyPhase::ProcessingResults => ActivityPhase::ProcessingResults,
        };
        working(phase, String::new())
    }

    /// Whether the bar animates a spinner.
    pub const fn animates(&self) -> bool {
        self.animation && self.busy.is_some()
    }

    /// The next moment the screen changes without anything happening: a
    /// held Escape runs out, a notice expires, a busy bar's time advances.
    /// `None` when the session is at rest, so an idle client wakes for
    /// nothing.
    pub fn deadline(&self, now: Duration) -> Option<Duration> {
        let notice = self
            .notice
            .as_ref()
            .and_then(|timed| timed.until)
            .filter(|until| *until > now);
        let busy = self.busy.as_ref().map(|_| {
            now + if self.animation {
                SPINNER_TICK
            } else {
                SECOND_TICK
            }
        });
        [self.escape.deadline(), notice, busy]
            .into_iter()
            .flatten()
            .min()
    }

    // ----- inputs ----------------------------------------------------------

    /// Time has passed: releases a held Escape.
    pub fn tick(&mut self, now: Duration) -> Vec<Effect> {
        if let Some(timed) = &self.notice
            && timed.until.is_some_and(|until| now >= until)
        {
            self.notice = None;
        }
        match self.escape.due(now) {
            Some(key) => self.handle_key(key, now),
            None => Vec::new(),
        }
    }

    /// A key arrived.
    pub fn key(&mut self, key: Key, now: Duration) -> Vec<Effect> {
        let mut effects = self.tick(now);
        if let Filtered::Key(key) = self.escape.key(key, now) {
            effects.extend(self.handle_key(key, now));
        }
        effects.extend(self.retry_catalog(now));
        effects
    }

    fn handle_key(&mut self, key: Key, now: Duration) -> Vec<Effect> {
        let context = self.context();
        // Every key is mapped, also one a panel takes: that ends a pending
        // Ctrl+X chord.
        let action = self.composer.map(key);
        if self.form.is_some() {
            return self.form_key(action, &context, now);
        }
        if let Some(effects) = self.panel_key(&action, now) {
            return effects;
        }
        let outcome = self.composer.apply(action, &context);
        self.outcome(outcome, now)
    }

    /// What the composer's answer to a key means for the session.
    fn outcome(&mut self, outcome: KeyOutcome, now: Duration) -> Vec<Effect> {
        match outcome {
            KeyOutcome::None | KeyOutcome::Abort | KeyOutcome::Complete(_) => Vec::new(),
            KeyOutcome::Submit(text) => self.submit(&text, now),
            KeyOutcome::Interrupt | KeyOutcome::Escape => {
                if self.busy.is_some() {
                    self.request_stop(now)
                } else {
                    if let Some(out) = &self.command_out {
                        // Nothing can be asked: the server has no way to
                        // stop a command. Said rather than pretended.
                        let text =
                            format!("{} cannot be stopped: the server finishes it.", out.words);
                        self.say(&text, now);
                    }
                    Vec::new()
                }
            }
            KeyOutcome::Exit => vec![Effect::Quit],
            KeyOutcome::Redraw => vec![Effect::Replay],
            KeyOutcome::OpenEditor => vec![Effect::OpenEditor(self.composer.text().to_owned())],
            KeyOutcome::RecallQueued => {
                // While the slash panel is up, Down is the panel's, also
                // when it has no row to move to.
                if !self.panel_open() {
                    self.recall_queue();
                }
                Vec::new()
            }
        }
    }

    /// The editor came back with this text (`None`: it failed, the draft
    /// stays).
    pub fn edited(&mut self, text: Result<String, String>, now: Duration) {
        match text {
            Ok(text) => {
                // Editors end a file with a line feed the user did not type.
                let text = text.strip_suffix('\n').unwrap_or(&text);
                let text = text.strip_suffix('\r').unwrap_or(text);
                self.composer.set_text(text);
            }
            Err(reason) => self.warn(&format!("Editor: {reason}"), now),
        }
    }

    /// A chat message: sent now, or queued behind what runs or waits.
    fn message(&mut self, text: &str, line: &str, now: Duration) -> Vec<Effect> {
        if self.cannot_send(now) {
            return Vec::new();
        }
        let mut effects = self.accept(text);
        effects.extend(self.send_or_queue(line.to_owned(), now));
        effects
    }

    /// Nothing can be sent in this session as it is: said, and the text
    /// stays where it can be copied, not promised a send.
    pub(super) fn cannot_send(&mut self, now: Duration) -> bool {
        let why = match self.phase {
            Phase::Stuck => "Not connected, so this cannot be sent. The reason is above.",
            Phase::SignedOut => "Not connected: /login or /reconnect first.",
            Phase::Connecting | Phase::Waiting | Phase::Ready => return false,
        };
        self.warn(why, now);
        true
    }

    /// Starts a turn for `message`, or queues it.
    fn send_or_queue(&mut self, message: String, now: Duration) -> Vec<Effect> {
        if self.can_send() {
            return self.start(message, now);
        }
        self.queue.push_back(message);
        // Said here too: a pinned bar may not show the count.
        let waiting = self.queue.len();
        if self.busy.is_some() {
            self.say(
                &format!("Queued ({waiting} waiting): sent when this turn ends."),
                now,
            );
        } else if let Some(left) = &self.leaving {
            let text = format!(
                "Queued ({waiting} waiting): sent once the message for thread {} has reached \
                 the server.",
                sanitize(&left.thread_id)
            );
            self.say(&text, now);
        } else if let Some(linking) = &self.linking {
            let text = format!(
                "Queued ({waiting} waiting): sent once {} has answered.",
                linking.words
            );
            self.say(&text, now);
        }
        Vec::new()
    }

    /// Messages typed and not sent yet.
    pub fn waiting_count(&self) -> usize {
        self.queue.len()
    }

    fn can_send(&self) -> bool {
        self.queue.is_empty() && self.nothing_in_the_way()
    }

    /// Nothing stops a message from going out now: connected, no turn
    /// running or being let go, no stop on its way, no switch loading.
    fn nothing_in_the_way(&self) -> bool {
        matches!(self.phase, Phase::Ready)
            && self.busy.is_none()
            && self.leaving.is_none()
            && self.stop.asked.is_none()
            && self.switching.is_none()
            && self.linking.is_none()
            && !self.asking()
    }

    /// One of `/login`'s own steps is open: what waits goes on once it is
    /// answered or closed.
    fn asking(&self) -> bool {
        self.form.as_ref().is_some_and(|open| open.local.is_some())
    }

    /// What waited goes on, now that nothing stands in its way.
    fn resume(&mut self, now: Duration) -> Vec<Effect> {
        let mut effects = self.send_next(now);
        effects.extend(self.next_command());
        effects
    }

    /// Echoes the message, opens its reply and starts the driver.
    fn start(&mut self, message: String, now: Duration) -> Vec<Effect> {
        let (thread_id, claim_first) = match &self.thread {
            Some(thread) => (thread.id.clone(), false),
            None => {
                let id = self.new_thread_id();
                self.claiming = Some(id.clone());
                (id, true)
            }
        };
        self.session.start_turn(&message, Vec::new(), now);
        self.busy = Some(Busy {
            thread_id: thread_id.clone(),
            message: message.clone(),
            sent: false,
            saw_event: false,
            saw_done: false,
            rejoining: false,
        });
        self.stop = StopState::default();
        vec![Effect::Send(TurnRequest {
            thread_id,
            message,
            claim_first,
        })]
    }

    /// The id the session claims its new thread under, chosen once.
    fn new_thread_id(&mut self) -> String {
        let new_id = self.new_id;
        self.new_thread.get_or_insert_with(new_id).clone()
    }

    /// The thread a command runs on: the open one, else the new thread this
    /// session will claim. The server reads that id without registering it
    /// (a read gate, `command_service.py` `execute`), and a command that
    /// writes to the thread claims it for this user, so the first message
    /// later goes to the same thread.
    fn command_thread(&mut self) -> String {
        match &self.thread {
            Some(thread) => thread.id.clone(),
            None => self.new_thread_id(),
        }
    }

    /// Sends the oldest waiting message when nothing stands in the way.
    fn send_next(&mut self, now: Duration) -> Vec<Effect> {
        if !self.nothing_in_the_way() {
            return Vec::new();
        }
        match self.queue.pop_front() {
            Some(message) => self.start(message, now),
            None => Vec::new(),
        }
    }

    /// Waiting messages go back to the user; returns how many.
    fn recall_queue(&mut self) -> usize {
        let waiting: Vec<String> = self.queue.drain(..).collect();
        self.hand_back(&waiting)
    }

    /// Hands `texts` back to the user (messages not sent, commands that
    /// cannot run), joined below the chat draft: the composer's, or, while
    /// a form has the composer, the one it put aside, which comes back when
    /// the form closes. A form's own field is never touched. Returns how
    /// many were handed back.
    fn hand_back(&mut self, texts: &[String]) -> usize {
        match &mut self.form {
            Some(open) => open.hand_back(texts),
            None => self.composer.restore(texts),
        }
    }

    /// Asks the backend to stop whatever holds the thread: this client's
    /// turn, or (by `/stop` at rest) one started elsewhere, a scheduled task
    /// or another device's, which this build does not draw.
    fn request_stop(&mut self, now: Duration) -> Vec<Effect> {
        let thread_id = match (&self.busy, &self.thread) {
            (Some(busy), _) => busy.thread_id.clone(),
            (None, Some(thread)) => thread.id.clone(),
            (None, None) => {
                self.say("Nothing is running.", now);
                return Vec::new();
            }
        };
        if self.stop.asked.is_some() {
            return Vec::new();
        }
        self.stop.asked = Some(thread_id.clone());
        self.notice = Some(TimedNotice {
            notice: info("Stopping..."),
            until: None,
        });
        vec![Effect::Stop { thread_id }]
    }

    /// The backend answered the stop request asked for `thread_id` (`Err`:
    /// it could not be asked). An answer for a stop asked before a thread
    /// switch is about a turn this session no longer follows: it changes
    /// nothing and hands nothing back.
    pub fn stopped(
        &mut self,
        thread_id: &str,
        answer: Result<StopOutcome, String>,
        now: Duration,
    ) -> Vec<Effect> {
        if self.stop.asked.as_deref() != Some(thread_id) {
            return Vec::new();
        }
        self.stop.asked = None;
        let mut returned: Vec<String> = Vec::new();
        let (text, level) = match answer {
            Ok(outcome) => {
                returned.extend(
                    outcome
                        .restored_prompts
                        .into_iter()
                        .map(|prompt| prompt.text),
                );
                match outcome.status {
                    StopStatus::Idle => {
                        // This client's request may not have become a turn
                        // yet: the stop would then have missed it.
                        if self.busy.as_ref().is_some_and(|busy| !busy.saw_event) {
                            self.stop.late = true;
                            ("Stop requested.", NoticeLevel::Info)
                        } else {
                            ("Nothing is running on this thread.", NoticeLevel::Info)
                        }
                    }
                    StopStatus::Stopping | StopStatus::Other(_) => {
                        // The backend has the turn now: an earlier answer
                        // of "nothing is running" needs no second try.
                        self.stop.late = false;
                        ("Stop requested.", NoticeLevel::Info)
                    }
                }
            }
            Err(_) => {
                // A new thread's turn may not exist for the backend yet
                // (its claim is still out): ask again when it shows.
                if self.busy.as_ref().is_some_and(|busy| !busy.saw_event) {
                    self.stop.late = true;
                }
                (
                    "Could not reach the backend to stop the turn.",
                    NoticeLevel::Warning,
                )
            }
        };
        returned.extend(self.queue.drain(..));
        let count = self.hand_back(&returned);
        let mut text = text.to_owned();
        if count > 0 {
            text.pop();
            text.push_str(&format!(
                ", {count} queued message{} returned to the composer.",
                if count == 1 { "" } else { "s" }
            ));
        }
        self.set_notice(&text, level, now);
        // A turn that ended while the stop was in flight left nothing
        // waiting (it was just handed back), so nothing is sent here.
        Vec::new()
    }

    /// The loader reports.
    /// Both say whether anything changed: a loader that repeats itself
    /// every retry is not a reason to repaint.
    pub fn waiting(&mut self, reason: &str) -> bool {
        let phase = std::mem::replace(&mut self.phase, Phase::Waiting);
        let noted = self.add_note(format!("{reason} Waiting for it."));
        noted || phase != Phase::Waiting
    }

    pub fn stuck(&mut self, reason: &str) -> bool {
        let phase = std::mem::replace(&mut self.phase, Phase::Stuck);
        let noted = self.add_note(reason.to_owned());
        // What waited cannot be sent in this session: back where it can be
        // read and copied.
        let returned = self.recall_queue() > 0;
        let commands = self.recall_commands() > 0;
        noted || returned || commands || phase != Phase::Stuck
    }

    /// Connected, and the thread (if one was asked for) is loaded. Messages
    /// typed meanwhile go out now, in order.
    pub fn connected(&mut self, connected: Connected, now: Duration) -> Vec<Effect> {
        self.phase = Phase::Ready;
        for warning in connected.warnings {
            self.add_note(warning);
        }
        self.catalog_connected(&connected.identity.id, &connected.backend_version);
        self.backend_version = connected.backend_version;
        self.identity = Some(connected.identity);
        self.latency_ms = Some(connected.latency_ms);
        if let Some(opened) = connected.opened {
            self.thread = Some(opened.thread);
            self.session = opened.session;
            self.overview = Some(opened.overview);
        }
        let mut effects = self.fetch_catalog();
        effects.extend(self.send_next(now));
        effects.extend(self.next_command());
        effects
    }

    /// The running turn reports.
    pub fn turn(&mut self, update: TurnUpdate, now: Duration) -> Vec<Effect> {
        if let Some(left) = self.leaving.take() {
            return self.turn_left(left, update, now);
        }
        match update {
            TurnUpdate::Claimed => {
                if let Some(id) = self.claiming.take() {
                    self.session.thread_id = Some(id.clone());
                    self.thread = Some(ThreadRef {
                        id,
                        title: String::new(),
                        updated_at: String::new(),
                        created_at: String::new(),
                    });
                }
                Vec::new()
            }
            TurnUpdate::Sent => {
                if let Some(busy) = &mut self.busy {
                    busy.sent = true;
                }
                Vec::new()
            }
            TurnUpdate::Event(parsed) => {
                let mut effects = Vec::new();
                if let Some(busy) = &mut self.busy {
                    busy.saw_event = true;
                    busy.saw_done |= matches!(parsed.event, Event::Done { .. });
                    if self.stop.late && self.stop.asked.is_none() {
                        self.stop.late = false;
                        self.stop.asked = Some(busy.thread_id.clone());
                        effects.push(Effect::Stop {
                            thread_id: busy.thread_id.clone(),
                        });
                    }
                }
                // A first turn names its thread; a thread that had a title
                // keeps it.
                let untitled = self.title.is_none()
                    && self
                        .thread
                        .as_ref()
                        .is_none_or(|thread| thread.title.trim().is_empty());
                // A turn sent on to another thread reports that thread's.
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
                self.session.apply(&parsed, now);
                effects
            }
            TurnUpdate::Oversized => {
                self.warn(
                    "The backend sent a message too large to read; it was skipped.",
                    now,
                );
                Vec::new()
            }
            TurnUpdate::Rejoining { .. } => {
                if let Some(busy) = &mut self.busy {
                    busy.rejoining = true;
                }
                self.notice = Some(TimedNotice {
                    notice: StatusNotice {
                        text: "Connection lost, rejoining the turn...".to_owned(),
                        level: NoticeLevel::Warning,
                    },
                    until: None,
                });
                Vec::new()
            }
            TurnUpdate::Rejoined => {
                if let Some(busy) = &mut self.busy {
                    busy.rejoining = false;
                }
                self.say("Rejoined the turn.", now);
                Vec::new()
            }
            TurnUpdate::Ended(end) => self.turn_ended(&end, now),
        }
    }

    fn turn_ended(&mut self, end: &TurnEnd, now: Duration) -> Vec<Effect> {
        let Some(busy) = self.busy.take() else {
            return Vec::new();
        };
        // A claim that never succeeded leaves no thread behind.
        self.claiming = None;
        self.stop.late = false;
        if matches!(&self.notice, Some(timed) if timed.until.is_none()) {
            self.notice = None;
        }
        let left_queued = self.session.turn.status == TurnStatus::Queued;
        if !busy.saw_done {
            // Nothing on the wire ended the turn (the request failed, the
            // turn was lost, the stream was only an acknowledgement): end
            // it here, so the reply stops reading as in progress.
            self.session.apply(&local_done(&busy.thread_id), now);
        }
        if left_queued && !busy.saw_done {
            self.note_in_transcript(
                "The message is queued behind a turn already running on this thread. Its reply \
                 will be in the thread's history.",
            );
        }
        if end.delivery == Delivery::NotSent {
            // The backend never took it: back where it can be sent again,
            // below whatever was typed since and ahead of what waited
            // behind it (handed back next).
            self.hand_back(std::slice::from_ref(&busy.message));
        }
        if self.session.turn.outcome == Outcome::Complete {
            self.send_next(now)
        } else {
            // Stopped or failed: what waited is the user's to send again.
            let count = self.recall_queue();
            if count > 0 {
                self.say(
                    &format!(
                        "{count} queued message{} returned to the composer.",
                        if count == 1 { "" } else { "s" }
                    ),
                    now,
                );
            }
            Vec::new()
        }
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
                effects.push(Effect::Detach);
                keeps_running(&left.thread_id)
            }
            TurnUpdate::Ended(end) if end.delivery == Delivery::NotSent => {
                self.hand_back(std::slice::from_ref(&left.message));
                format!("The message for thread {thread} was not sent; it is back in the composer.")
            }
            TurnUpdate::Ended(_) => format!(
                "The message for thread {thread} may not have reached the server; if it did, its \
                 reply will be in that thread's history."
            ),
            // Its claim, and its request's error, which its end follows:
            // the thread left's, not this one's.
            TurnUpdate::Claimed
            | TurnUpdate::Event(_)
            | TurnUpdate::Oversized
            | TurnUpdate::Rejoining { .. }
            | TurnUpdate::Rejoined => {
                self.leaving = Some(left);
                return effects;
            }
        };
        self.note_in_transcript(&note);
        effects.extend(self.send_next(now));
        effects
    }

    /// The thread to resume this session with: the one open, else the new
    /// thread a command already changed on the server.
    pub fn resume_thread(&self) -> Option<&str> {
        match &self.thread {
            Some(thread) => Some(&thread.id),
            None => self
                .new_thread
                .as_deref()
                .filter(|_| self.new_thread_written),
        }
    }

    /// The account's feed reports. `None` when it changed nothing here (most
    /// of the feed is other threads' traffic), so the loop need not repaint.
    pub fn feed(&mut self, item: FeedItem) -> Option<Vec<Effect>> {
        match item {
            FeedItem::Up | FeedItem::Down => {
                let down = item == FeedItem::Down;
                if self.feed_down == down {
                    return None;
                }
                self.feed_down = down;
                Some(Vec::new())
            }
            // A copy of another turn's event: the turn itself is the news.
            FeedItem::Event { fanout: true, .. } => None,
            FeedItem::Event { parsed, .. } => self.feed_event(&parsed),
        }
    }

    fn feed_event(&mut self, parsed: &Parsed) -> Option<Vec<Effect>> {
        // For this client, whatever thread is open.
        if let Event::Interactive {
            kind: InteractiveKind::CliConfig,
            payload,
        } = &parsed.event
        {
            return Self::cli_config(payload);
        }
        // The feed's own trouble, about no thread: said once, wherever the
        // session is.
        if let (None, Event::Error { content, .. }) = (&parsed.thread_id, &parsed.event) {
            let line = content.lines().next().unwrap_or_default().trim();
            if line.is_empty() || self.feed_error.as_deref() == Some(line) {
                return None;
            }
            self.feed_error = Some(line.to_owned());
            self.note_in_transcript(&format!("Backend event feed: {line}"));
            return Some(Vec::new());
        }
        let here = self.thread.as_ref().map(|thread| thread.id.as_str());
        if here.is_none() || parsed.thread_id.as_deref() != here {
            return None;
        }
        match &parsed.event {
            Event::Diagnostic {
                source_type,
                payload,
                ..
            } if source_type == "thread_updated" => {
                let title = text_of(payload, "title")?;
                if self.title.as_ref() == Some(&title) {
                    return None;
                }
                self.title = Some(title);
                Some(Vec::new())
            }
            Event::Interactive { kind, payload } => {
                let line = waiting_line(*kind, payload)?;
                self.note_in_transcript(&line);
                Some(Vec::new())
            }
            // A turn this client did not start (a scheduled task, a result
            // delivered after a stop, another client's work routed here).
            // Its output is not drawn yet, but saying nothing would leave
            // the thread busy, and later changed, for no visible reason.
            Event::TaskStarted { source, .. } => {
                let from = if source.is_empty() {
                    String::new()
                } else {
                    format!(" ({source})")
                };
                self.note_in_transcript(&format!(
                    "A background turn started on this thread{from}. This build does not show \
                     it live: its output will be in the thread's history."
                ));
                Some(Vec::new())
            }
            Event::TaskCompleted {
                error,
                error_message,
                ..
            } => {
                let line = match (error, error_message.is_empty()) {
                    (false, _) => {
                        "The background turn finished. Reopen the thread to read it.".to_owned()
                    }
                    (true, true) => "The background turn failed.".to_owned(),
                    (true, false) => format!("The background turn failed: {error_message}"),
                };
                self.note_in_transcript(&line);
                Some(Vec::new())
            }
            // The rest of such a turn is not drawn yet.
            _ => None,
        }
    }

    /// An agent's tool asked this client to read or change its status bar.
    /// The loop decides it, against the layout as saved (another client of
    /// this account may have changed the file since launch).
    fn cli_config(payload: &JsonMap) -> Option<Vec<Effect>> {
        let command_id = text_of(payload, "command_id")?;
        let command_type = text_of(payload, "command_type").unwrap_or_default();
        let args = payload
            .get("args")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        Some(vec![Effect::CliConfig {
            command_id,
            command_type,
            args,
        }])
    }

    /// The layout was changed and saved.
    pub fn layout_changed(&mut self, change: LayoutChange, now: Duration) {
        self.set_layout(change.layout);
        self.say(&change.notice, now);
    }

    fn set_layout(&mut self, layout: StatusBarLayout) {
        self.options.turn_layout.clone_from(&layout.turn);
        self.layout = layout;
    }

    /// The look the user chose, as the session uses it now.
    pub fn appearance(&self) -> Appearance {
        Appearance {
            colors: self.colors.clone(),
            tool_icon: (self.options.tool_icon != DEFAULT_TOOL_ICON)
                .then(|| self.options.tool_icon.clone()),
            layout: self.layout.clone(),
        }
    }

    /// Uses `appearance` from the next frame on: the live region at once,
    /// rows printed from then on, and every row on the next replay.
    fn set_appearance(&mut self, appearance: Appearance) {
        self.theme = appearance.theme();
        self.options.tool_icon = appearance.icon().to_owned();
        self.colors = appearance.colors;
        self.set_layout(appearance.layout);
    }

    /// The clipboard write for the next frame, once.
    pub fn take_clipboard(&mut self) -> Option<String> {
        self.clipboard_out.take()
    }

    // ----- small helpers ---------------------------------------------------

    /// Whether the note was new.
    fn add_note(&mut self, text: String) -> bool {
        // The loader repeats itself while it waits: say each thing once.
        let new = self.notes.last() != Some(&text);
        if new {
            self.notes.push(text);
        }
        new
    }

    /// Forgets the notes printed so far (`clear`).
    pub fn forget_notes(&mut self) {
        self.notes.clear();
        self.notes_taken = 0;
    }

    fn note_in_transcript(&mut self, text: &str) {
        self.session.note(text);
    }

    fn say(&mut self, text: &str, now: Duration) {
        self.set_notice(text, NoticeLevel::Info, now);
    }

    fn warn(&mut self, text: &str, now: Duration) {
        self.set_notice(text, NoticeLevel::Warning, now);
    }

    fn set_notice(&mut self, text: &str, level: NoticeLevel, now: Duration) {
        self.notice = Some(TimedNotice {
            notice: StatusNotice {
                text: text.to_owned(),
                level,
            },
            until: Some(now + NOTICE_TTL),
        });
    }
}

/// The line for a turn this session stopped following on a thread switch.
fn keeps_running(thread_id: &str) -> String {
    format!(
        "The turn on thread {} keeps running on the server; its reply will be in that thread's \
         history.",
        sanitize(thread_id)
    )
}

fn info(text: &str) -> StatusNotice {
    StatusNotice {
        text: text.to_owned(),
        level: NoticeLevel::Info,
    }
}

/// A string field of a payload, cleaned, when it has text.
fn text_of(payload: &JsonMap, key: &str) -> Option<String> {
    payload
        .get(key)
        .and_then(Value::as_str)
        .map(|text| sanitize(text.trim()).into_owned())
        .filter(|text| !text.is_empty())
}

/// The `done` this client makes for a turn the wire never ended.
fn local_done(thread_id: &str) -> Parsed {
    Parsed {
        thread_id: Some(thread_id.to_owned()),
        seq: None,
        event: Event::Done {
            context_stats: JsonMap::new(),
            model: String::new(),
            title: String::new(),
            status: "complete".to_owned(),
            tool_call_count: None,
            dispatched_to: JsonMap::new(),
        },
    }
}

/// What to say in the transcript when something waits for the user that
/// this build cannot answer (the forms arrive with milestone 5), or when it
/// was answered elsewhere.
fn waiting_line(kind: InteractiveKind, payload: &JsonMap) -> Option<String> {
    let field = |key: &str| text_of(payload, key);
    match kind {
        InteractiveKind::HookApproval => {
            let record = field("record_id")?;
            let tool = field("tool_name").unwrap_or_else(|| "a tool".to_owned());
            let prompt = field("prompt").map_or_else(String::new, |prompt| format!(" ({prompt})"));
            Some(format!(
                "Approval needed: {tool}{prompt}. This build cannot answer it: use the desktop \
                 app, or `/hooks approve {record}` (or `deny`) in another client. No answer \
                 means deny."
            ))
        }
        InteractiveKind::HookApprovalResolved => {
            let tool = field("tool_name").unwrap_or_else(|| "tool call".to_owned());
            let by = field("resolved_by").map_or_else(String::new, |by| format!(" ({by})"));
            Some(match field("outcome").as_deref() {
                Some("approved") => format!("Approved {tool}{by}"),
                Some("denied") => format!("Denied {tool}{by}"),
                Some("timeout") => format!("Approval timed out; {tool} was denied."),
                Some("aborted") => format!("Turn cancelled; {tool} was denied."),
                _ => format!("Approval for {tool} is no longer pending."),
            })
        }
        InteractiveKind::FallbackPrompt => {
            let record = field("record_id")?;
            let from = field("from_model").unwrap_or_else(|| "the model".to_owned());
            let to = field("to_model").unwrap_or_else(|| "the fallback model".to_owned());
            let why = if field("kind").as_deref() == Some("refusal") {
                format!("{from} refused this turn")
            } else {
                format!("{from} is failing")
            };
            Some(format!(
                "Model swap consent: {why}. Swap to {to}? This build cannot answer it: use the \
                 desktop app, or `/fallback approve {record} <minutes>` (or `/fallback deny \
                 {record}`) in another client. No answer means the swap goes ahead."
            ))
        }
        InteractiveKind::FallbackPromptResolved => {
            let note = field("note");
            Some(note.unwrap_or_else(|| match field("outcome").as_deref() {
                Some("approved") => "Model swap approved.".to_owned(),
                Some("denied") => "Model swap denied.".to_owned(),
                _ => "The model swap question is no longer pending.".to_owned(),
            }))
        }
        InteractiveKind::CliConfig => None,
    }
}

/// The bare word `help`: the keys. `/help` lists the commands.
const KEY_HELP: &str = "Enter sends; Ctrl+J or Alt+Enter starts a new line. Ctrl+C clears the draft, or \
                        stops a running turn (so does Esc). Ctrl+D on an empty draft leaves. Up and Down \
                        walk the history, Ctrl+R searches it, Ctrl+X Ctrl+E opens $EDITOR, Ctrl+L redraws. \
                        Type / for the commands (Tab completes, Enter runs, Esc closes the list); /help \
                        lists them all. The bare words exit, quit, q and clear work too.";

#[cfg(test)]
mod tests;
