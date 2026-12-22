//! The transcript: an ordered list of typed entries, each holding what is
//! needed to render it again (replay after a resize, a resumed history).
//!
//! For a renderer:
//! - Text here is display-safe: every string copied from the server passes
//!   through [`clean`] (or [`clean_json`]) on its way in, the one place
//!   server text is sanitized (deviation D54). No control character but
//!   line feed and tab survives.
//! - Any display string can hold line feeds and tabs, including the ones
//!   meant for one line: tool and artifact names, the model, a dispatch
//!   title, the queue holder, notice text, a summary's figures. A renderer
//!   that shows one on a single line flattens it.
//! - Identifiers stay exact, uncleaned, because the client compares them
//!   or sends them back: [`ToolStep::id`], [`Notice::dedupe_key`], the
//!   session's thread id and queued request ids. Never show them raw.
//! - Entries below `Session::settled_len` are final whatever their status
//!   says (deviation D56): a reply cut off by an autonomous task can read
//!   streaming, and a tool call a finished turn left without a result reads
//!   running. Draw them without a spinner or a timer.

use std::time::Duration;

use serde_json::Value;

use crate::event::JsonMap;
use crate::text;

/// How a message is doing.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MessageStatus {
    Streaming,
    Complete,
    Error,
}

/// What the model is visibly doing in a streaming assistant message, as the
/// reducer stores it (the spinner derives its quiet-time phases from this
/// and [`AssistantMessage::phase_since`]).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    Processing,
    Thinking,
    Typing,
    Formulating,
    Waiting,
    ProcessingResults,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ToolStatus {
    Pending,
    Running,
    Success,
    Error,
    Cancelled,
}

impl ToolStatus {
    /// The wire status of a result: the five known values are kept,
    /// `failed` and `failure` are errors, anything else is a success.
    #[must_use]
    pub fn from_wire(status: &str) -> Self {
        match status {
            "pending" => Self::Pending,
            "running" => Self::Running,
            "error" | "failed" | "failure" => Self::Error,
            "cancelled" => Self::Cancelled,
            _ => Self::Success,
        }
    }
}

/// How a turn ended.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Outcome {
    /// No turn has ended yet.
    #[default]
    None,
    Complete,
    Cancelled,
    Error,
}

#[derive(Clone, Debug, PartialEq)]
pub enum Entry {
    User(UserMessage),
    Assistant(AssistantMessage),
    Notice(Notice),
    /// The end-of-turn summary line's data, recorded when a live turn ends.
    /// The Python client prints this line without modelling it; history
    /// never has one.
    TurnSummary(TurnSummary),
    /// A slash command this client ran and what it printed
    /// ([`super::Session::command`]). Only this session knows it: the
    /// server keeps no record, so a loaded history never has one, and the
    /// Python client prints command output without modelling it, so the
    /// corpus projection leaves it out.
    Command(CommandExchange),
}

/// One command exchange, final when it is added: the line echoed, then the
/// output, then the notes. Every part may be empty; an exchange with
/// nothing in it draws nothing.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct CommandExchange {
    /// The line echoed above the output. The session chooses it: the line
    /// as typed, or less of it (a line that may carry a secret must not
    /// reach scrollback whole). Empty: no echo.
    pub line: String,
    /// What the command printed: the server's markdown, or a client-owned
    /// command's text.
    pub output: String,
    pub level: CommandLevel,
    /// The client's own lines about a form, drawn dim under the output
    /// (`Closed. Nothing was sent.`, a form error), or a line about no
    /// command at all ([`CommandExchange::note`]). A form step's `notes`
    /// from the server are output, not notes: they replace the markdown, as
    /// in the Python client.
    pub notes: Vec<String>,
}

impl CommandExchange {
    /// A line the client itself has to say, under no command: a note alone.
    /// Written while a reply is open it stands under that reply, whole, and
    /// never in it ([`super::Session::command`]), unlike a [`Notice`] (D66).
    #[must_use]
    pub fn note(text: impl Into<String>) -> Self {
        Self {
            notes: vec![text.into()],
            ..Self::default()
        }
    }
}

/// How a command result reads, from the result's `level`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum CommandLevel {
    #[default]
    Info,
    Success,
    Warning,
    Error,
}

