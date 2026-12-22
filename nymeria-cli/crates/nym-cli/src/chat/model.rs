//! The chat session as a state machine: everything the session knows and
//! every decision it makes, with no I/O and no clock of its own.
//!
//! The loop around it (`chat/mod.rs`) feeds it what happened (a key, an
//! update from the loader, from the running turn, from the feed, the answer
//! to a stop request, time passing) and carries out the [`Effect`]s it
//! returns. Time comes in as `now`, a duration from the session's start, the
//! same clock the reducer is given.
//!
//! Every message typed for the thread belongs to the steering machine
//! ([`Chat::steering`], `model/steer.rs`): it starts a turn, goes into the
//! running one, or waits in the queued panel, and comes back to the
//! composer on a stop, a recall or a failed turn. Every request's stream is
//! keyed by the machine's message id. Everything handed back goes through
//! [`Chat::hand_back`]: into the composer, or, while a form has it, into
//! the chat draft the form put aside, which comes back when the form
//! closes, or, while the editor has the draft, below the editor's text
//! (`model/away.rs`). Leaving during a turn asks first (`model/leave.rs`).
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
//! (`/doctor terminal`, `/doctor api`), `model/rewind.rs` (`/retry`,
//! `/undo`). `model/attach.rs` is a message's `@file` attachments and the
//! `@path` menu. `model/watching.rs` shows the turns this client did not start
//! on the open thread (the watcher, `nym_core::watch`); `model/prompts.rs`
//! answers the prompts a turn waits on from a form.

use std::collections::{BTreeMap, VecDeque};
use std::ops::Range;
use std::time::Duration;

use nym_core::command::{Catalog, SlashPanel};
use nym_core::composer::{
    Action, Composer, Context, History, Key, Outcome as KeyOutcome, PasteBursts, paste_text,
};
use nym_core::event::{Event, InteractiveKind, JsonMap, Parsed};
use nym_core::state::{
    CommandExchange, CommandLevel, Entry, MessageStatus, Phase as ReplyPhase, Session, TurnStatus,
};
use nym_core::steering::{Message, MessageId, Steering, Ticket};
use nym_core::text::{one_line, sanitize, sentence};
use nym_core::watch::{self, FeedEvent, Watch};
use nym_protocol::{Delivery, Identity, ThreadOverview, shown_address};
use nym_render::status::{
    Activity, ActivityPhase, Connection as LinkState, LayoutChange, NoticeLevel, StatusBarLayout,
    StatusNotice, notice_is_cut,
};
use nym_render::theme::DEFAULT_TOOL_ICON;
use nym_render::{Theme, TranscriptOptions};
use nym_term::caps::{Clipboard, TerminalInfo};
use serde_json::Value;

use self::attach::{Attached, Checking};
pub use self::attach::{Check, Checked};
use self::away::Away;
use self::commands::{CatalogState, CommandLine, Pending, Switching};
pub use self::files::{DownloadRequest, ExportRequest, Saved};
use self::leave::Quitting;
pub use self::link::{Link, LinkOutcome, Linked};
use self::panels::OpenForm;
use self::prompts::Prompts;
use self::rewind::Rewinding;
pub use self::rewind::rewind_failed;
use self::steer::Steered;
use self::watching::{Arrival, Opening, Watched};
pub use self::watching::{Heard, WatchEffect};
use super::clipboard_io::{Native, Order, Tool};
use super::escape::{ESCAPE_WAIT, EscapeFilter, Filtered};
use crate::config::{LeaveChoice, Origin};
use crate::connect::Backend;
use crate::look::{Appearance, AppearanceEdit};
use crate::nearby;
use crate::threads::ThreadRef;
use crate::turn_io::{TurnEnd, TurnRequest, TurnUpdate};

mod appearance;
mod attach;
mod away;
mod commands;
mod doctor;
mod files;
mod inspect;
mod leave;
mod link;
mod panels;
mod prompts;
mod rewind;
mod steer;
mod watching;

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

/// Nothing can be asked of the backend until the user signs in or connects
/// again.
pub(in crate::chat) const NOT_CONNECTED: &str = "Not connected. Run /login or /reconnect.";
/// Nothing can be asked of the backend yet, and the loader keeps trying.
const STILL_TRYING: &str = "Not connected yet; still trying.";
/// A command that works on the thread's messages, before the first one.
const NO_THREAD: &str = "This thread has no messages yet. Send one first.";
/// One event of a turn's stream was dropped for its size.
const TOO_LARGE: &str = "Skipped part of a reply: too large to read.";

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
    /// Start the driver of this message's request; report its updates with
    /// [`Chat::stream`].
    Send {
        id: MessageId,
        request: TurnRequest,
    },
    /// Ask the backend to stop the thread's turn, and report with
    /// [`Chat::stopped`].
    Stop {
        ticket: Ticket,
        thread_id: String,
    },
    /// Take a queued message back (`DELETE /threads/{thread_id}/queue/
    /// {prompt_id}`), and report with [`Chat::withdrawn`].
    Withdraw {
        ticket: Ticket,
        thread_id: String,
        prompt_id: String,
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
    /// Stop reading this request's stream: a turn a switch left, or a
    /// message sent into it, that has reached the server. It goes on there.
    Release(MessageId),
    /// Keep what leaving during a turn does in `cli.json`, and report with
    /// [`Chat::leave_choice_saved`].
    SaveLeaving(LeaveChoice),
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
    /// Give the text to the first of these clipboard programs on PATH, off
    /// the loop, and report with [`Chat::copy_done`].
    Copy {
        text: String,
        tools: Vec<Tool>,
    },
    /// Ask the disk about a message's files, off the loop, and report with
    /// [`Chat::checked`] and the same ticket.
    Check {
        ticket: u64,
        check: Check,
    },
    /// List what the `@path` being completed may name, off the loop, and
    /// report with [`Chat::paths_listed`].
    ListPaths(String),
    /// Read the thread's history with its hidden anchors, off the loop, and
    /// report with [`Chat::history_read`]: what a rewind would take back.
    ReadHistory {
        thread_id: String,
    },
    /// Take the thread back to before this message (`POST /threads/{id}/
    /// rewind`, `to_message_id`) and report with [`Chat::rewound`].
    Rewind {
        thread_id: String,
        message_id: String,
    },
    /// These transcript entries were taken out of the state (`/undo`,
    /// `/retry`): their rows stay printed, and what followed them is not
    /// printed again.
    Removed(Range<usize>),
    /// The watcher's and the prompts' requests (`model/watching.rs`).
    Watch(WatchEffect),
}

/// What the loader, the feed and the stop request report, as the model
/// takes them.
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // One at a time, passed along and consumed at once.
pub enum FeedItem {
    /// The feed is connected.
    Up,
    /// The feed is down; the listener keeps trying. `Some`: what the last
    /// attempt says of the backend; `None`: the connection was lost, which
    /// says nothing yet.
    Down(Option<Backend>),
    /// One event of the account's feed, with the marks its raw payload
    /// carries (a copy made for a queued prompt's stream, its task).
    Event(FeedEvent),
}

/// The thread on screen and what the server said about it when it was
/// opened: its history with the hidden anchors (`loader::messages`), drawn
/// as the watcher says, and its status, the watcher's first look.
#[derive(Clone, Debug)]
pub struct Opened {
    pub thread: ThreadRef,
    pub history: Value,
    pub status: Option<watch::Status>,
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
    pub origin: Origin,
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
    /// The clipboard programs that can reach this machine's clipboard.
    pub native: Native,
}

impl Default for Terminal {
    fn default() -> Self {
        Self {
            info: TerminalInfo::conservative(),
            term: String::new(),
            program: None,
            columns: 0,
            rows: 0,
            native: Native::default(),
        }
    }
}

impl Terminal {
    /// Whether `/copy` tries a clipboard program before the terminal: only
    /// on this machine (over SSH the program would fill the remote
    /// machine's clipboard, and OSC 52 is the route that reaches the
    /// user's), only where one can reach the clipboard, and only where the
    /// terminal is not known to take OSC 52, unless `NYM_CLIPBOARD=native`
    /// says to anyway. Never inside GNU screen, nor with
    /// `NYM_CLIPBOARD=terminal`.
    pub fn native_first(&self) -> bool {
        !self.info.remote
            && !self.native.tools.is_empty()
            && match self.native.order {
                Order::Program => true,
                Order::Terminal(_) => false,
                Order::Unsure => matches!(
                    self.info.clipboard,
                    Clipboard::Unknown | Clipboard::Refused(_)
                ),
            }
    }
}

/// The turn this client is running.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Busy {
    /// The machine's id for the message it answers, which keys its stream.
    id: MessageId,
    pub thread_id: String,
    /// The message as sent, to hand back when the backend never took it.
    pub message: String,
    /// The backend took the message: its stream opened.
    sent: bool,
    /// The stream delivered its own `done`.
    saw_done: bool,
    /// The stream was lost and the driver is rejoining the turn.
    pub rejoining: bool,
    /// The server would not take it into a busy thread (images cannot be
    /// queued): it comes back to the composer when the turn ends.
    refused: bool,
    /// Its files are being read: nothing was sent yet, and leaving now
    /// leaves it unsent.
    reading: bool,
}

/// Something printed above the welcome panel and outside the transcript,
/// which the thread's history replaces at the connection.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Note {
    /// A line of this client's own.
    Said(String),
    /// What a command answered before the connection, drawn as a command's
    /// output (a table, a card), without its line.
    Answer { output: String, level: CommandLevel },
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct TimedNotice {
    notice: StatusNotice,
    /// `None`: until something replaces or clears it.
    until: Option<Duration>,
}