impl CommandLevel {
    /// The wire `level`, case folded; anything unknown is `Info` (the Python
    /// client's `_message_level`).
    #[must_use]
    pub fn from_wire(level: &str) -> Self {
        match level.to_lowercase().as_str() {
            "success" => Self::Success,
            "warning" => Self::Warning,
            "error" => Self::Error,
            _ => Self::Info,
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct UserMessage {
    pub text: String,
    pub attachments: Vec<Attachment>,
    /// The `context_attached` summary when one annotated this message.
    pub context_summary: String,
    /// Whether the thread on the server holds it, as far as this client
    /// knows: only a message it holds can be taken back (`/undo`, `/retry`).
    pub on_server: OnServer,
    /// The line typed for it here when it was sent with files: its `@path`
    /// tokens are not in `text`. Empty for any other message.
    pub typed: String,
    /// The id it was queued under before a running turn took it in, exact:
    /// it tells which client sent it. Empty for any other message.
    pub prompt_id: String,
}

impl UserMessage {
    /// What goes into the composer when the message comes back to be
    /// edited: the line as typed here, else the text without the notes the
    /// server puts above it for its files.
    #[must_use]
    pub fn to_edit(&self) -> &str {
        if self.typed.is_empty() {
            without_notes(&self.text)
        } else {
            &self.typed
        }
    }
}

/// A stored message's text without the server's notes on the files sent
/// with it (`attachment_sandbox.py`: where it saved the images, then the
/// documents), which stand above it, each ending in a blank line.
fn without_notes(mut text: &str) -> &str {
    let note = |text: &str| {
        text.starts_with("[Attached image")
            || text.starts_with("The user attached ")
                && text
                    .lines()
                    .next()
                    .is_some_and(|line| line.contains(" in your sandbox under "))
    };
    while note(text) {
        text = text.split_once("\n\n").map_or("", |(_, rest)| rest);
    }
    text
}

/// Whether the server holds a user message in its thread, as far as this
/// client knows.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum OnServer {
    /// Read from the thread's history, picked up by a turn, or sent from
    /// here and its turn ran on the thread.
    #[default]
    Yes,
    /// Sent from here; its turn has not ended.
    Sending,
    /// It never reached the server, and went back to the composer.
    No,
    /// It reached the server, but no turn of its own ran it here: no answer
    /// came, it waited behind another turn and was taken back, or it was
    /// refused before it ran. It may not be in the thread.
    Unsure,
}

/// What an attachment pill shows. The bytes never enter the transcript.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Attachment {
    pub name: String,
    pub mime_type: String,
    /// The file it was read from, when this client sent it: `/retry` reads
    /// it again from there. `None` for a message from the thread's history.
    pub path: Option<std::path::PathBuf>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct AssistantMessage {
    pub status: MessageStatus,
    pub phase: Phase,
    /// When `phase` last changed (the client clock).
    pub phase_since: Duration,
    /// Whether the model call in flight reasons (`llm_call_started`).
    pub reasoning_call: bool,
    pub steps: Vec<Step>,
    pub dispatch: Option<Dispatch>,
    pub tool_reload: Option<ToolReload>,
    /// Indices of reply or error steps that the Python client holds as a
    /// block of their own although they now follow reply or error text: a
    /// repeated tool call id removed the step that stood between them when
    /// they arrived. Only the projection reads it.
    pub(crate) separate_blocks: Vec<usize>,
    /// The rest of the reply above it, after a notice that came in its
    /// middle (D66): one reply, held in two parts so the notice stays where
    /// it came. The Python client keeps one message.
    pub continues: bool,
}

/// Whether the reply at `index` has a later part that continues it (D66):
/// output goes on there, so this part never changes again, settled or not.
#[must_use]
pub fn continued(entries: &[Entry], index: usize) -> bool {
    entries
        .get(index + 1..)
        .into_iter()
        .flatten()
        .find_map(|entry| match entry {
            Entry::Assistant(next) => Some(next.continues),
            Entry::Notice(_) | Entry::Command(_) => None,
            Entry::User(_) | Entry::TurnSummary(_) => Some(false),
        })
        .unwrap_or(false)
}

/// One block of an assistant message, in display order.
#[derive(Clone, Debug, PartialEq)]
pub enum Step {
    Thinking(String),
    /// Reply text (markdown).
    Text(String),
    /// A progress update: a note the model wrote for the user between tool
    /// calls. Stored without its label; never merged into reply text.
    Update(String),
    Tool(Box<ToolStep>),
    /// A stream error that ended the reply. The Python client appends it to
    /// the reply text as `\n\n---\nError: <text>`; here it stays typed so
    /// it is never read as markdown.
    Error(String),
}

#[derive(Clone, Debug, PartialEq)]
pub struct ToolStep {
    /// The wire call id, or a local one when the wire had none.
    pub id: String,
    pub name: String,
    pub args: JsonMap,
    pub result: Value,
    pub status: ToolStatus,
    pub artifacts: Vec<Artifact>,
    /// Server-measured execution time.
    pub duration_ms: Option<i64>,
    /// Client clock at the call and at its end (live only), for a running
    /// timer and for a duration when the server sent none.
    pub started: Option<Duration>,
    pub ended: Option<Duration>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Artifact {
    pub path: String,
    pub name: String,
    pub mime_type: String,
    pub size_bytes: Option<i64>,
}

/// Where a dispatched turn ran.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Dispatch {
    pub thread_id: String,
    pub title: String,
    pub original_thread_id: String,
    pub matched_ref: String,
}

impl Dispatch {
    /// The reference line: `Response from <title> (<first 8 of the id>)`.
    #[must_use]
    pub fn label(&self) -> String {
        let title = [self.title.as_str(), self.thread_id.as_str()]
            .into_iter()
            .find(|text| !text.is_empty())
            .unwrap_or("thread");
        let short: String = self.thread_id.chars().take(8).collect();
        if short.is_empty() || short == title {
            format!("Response from {title}")
        } else {
            format!("Response from {title} ({short})")
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ToolReload {
    pub tools: Vec<String>,
    pub ttl: String,
    pub ttl_seconds: Option<i64>,
    pub source: String,
    pub skill_name: Option<String>,
    pub reason: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Notice {
    pub kind: NoticeKind,
    pub text: String,
    /// Set on an announcement that can arrive twice; it is shown once.
    pub dedupe_key: Option<String>,
    /// The notice's facts as the wire gave them (empty for most kinds).
    pub details: JsonMap,
}

#[derive(Clone, Debug, PartialEq)]
pub enum NoticeKind {
    Compaction(Compaction),
    IterationLimit,
    TurnRewound,
    TurnStopped,
    ToolReload,
    Autonomous,
    ProviderStatus,
    QueuedInput,
    /// A system message from a thread's history with no live counterpart.
    System,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Compaction {
    pub summary: String,
    pub messages_removed: i64,
    pub auto_resumed: bool,
}

#[derive(Clone, Debug, PartialEq)]
pub struct TurnSummary {
    /// Submit to end on the client clock; `None` when this session did not
    /// see the turn start.
    pub duration: Option<Duration>,
    pub outcome: Outcome,
    pub model: String,
    /// The context statistics as they stood when the turn ended.
    pub context_stats: JsonMap,
    /// What the status bar's `script:` commands showed then: `(command,
    /// line)`.
    pub scripts: Vec<(String, String)>,
}

impl AssistantMessage {
    #[must_use]
    pub fn new(phase: Phase, now: Duration) -> Self {
        Self {
            status: MessageStatus::Streaming,
            phase,
            phase_since: now,
            reasoning_call: false,
            steps: Vec::new(),
            dispatch: None,
            tool_reload: None,
            separate_blocks: Vec::new(),
            continues: false,
        }
    }

    /// Joins `part`, the rest of this reply after a notice (`continues`),
    /// on, as the Python client holds the reply: one message, the first
    /// step of the part going on into a trailing step of its kind, the
    /// state the latest event left.
    pub(crate) fn join(&mut self, part: &AssistantMessage) {
        let offset = self.steps.len();
        let mut steps = part.steps.iter();
        let merged = match (self.steps.last_mut(), part.steps.first()) {
            (Some(Step::Text(text)), Some(Step::Text(more)))
            | (Some(Step::Thinking(text)), Some(Step::Thinking(more)))
            | (Some(Step::Update(text)), Some(Step::Update(more))) => {
                text.push_str(more);
                steps.next();
                1
            }
            _ => 0,
        };
        self.steps.extend(steps.cloned());
        self.separate_blocks.extend(
            part.separate_blocks
                .iter()
                .filter(|block| **block >= merged)
                .map(|block| block + offset - merged),
        );
        self.status = part.status;
        self.phase = part.phase;
        self.phase_since = part.phase_since;
        self.reasoning_call = part.reasoning_call;
        if part.dispatch.is_some() {
            self.dispatch.clone_from(&part.dispatch);
        }
        if part.tool_reload.is_some() {
            self.tool_reload.clone_from(&part.tool_reload);
        }
    }

    /// Appends reasoning to the trailing thinking step, or starts one.
    pub fn push_thinking(&mut self, delta: &str) {
        if let Some(Step::Thinking(text)) = self.steps.last_mut() {
            text.push_str(delta);
        } else {
            self.steps.push(Step::Thinking(delta.to_owned()));
        }
    }

    /// Appends reply text to the trailing reply step, or starts one. Never
    /// into a progress update or an error.
    pub fn push_text(&mut self, delta: &str) {
        if let Some(Step::Text(text)) = self.steps.last_mut() {
            text.push_str(delta);
        } else {
            self.steps.push(Step::Text(delta.to_owned()));
        }
    }

    /// Appends to the trailing progress update, or starts one.
    pub fn push_update(&mut self, delta: &str) {
        if let Some(Step::Update(text)) = self.steps.last_mut() {
            text.push_str(delta);
        } else {
            self.steps.push(Step::Update(delta.to_owned()));
        }
    }

    /// Appends the error that ended the reply.
    pub fn push_error(&mut self, text: String) {
        self.steps.push(Step::Error(text));
    }

    /// Removes the tool steps with this call id (a repeated `tool_call`,
    /// which the caller then appends anew). Text steps a removal brings
    /// together keep the blocks they arrived as.
    pub fn remove_tool_steps(&mut self, id: &str) {
        while let Some(index) = self
            .steps
            .iter()
            .position(|step| matches!(step, Step::Tool(tool) if tool.id == id))
        {
            self.steps.remove(index);
            for block in &mut self.separate_blocks {
                if *block > index {
                    *block -= 1;
                }
            }
            if index > 0
                && index < self.steps.len()
                && joins(&self.steps[index - 1], &self.steps[index])
                && !self.separate_blocks.contains(&index)
            {
                self.separate_blocks.push(index);
            }
        }
    }

    /// The reply as the Python client's `select_response_content` reads it:
    /// reply text and error text in order, progress updates left out.
    #[must_use]
    pub fn response_text(&self) -> String {
        let mut out = String::new();
        for step in &self.steps {
            match step {
                Step::Text(text) => out.push_str(text),
                Step::Error(text) => {
                    out.push_str(ERROR_SEPARATOR);
                    out.push_str(text);
                }
                _ => {}
            }
        }
        out
    }

    /// Whether the message shows anything: a tool, an update or an error
    /// (each shows a label), non-empty reasoning, or reply text that is not
    /// blank.
    #[must_use]
    pub fn has_body(&self) -> bool {
        self.steps.iter().any(|step| match step {
            Step::Tool(_) | Step::Update(_) | Step::Error(_) => true,
            Step::Thinking(text) => !text.is_empty(),
            Step::Text(text) => !text.trim().is_empty(),
        })
    }

    pub(crate) fn tool_steps_mut(&mut self) -> impl Iterator<Item = &mut ToolStep> {
        self.steps.iter_mut().filter_map(|step| match step {
            Step::Tool(tool) => Some(tool.as_mut()),
            _ => None,
        })
    }
}

/// Whether the Python client would hold `step` in the same block as the
/// reply or error text before it: an error is appended to the reply text it
/// follows, and reply text to the error it follows.
pub(crate) fn joins(previous: &Step, step: &Step) -> bool {
    matches!(
        (previous, step),
        (Step::Text(_) | Step::Error(_), Step::Error(_)) | (Step::Error(_), Step::Text(_))
    )
}

/// What the Python client puts between a reply and an error appended to it.
pub const ERROR_SEPARATOR: &str = "\n\n---\nError: ";

/// The label the Python client opens a progress update with.
pub const UPDATE_LABEL: &str = "_Update (summary):_ ";

/// Server text made safe to show ([`text::sanitize`]): control sequences
/// removed whole, every line break a line feed, other control characters,
/// bidirectional overrides and invisible format characters removed. For
/// text that arrives in pieces, [`text::Sanitizer`] gives the same result
/// as cleaning the whole.
#[must_use]
pub fn clean(raw: &str) -> String {
    text::sanitize(raw).into_owned()
}

/// [`clean`] applied to every string in a JSON value, keys included.
#[must_use]
pub fn clean_json(value: &Value) -> Value {
    match value {
        Value::String(raw) => Value::String(clean(raw)),
        Value::Array(items) => Value::Array(items.iter().map(clean_json).collect()),
        Value::Object(map) => Value::Object(clean_map(map)),
        other => other.clone(),
    }
}

#[must_use]
pub fn clean_map(map: &JsonMap) -> JsonMap {
    map.iter()
        .map(|(key, value)| (clean(key), clean_json(value)))
        .collect()
}

/// The last path component the way Python's `PurePosixPath(path).name`
/// reads it (`a/b/` gives `b`, `.` components are skipped).
#[must_use]
pub fn path_name(path: &str) -> &str {
    path.split('/')
        .rfind(|part| !part.is_empty() && *part != ".")
        .unwrap_or("")
}

/// Adds an artifact to a list: one with the same non-empty path is
/// replaced in place, anything else appended.
pub fn merge_artifact(list: &mut Vec<Artifact>, incoming: Artifact) {
    match list
        .iter_mut()
        .find(|existing| !incoming.path.is_empty() && existing.path == incoming.path)
    {
        Some(existing) => *existing = incoming,
        None => list.push(incoming),
    }
}