pub struct Chat {
    pub phase: Phase,
    /// The backend address as it may be shown ([`shown_address`]), cleaned.
    pub api_url: String,
    /// The user the session acts as (`default`: the token's own).
    pub user_id: String,
    /// Where the address and the token came from, for `/doctor api`.
    pub origin: Origin,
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
    /// Every message typed for the thread until it is a turn, or back in
    /// the composer: the queued panel's rows.
    pub steering: Steering,
    /// Messages sent into the running turn whose own streams are read.
    steered: BTreeMap<MessageId, Steered>,
    /// The files of messages the machine holds, until their turns start.
    attached: BTreeMap<MessageId, Attached>,
    /// A submit whose files the disk is being asked about.
    checking: Option<Checking>,
    /// The last check sent out: an answer to an earlier one, let go, is
    /// dropped.
    check_ticket: u64,
    /// The last submit was refused for its files, and the draft kept: the
    /// prompt says so until the next submit.
    submit_refused: bool,
    /// `/undo` or `/retry`: the rewind on its way, and what follows it.
    rewinding: Option<Rewinding>,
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
    /// What `/copy` gave a clipboard program, kept for the terminal's route
    /// should the program fail.
    copying: Option<(&'static str, String)>,
    /// The feed's state once connected; the launch's before.
    pub feed_down: bool,
    /// The last health check, or the feed's last attempt to connect again,
    /// was answered with a failure, and the backend has answered nothing
    /// well since.
    failing: bool,
    /// Why the launch waits, as last said.
    awaited: Option<String>,
    /// The feed's last error line that was about no thread, so that a
    /// repeating one is said once.
    feed_error: Option<String>,
    /// What to print above everything else, in order, each once.
    notes: Vec<Note>,
    /// How many of `notes` the screen has taken.
    notes_taken: usize,
    /// What the answer to the user's stop said became of the turn on
    /// screen (or, while leaving, of the turn a switch left), for the way
    /// out.
    stop_said: Option<String>,
    /// The user's last stop was asked with no turn on screen (`/stop` at
    /// rest): its "Stop requested." is the only word of it, so it stays.
    stop_at_rest: bool,
    notice: Option<TimedNotice>,
    /// The terminal is handed to the editor or a pager.
    away: Option<Away>,
    /// Notices said meanwhile and not shown since.
    unseen: VecDeque<StatusNotice>,
    escape: EscapeFilter,
    /// Pastes told apart by their speed, after the Escape filter (so the
    /// rest of a key split after its Escape is still dropped). Off until
    /// the session sets it from [`TerminalInfo::paste_bursts`].
    pub bursts: PasteBursts,
    /// The form open when the paste detector began to hold the keys it
    /// holds (`None`: the chat draft had the composer), so they go where
    /// they were typed.
    held_in: Option<u64>,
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
    /// What leaving during a turn does without asking (`cli.json`).
    pub leave_default: Option<LeaveChoice>,
    /// Leaving, once the stop asked on the way out is answered.
    quitting: Option<Quitting>,
    /// What became of saving the answer to leaving, for the way out.
    saved_note: Option<String>,
    /// Turns this client did not start on the open thread.
    watch: Watch,
    /// Such a turn on screen.
    watched: Option<Watched>,
    /// The stream read only to learn a turn's end (`Follow`), and how it
    /// ended so far.
    following: Option<(watch::Ticket, watch::FollowEnd)>,
    /// The history the watcher is opening the thread with.
    opening: Option<Opening>,
    /// The thread is being read again to show it in place: the length the
    /// transcript had then (what follows is kept).
    reopening: Option<usize>,
    /// Prompts a turn waits on (`model/prompts.rs`).
    prompts: Prompts,
}

impl Chat {
    pub fn new(
        api_url: &str,
        history: History,
        appearance: Appearance,
        animation: bool,
        new_id: fn() -> String,
    ) -> Self {
        // The thread a first message claims, chosen now: the machine sends
        // its messages there until a thread is opened.
        let new_thread = new_id();
        let mut chat = Self {
            phase: Phase::Connecting,
            api_url: shown(api_url),
            user_id: "default".to_owned(),
            origin: Origin::default(),
            identity: None,
            latency_ms: None,
            thread: None,
            title: None,
            overview: None,
            session: Session::new(None),
            composer: Composer::new(history),
            steering: Steering::new(&new_thread),
            steered: BTreeMap::new(),
            attached: BTreeMap::new(),
            checking: None,
            check_ticket: 0,
            submit_refused: false,
            rewinding: None,
            busy: None,
            leaving: None,
            options: TranscriptOptions::default(),
            layout: StatusBarLayout::default(),
            theme: Theme::default(),
            colors: BTreeMap::new(),
            config_path: None,
            terminal: Terminal::default(),
            clipboard_out: None,
            copying: None,
            feed_down: false,
            failing: false,
            awaited: None,
            feed_error: None,
            notes: Vec::new(),
            notes_taken: 0,
            stop_said: None,
            stop_at_rest: false,
            notice: None,
            away: None,
            unseen: VecDeque::new(),
            escape: EscapeFilter::default(),
            bursts: PasteBursts::default(),
            held_in: None,
            composer_width: 0,
            animation,
            new_id,
            claiming: None,
            new_thread: Some(new_thread),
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
            leave_default: None,
            quitting: None,
            saved_note: None,
            watch: Watch::new(),
            watched: None,
            following: None,
            opening: None,
            reopening: None,
            prompts: Prompts::default(),
        };
        chat.set_appearance(appearance);
        chat
    }

    // ----- what the screen reads -------------------------------------------

    /// Notes not yet printed, marked as taken.
    pub fn take_notes(&mut self) -> Vec<Note> {
        let fresh = self.notes[self.notes_taken..].to_vec();
        self.notes_taken = self.notes.len();
        fresh
    }

    /// Every note, for a replay.
    pub fn notes(&self) -> &[Note] {
        &self.notes
    }

    /// The composer's context right now. A form's step takes no history
    /// and no suggestion, and masks a secret; a usage hint shown after a
    /// command takes the suggestion's place, and no key accepts it.
    pub fn context(&self) -> Context {
        let form = self.form.as_ref().map(|open| &open.form);
        Context {
            // A turn on screen (also one started elsewhere): Ctrl+C stops
            // it. While the machine settles what one left, a draft is
            // cleared as at rest.
            busy: self.running(),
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
            Phase::Waiting => Some(StatusNotice {
                level: NoticeLevel::Warning,
                ..info("Waiting for the backend")
            }),
            Phase::Stuck | Phase::Ready | Phase::SignedOut => None,
        }
    }

    pub fn connection(&self) -> LinkState {
        match self.phase {
            Phase::Connecting => LinkState::Unknown,
            Phase::SignedOut => LinkState::Disconnected,
            // It answers, and not as it should (D191).
            _ if self.failing => LinkState::Error,
            Phase::Waiting | Phase::Stuck => LinkState::Disconnected,
            Phase::Ready if self.feed_down => LinkState::Disconnected,
            Phase::Ready => LinkState::Ok {
                latency_ms: self.latency_ms,
            },
        }
    }

    /// A turn is on screen: this client's, or one it did not start.
    pub fn running(&self) -> bool {
        self.busy.is_some() || self.watched.is_some()
    }

    /// What the activity segment says.
    pub fn activity(&self, now: Duration) -> Activity {
        if !self.running() {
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
                format!("for {}", holder.unwrap_or("another turn")),
            );
        }
        if let Some(message) = &self.session.turn.compacting {
            // The server's stock message only repeats the label beside it.
            let stock = message.trim().to_lowercase().starts_with("compacting");
            let detail = if stock { "" } else { message };
            return working(ActivityPhase::Compacting, detail.to_owned());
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

    /// Whether the last submit was refused for its files.
    pub const fn submit_refused(&self) -> bool {
        self.submit_refused
    }

    /// Whether the bar animates a spinner.
    pub fn animates(&self) -> bool {
        self.animation && self.running()
    }

    /// The next moment the screen changes without anything happening: a
    /// held Escape runs out, a paste goes quiet, a notice expires, a busy
    /// bar's time advances.
    /// `None` when the session is at rest, so an idle client wakes for
    /// nothing.
    pub fn deadline(&self, now: Duration) -> Option<Duration> {
        let notice = self
            .notice
            .as_ref()
            .and_then(|timed| timed.until)
            .filter(|until| *until > now);
        let unseen = (self.notice.is_none() && !self.unseen.is_empty()).then_some(now);
        let busy = self.running().then(|| {
            now + if self.animation {
                SPINNER_TICK
            } else {
                SECOND_TICK
            }
        });
        [
            self.escape.deadline(),
            self.bursts.deadline(),
            notice,
            unseen,
            busy,
        ]
        .into_iter()
        .flatten()
        .min()
    }

    // ----- inputs ----------------------------------------------------------

    /// Time has passed: releases a held Escape, and the keys held to see
    /// whether they are a paste (a paste that went quiet, whole); a prompt
    /// the screen was freed for opens.
    pub fn tick(&mut self, now: Duration) -> Vec<Effect> {
        if let Some(timed) = &self.notice
            && timed.until.is_some_and(|until| now >= until)
        {
            self.notice = None;
        }
        self.say_unseen(now);
        // An Escape the filter lets go counts from when it was pressed: one
        // pressed with a paste came with it (D139).
        let pressed = self
            .escape
            .deadline()
            .map_or(now, |until| until.saturating_sub(ESCAPE_WAIT));
        let mut effects = match self.escape.due(now) {
            Some(key) => self.through_bursts(key, pressed, now),
            None => Vec::new(),
        };
        let held = self.bursts.due(now);
        effects.extend(self.hand_on_held(held, now));
        self.open_waiting_prompt(now);
        effects
    }

    /// A key arrived.
    pub fn key(&mut self, key: Key, now: Duration) -> Vec<Effect> {
        let mut effects = self.tick(now);
        if let Filtered::Key(key) = self.escape.key(key, now) {
            effects.extend(self.through_bursts(key, now, now));
        }
        effects.extend(self.retry_catalog(now));
        self.open_waiting_prompt(now);
        effects
    }

    /// A key past the Escape filter, pressed at `arrived`, through the
    /// paste detector: what the detector held goes where it was typed,
    /// then the key itself, when not held, to whatever takes keys now.
    fn through_bursts(&mut self, key: Key, arrived: Duration, now: Duration) -> Vec<Effect> {
        let holding = self.bursts.deadline().is_some();
        let released = self.bursts.key(key, arrived);
        let starts = self.bursts.deadline().is_some() && (!holding || !released.held.is_empty());
        let mut effects = self.hand_on_held(released.held, now);
        if let Some(key) = released.key {
            effects.extend(self.handle_key(key, now));
        }
        if starts {
            // Typed after everything handled above, so into what has the
            // composer now.
            self.held_in = self.form_id();
        }
        effects
    }

    /// Keys the paste detector held, handed on where they were typed. A
    /// form that opened or closed by itself while they were held (a
    /// command's answer, a prompt's end) does not take them: typed into the
    /// chat draft, their text joins it where the form put it aside; typed
    /// into a form that has gone, they went with it.
    fn hand_on_held(&mut self, keys: Vec<Key>, now: Duration) -> Vec<Effect> {
        let mut effects = Vec::new();
        if self.form_id() == self.held_in {
            for key in keys {
                effects.extend(self.handle_key(key, now));
            }
        } else if self.held_in.is_none() {
            self.join_put_aside(&paste_text(&keys));
        }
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
        let enter = action == Action::Enter;
        let outcome = self.composer.apply(action, &context);
        if enter && self.composer.text().is_empty() {
            // Nothing to send, and so nothing wrong with it.
            self.submit_refused = false;
        }
        self.outcome(outcome, now)
    }

    /// What the composer's answer to a key means for the session.
    fn outcome(&mut self, outcome: KeyOutcome, now: Duration) -> Vec<Effect> {
        match outcome {
            KeyOutcome::None | KeyOutcome::Abort => Vec::new(),
            KeyOutcome::Interrupt | KeyOutcome::Escape
                if self.checking.is_some() && self.busy.is_none() =>
            {
                self.let_check_go(now)
            }
            KeyOutcome::Complete(request) => vec![Effect::ListPaths(request.prefix)],
            KeyOutcome::Submit(text) => self.submit(&text, now),
            KeyOutcome::Interrupt | KeyOutcome::Escape => {
                if self.busy.is_some() || self.steering.busy() {
                    self.request_stop(now)
                } else {
                    if let Some(out) = &self.command_out {
                        // Nothing can be asked: the server has no way to
                        // stop a command. Said rather than pretended.
                        let text =
                            format!("{} cannot be stopped: the backend finishes it.", out.words);
                        self.say(&text, now);
                    }
                    Vec::new()
                }
            }
            KeyOutcome::Exit => self.leave(now),
            KeyOutcome::Redraw => vec![Effect::Replay],
            KeyOutcome::OpenEditor => {
                self.handing_draft_off();
                vec![Effect::OpenEditor(self.composer.text().to_owned())]
            }
            KeyOutcome::RecallQueued => {
                // While the slash panel is up, Down is the panel's, also
                // when it has no row to move to.
                if self.panel_open() {
                    Vec::new()
                } else {
                    self.steer(now, Steering::recall_asked)
                }
            }
        }
    }

    /// The editor came back with this text (`Err`: it failed, the draft
    /// stays). The text is the chat draft, also when a form opened
    /// meanwhile, with what came back since below it.
    pub fn edited(&mut self, text: Result<String, String>, now: Duration) {
        let failed = match text {
            Ok(text) => {
                // Editors end a file with a line feed the user did not type.
                let text = text.strip_suffix('\n').unwrap_or(&text);
                let text = text.strip_suffix('\r').unwrap_or(text);
                self.set_draft(text);
                None
            }
            Err(reason) => Some(reason),
        };
        self.handed_back(failed, now);
    }

    /// A chat message, for the steering machine. One that may name files
    /// waits for the disk's answer first (`model/attach.rs`).
    fn message(&mut self, text: &str, line: &str, now: Duration) -> Vec<Effect> {
        if self.cannot_send(now) || self.switch_loading(now) || self.checking_or_rewinding(now) {
            return Vec::new();
        }
        if nym_core::attach::may_name_files(line) {
            return self.check(
                Checking::Message(text.to_owned()),
                Check::Line(line.to_owned()),
            );
        }
        self.send_typed(text, Message::new(line), Vec::new(), now)
    }

    /// A typed message whose files (if any) were checked: the submit is
    /// taken and the machine has it.
    fn send_typed(
        &mut self,
        text: &str,
        message: Message,
        files: Vec<std::path::PathBuf>,
        now: Duration,
    ) -> Vec<Effect> {
        let mut effects = self.accept(text);
        effects.extend(self.submit_message(message, files, now));
        if self.steering.rows().last().is_some_and(|row| !row.sent) {
            self.say_why_it_waits(now);
        }
        effects
    }

    /// A message kept here while nothing on screen says why: a message for
    /// the thread a switch left, or a connection change, is on its way.
    fn say_why_it_waits(&mut self, now: Duration) {
        let waiting = self.steering.rows().iter().filter(|row| !row.sent).count();
        let until = if self.leaving.is_some() {
            "the other thread's message is".to_owned()
        } else if let Some(linking) = &self.linking {
            format!("{} has answered", linking.words)
        } else {
            return;
        };
        self.say(&format!("Queued ({waiting}): sent once {until}."), now);
    }

    /// Nothing can be sent in this session as it is: said, and the text
    /// stays where it can be copied, not promised a send.
    pub(super) fn cannot_send(&mut self, now: Duration) -> bool {
        let held = matches!(self.phase, Phase::Stuck | Phase::SignedOut);
        if held {
            self.warn(NOT_CONNECTED, now);
        }
        held
    }

    /// A thread a command switched to is loading: a message typed now could
    /// only be steered into the turn of the thread being left, so it stays
    /// in the composer until the thread is open.
    fn switch_loading(&mut self, now: Duration) -> bool {
        let loading = self.switching.is_some();
        if loading {
            self.warn("Not sent: the thread is still opening. Try again.", now);
        }
        loading
    }

    /// One of `/login`'s steps, the question about leaving, or `/undo`'s,
    /// is open: what waits goes on once it is answered or closed. A prompt
    /// holds nothing back: it is the turn's question, not this client's.
    fn asking(&self) -> bool {
        self.form
            .as_ref()
            .and_then(|open| open.local.as_ref())
            .is_some_and(|local| !matches!(local, panels::Local::Prompt { .. }))
    }

    /// What waited goes on, now that nothing stands in its way.
    fn resume(&mut self, now: Duration) -> Vec<Effect> {
        let mut effects = self.release(now);
        effects.extend(self.next_command());
        effects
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

    /// Hands `texts` back to the user (messages not sent, commands that
    /// cannot run), joined below the chat draft: the composer's, or, while
    /// a form has the composer, the one it put aside, which comes back when
    /// the form closes. A form's own field is never touched, and while the
    /// editor has the draft they wait for its text.
    fn hand_back(&mut self, texts: &[String]) {
        if self.waits_for_the_editor(texts) {
            return;
        }
        match &mut self.form {
            Some(open) => open.hand_back(texts),
            None => {
                self.composer.restore(texts);
            }
        }
    }

    /// The loader reports. `failing`: the backend answered, with a failure.
    /// Both say whether anything changed: a loader that repeats itself
    /// every retry is not a reason to repaint, nor to say again what was
    /// said, whatever else was said since.
    pub fn waiting(&mut self, reason: &str, failing: bool) -> bool {
        let phase = std::mem::replace(&mut self.phase, Phase::Waiting);
        self.failing = failing;
        let news = self.awaited.as_deref() != Some(reason);
        if news {
            self.awaited = Some(reason.to_owned());
            self.add_note(format!(
                "{} Trying again; you can type meanwhile.",
                sentence(reason)
            ));
        }
        news || phase != Phase::Waiting
    }

    /// The first connection is at this address: the launch's, or a saved
    /// login's own spelling of it.
    pub fn set_address(&mut self, api_url: &str) {
        self.api_url = shown(api_url);
    }

    /// A backend answers at another address on this machine.
    pub fn nearby(&mut self, address: &str) {
        self.add_note(nearby::hint(address));
    }

    /// `None` when nothing changed.
    pub fn stuck(&mut self, reason: &str, failing: bool, now: Duration) -> Option<Vec<Effect>> {
        let phase = std::mem::replace(&mut self.phase, Phase::Stuck);
        self.failing = failing;
        let noted = self.add_note(reason.to_owned());
        // What waited cannot be sent in this session: back where it can be
        // read and copied.
        let returned = self.steering.count() > 0;
        let effects = self.steer(now, Steering::recall_asked);
        let commands = self.recall_commands() > 0;
        (noted || returned || commands || phase != Phase::Stuck).then_some(effects)
    }

    /// Connected, and the thread (if one was asked for) is loaded. Messages
    /// typed meanwhile go out now, in order.
    pub fn connected(&mut self, connected: Connected, now: Duration) -> Vec<Effect> {
        self.phase = Phase::Ready;
        self.failing = false;
        self.origin = connected.origin;
        for warning in connected.warnings {
            self.add_note(warning);
        }
        self.catalog_connected(&connected.identity.id, &connected.backend_version);
        self.backend_version = connected.backend_version;
        self.identity = Some(connected.identity);
        self.latency_ms = Some(connected.latency_ms);
        let mut effects = self.fetch_catalog();
        match connected.opened {
            Some(opened) => effects.extend(self.opened_at_launch(opened, now)),
            None => effects.extend(self.release(now)),
        }
        effects.extend(self.next_command());
        effects
    }

    /// The thread the launch asked for is the session's: its history is
    /// drawn as the watcher says, and what was typed while it loaded goes
    /// there (into the turn running on it, if one is drawn).
    fn opened_at_launch(&mut self, opened: Opened, now: Duration) -> Vec<Effect> {
        let thread_id = opened.thread.id.clone();
        self.thread = Some(opened.thread);
        self.overview = Some(opened.overview);
        self.session = Session::new(Some(thread_id.clone()));
        let mut effects = self.open_thread(
            &thread_id,
            opened.history,
            opened.status,
            Arrival::Launch,
            now,
        );
        effects.extend(self.release(now));
        effects
    }

    /// An update of the stream of the message `id`: the turn on screen's,
    /// one a switch left, or one sent into the running turn. A stream let
    /// go says nothing more.
    pub fn stream(&mut self, id: MessageId, update: TurnUpdate, now: Duration) -> Vec<Effect> {
        let ours = |busy: &Option<Busy>| busy.as_ref().is_some_and(|busy| busy.id == id);
        if ours(&self.leaving) || ours(&self.busy) {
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

    fn turn_update(&mut self, update: TurnUpdate, now: Duration) -> Vec<Effect> {
        if let Some(left) = self.leaving.take() {
            return self.turn_left(left, update, now);
        }
        // The message's own turn took the thread: the server holds it
        // (`/undo`, `/retry`), and the watcher knows the turn as this
        // client's. A rejoin replays the start as an event.
        if let TurnUpdate::Started(parsed) | TurnUpdate::Event(parsed) = &update
            && let Event::TurnStarted { turn_id, .. } = &parsed.event
        {
            self.session.sent(nym_core::state::OnServer::Yes);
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
                if let Some(busy) = &mut self.busy {
                    busy.rejoining = true;
                }
                self.say_rejoining();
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

    /// The state takes an event of the turn on screen. An error it records
    /// is also said in the status bar, for as long as a notice shows; the
    /// transcript keeps it.
    fn reduce(&mut self, parsed: &Parsed, now: Duration) {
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
    fn title_from(&mut self, parsed: &Parsed) {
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
    fn say_rejoining(&mut self) {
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
            nym_core::state::OnServer::No
        } else {
            nym_core::state::OnServer::Unsure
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
                self.leaving = Some(left);
                return effects;
            }
        };
        self.note_where_shown(note);
        effects.extend(self.release(now));
        effects
    }

    /// The thread messages go to now: the one open, else the id a new one
    /// will be made under by the first message.
    pub fn thread_or_new(&self) -> Option<&str> {
        match &self.thread {
            Some(thread) => Some(&thread.id),
            None => self.new_thread.as_deref(),
        }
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
    pub fn feed(&mut self, item: FeedItem, now: Duration) -> Option<Vec<Effect>> {
        let effects = match item {
            FeedItem::Up | FeedItem::Down(_) => {
                let down = item != FeedItem::Up;
                let failing = match item {
                    // Only lost: what was last known of the backend stays.
                    FeedItem::Down(None) => self.failing,
                    FeedItem::Down(Some(backend)) => backend == Backend::Failing,
                    _ => false,
                };
                let changed = self.feed_down != down || self.failing != failing;
                self.feed_down = down;
                self.failing = failing;
                let effects = if down {
                    let lost = self.watch.feed_down();
                    self.carry_watch(lost, now)
                } else {
                    // Back (also a new connection's feed): what the loss
                    // hid is looked for, and so are prompts.
                    let back = self.watch.feed_up();
                    let mut effects = self.carry_watch(back, now);
                    if changed || !effects.is_empty() {
                        effects.push(Effect::Watch(WatchEffect::FetchPrompts));
                    }
                    effects
                };
                (changed || !effects.is_empty()).then_some(effects)
            }
            // A copy of another turn's event: the turn itself is the news.
            FeedItem::Event(FeedEvent { fanout: true, .. }) => None,
            FeedItem::Event(item) => self.feed_event(&item, now),
        };
        self.open_waiting_prompt(now);
        effects
    }

    fn feed_event(&mut self, item: &FeedEvent, now: Duration) -> Option<Vec<Effect>> {
        let parsed = &item.parsed;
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
            self.note_where_shown(format!("Live updates: {line}"));
            return Some(Vec::new());
        }
        // A prompt, for any thread: a form here, a notice for another.
        if parsed.thread_id.is_some() && self.prompt_event(parsed, now) {
            return Some(Vec::new());
        }
        let here = self.thread.as_ref().map(|thread| thread.id.as_str());
        if here.is_none() || parsed.thread_id.as_deref() != here {
            return None;
        }
        let changed = match &parsed.event {
            Event::Diagnostic {
                source_type,
                payload,
                ..
            } if source_type == "thread_updated" => {
                let title = text_of(payload, "title");
                let renamed = title.is_some() && self.title != title;
                if renamed {
                    self.title = title;
                }
                renamed
            }
            Event::Notice { .. } => self.feed_notice(item, now),
            Event::Diagnostic { source_type, .. }
                if !FEED_SYNC_TYPES.contains(&source_type.as_str()) =>
            {
                self.feed_unknown(item, now)
            }
            _ => false,
        };
        let (effects, watched) = self.feed_watch(item, now);
        (changed || watched).then_some(effects)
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
        self.push_note(Note::Said(text))
    }

    /// Whether the note was new: the same thing twice in a row is said once.
    fn push_note(&mut self, note: Note) -> bool {
        let new = self.notes.last() != Some(&note);
        if new {
            self.notes.push(note);
        }
        new
    }

    /// Forgets the notes printed so far (`clear`).
    pub fn forget_notes(&mut self) {
        self.awaited = None;
        self.notes.clear();
        self.notes_taken = 0;
    }

    /// A line about the turn on screen, where it came: the turn's later
    /// output goes below it (D66). Anything else the client has to say goes
    /// through [`Self::note_where_shown`].
    fn note_in_transcript(&mut self, text: &str) {
        self.session.note(text);
    }

    fn say(&mut self, text: &str, now: Duration) {
        self.set_notice(text, NoticeLevel::Info, now);
    }

    fn warn(&mut self, text: &str, now: Duration) {
        self.set_notice(text, NoticeLevel::Warning, now);
    }

    /// Says it in the bar; one the bar cuts is also written to the
    /// transcript.
    fn set_notice(&mut self, text: &str, level: NoticeLevel, now: Duration) {
        let notice = StatusNotice {
            text: text.to_owned(),
            level,
        };
        self.keep_long(&notice);
        self.show_notice(notice, now);
    }

    /// A notice the bar has no room for is written to the transcript, where
    /// all of it can be read: what to do about it is at its end. It comes at
    /// any moment, so it stands under a reply still being written, never in
    /// it. Said again while it still shows, or right after, it is not
    /// written twice.
    fn keep_long(&mut self, notice: &StatusNotice) {
        let showing = self
            .notice
            .as_ref()
            .is_some_and(|timed| timed.notice == *notice);
        // As the transcript holds it.
        let note = Entry::Command(CommandExchange::note(sanitize(&notice.text)));
        if !showing && notice_is_cut(notice) && self.session.transcript.last() != Some(&note) {
            self.note_where_shown(notice.text.clone());
        }
    }

    /// Shows it in the bar alone, for as long as a notice shows.
    fn show_notice(&mut self, notice: StatusNotice, now: Duration) {
        if let Some(away) = &mut self.away {
            away.say(notice.clone());
        }
        self.notice = Some(TimedNotice {
            notice,
            until: Some(now + NOTICE_TTL),
        });
    }
}

/// The error code of a message with images refused by a busy thread
/// (`core/agent.py`): it never ran, so it comes back.
const IMAGES_NOT_QUEUED: &str = "queue_image_attachments_unsupported";

/// The line for a turn this session stopped following on a thread switch.
fn keeps_running(thread_id: &str) -> String {
    format!(
        "The turn on thread {} keeps running on the backend; its reply will be in that thread.",
        sanitize(thread_id)
    )
}

fn info(text: &str) -> StatusNotice {
    StatusNotice {
        text: text.to_owned(),
        level: NoticeLevel::Info,
    }
}

/// A backend's address as the session shows it ([`shown_address`]), on one
/// line.
fn shown(api_url: &str) -> String {
    one_line(&shown_address(api_url))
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

/// Feed events that keep clients in step (threads, messages, queues,
/// notifications, the browser): known, and not this session's to show, so
/// never counted as unknown (`/details diagnostics`).
const FEED_SYNC_TYPES: [&str; 18] = [
    "message_added",
    "thread_updated",
    "thread_created",
    "thread_deleted",
    "thread_rewound",
    "thread_cleared",
    "thread_teams_changed",
    "queue_restored",
    "queue_withdrawn",
    "dream_completed",
    "notification",
    "reaction_request",
    "browser_login_started",
    "browser_login_ended",
    "browser_login_input",
    "browser_command",
    "browser_command_result",
    "browser_session_release",
];

/// The bare word `help`: the keys. `/help` lists the commands.
const KEY_HELP: &str = "\
| Key | What it does |
| --- | --- |
| Enter | Sends the message |
| Ctrl+J, Alt+Enter | Starts a new line |
| / | Lists the commands; its last row says what Enter does |
| @path | Attaches a file, after your text; Tab completes the path |
| Esc, Ctrl+C | Stops the running turn; with none, Ctrl+C clears the draft |
| Up, Ctrl+R | Finds an earlier message; Ctrl+R searches |
| Down | At the end of the draft, takes queued messages back |
| Ctrl+X Ctrl+E | Opens the draft in your editor |
| Ctrl+L | Prints the transcript again |
| Ctrl+D | Leaves, on an empty draft |

`/help` lists the commands. `exit`, `quit`, `q` and `clear` work without the slash too.";

#[cfg(test)]
mod tests;
