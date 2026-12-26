//! Session state and its reducer: the port of the Python client's
//! `triggers/cli/state/reducer.py`, with deliberate differences.
//!
//! Compaction (deviation D14): `compacted` appends a compaction notice and
//! keeps the transcript, where the Python client discards everything before
//! the notice. What scrollback shows must stay reproducible. Every lookup
//! the reducer makes ("the last assistant message", "the last user
//! message", the rewind walk, notice de-duplication) is bounded to the
//! current segment, the entries from the last compaction notice on, so the
//! reducer behaves as the Python one does on its reset list. What the
//! compaction interrupted is closed at the notice: a streaming reply becomes
//! complete, and its running or pending tool calls are cancelled.
//!
//! Settled entries (deviation D56): the transcript is printed once, into
//! scrollback, so the reducer never changes an entry below
//! [`Session::settled_len`]. Where the Python client would reach back into
//! a finished reply (output after its turn's end, a late tool reload or
//! status), this one opens a new reply below it or leaves it as it is.
//!
//! Server text is cleaned on its way in (deviation D54, [`clean`]).
//!
//! State is mutated in place; time comes in as `now`, the client's clock as
//! a duration from any fixed origin.

pub mod copy;
pub mod transcript;

use std::ops::Range;
use std::time::Duration;

use serde_json::Value;

use crate::event::{
    CONTEXT_USAGE_KEYS, Event, JsonMap, Parsed, QueueKind, SLIDING_WINDOW_KEYS, code as error_code,
};
use crate::pytext::{self, or, truthy_text};
use crate::text::Sanitizer;
pub use transcript::*;

/// The turn lifecycle.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum TurnStatus {
    #[default]
    Idle,
    Submitting,
    Queued,
    Streaming,
    Cancelling,
    Complete,
    Error,
}

/// This client's message waiting behind another turn.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct QueueInfo {
    pub message: String,
    pub holder: String,
    pub held_seconds: Option<f64>,
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Turn {
    pub status: TurnStatus,
    /// How the last turn ended.
    pub outcome: Outcome,
    /// The `done` payload's tool-call count.
    pub tool_call_count: Option<i64>,
    /// Set while this client's message waits behind another turn.
    pub queue: Option<QueueInfo>,
    /// Ids of this client's prompts the server queued since the last
    /// [`Session::start_turn`].
    pub queued_request_ids: Vec<String>,
    /// The compaction progress message while a compaction runs.
    pub compacting: Option<String>,
    /// When this session saw the running turn start.
    pub started_at: Option<Duration>,
    /// The last turn's length, when this session saw it start.
    pub last_duration: Option<Duration>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ErrorNotice {
    /// The wire code, "" when the wire had none.
    pub code: String,
    pub text: String,
    pub details: JsonMap,
}

/// An unknown or malformed event, kept for `/details`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Diagnostic {
    pub source_type: String,
    pub message: String,
    pub payload: JsonMap,
}

/// Token totals accumulated from recorded turns. Sums saturate at the
/// bounds of `i64` (deviation D55).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Usage {
    pub input: i64,
    pub output: i64,
    pub turns: u64,
    /// `(model, input, output)` in first-seen order.
    pub per_model: Vec<(String, i64, i64)>,
}

/// What one [`Session::apply`] (or [`Session::start_turn`]) did to the
/// transcript. The renderer does not read it ([`Session::settled_len`] is
/// all it needs); the tests hold the reducer to it (D56).
///
/// Read it as: the first `len_before - removed` entries were kept, those
/// from `first` on may differ from before, and `appended` new entries
/// follow them. No entry below `first` changed. Only a rewind removes
/// entries (`turn_rewound`, which cuts the refused exchange).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct TranscriptChange {
    /// The lowest entry index that changed, was added or was removed;
    /// `None` when the transcript is as it was.
    pub first: Option<usize>,
    /// Entries removed from the end.
    pub removed: usize,
    /// Entries added at the end, after any removal.
    pub appended: usize,
}

/// Everything the client knows about the thread it shows.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Session {
    pub thread_id: Option<String>,
    pub transcript: Vec<Entry>,
    /// Index of the last compaction notice (0 before any): the reducer's
    /// working set starts here (D14).
    pub segment_start: usize,
    pub turn: Turn,
    pub errors: Vec<ErrorNotice>,
    pub diagnostics: Vec<Diagnostic>,
    /// As received: a `context_usage` merges in, a `done` replaces.
    pub context_stats: JsonMap,
    pub model: String,
    pub usage: Usage,
    pub last_compaction: Option<Compaction>,
    pub context_attached: Option<String>,
    /// Workspace artifacts announced in the session.
    pub artifacts: Vec<Artifact>,
    /// [`Self::set_scripts`].
    scripts: Vec<(String, String)>,
    /// Tool calls of the running turn, by id in arrival order.
    active_tools: Vec<ToolStep>,
    next_local_id: u64,
    /// [`Session::settled_len`].
    settled: usize,
    /// The turn summary recorded at an ending that a `done` still follows
    /// (an error, a task completion): that `done` brings the turn's figures.
    open_summary: Option<usize>,
    /// The text step streamed deltas go into, and the cleaning state a
    /// control sequence cut between two deltas left. A delta carries it on
    /// only while that step is still the reply's last and of its kind; only
    /// a rewind can put another step at the same place.
    stream: Option<TextStream>,
    /// [`Session::take_refused`].
    refused: Vec<UserMessage>,
    /// What the event being reduced has changed so far.
    change: TranscriptChange,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum StreamKind {
    Text,
    Thinking,
    Update,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct TextStream {
    entry: usize,
    step: usize,
    sanitizer: Sanitizer,
}

/// The segment's last reply, as the reducer may address it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Reply {
    /// At or above the settled prefix: it may still change.
    Open(usize),
    /// Below it: final.
    Settled,
    /// The segment has none.
    Absent,
}

/// Events after which no compaction can still be running: the backend
/// sends `compacted` only on success, so a failed compaction ends on
/// whatever the turn does next.
fn ends_compaction(event: &Event) -> bool {
    matches!(
        event,
        Event::TaskCompleted { .. }
            | Event::TaskStarted { .. }
            | Event::Error { .. }
            | Event::LlmCallStarted { .. }
            | Event::Thinking { .. }
            | Event::Response { .. }
            | Event::ToolCallDelta { .. }
            | Event::ToolCall { .. }
            | Event::ToolResult { .. }
    )
}

impl Session {
    #[must_use]
    pub fn new(thread_id: Option<String>) -> Self {
        Self {
            thread_id,
            ..Self::default()
        }
    }

    /// What the status bar's `script:` commands show now, `(command,
    /// line)`. A turn keeps what they show when it ends, for its summary
    /// line, which is printed again on a replay.
    pub fn set_scripts(&mut self, lines: &[(String, String)]) {
        self.scripts = lines
            .iter()
            .map(|(command, line)| (command.clone(), clean(line)))
            .collect();
    }

    /// The working set of the reducer: entries from the last compaction
    /// notice on.
    #[must_use]
    pub fn segment(&self) -> &[Entry] {
        &self.transcript[self.segment_start..]
    }

    /// How many leading transcript entries are final: no later event
    /// changes them, so a renderer can commit them to scrollback and keep
    /// only the rest live. Entries below it are final whatever their status
    /// says (a reply cut off by an autonomous task, a tool call a finished
    /// turn left running): draw them without a spinner or a timer.
    ///
    /// It never decreases, except when entries are removed, by a rewind
    /// ([`TranscriptChange::removed`]) or by
    /// [`Session::remove_last_exchange`]; it can then fall to the cut, never
    /// below it. Entries are live while an event can still reach them: the
    /// reply output goes into and the last user message (attached context
    /// annotates it) until their turn's summary is final. A summary recorded
    /// at an error waits for the `done` that follows it (which brings the
    /// turn's figures), and keeps its turn live until then.
    #[must_use]
    pub fn settled_len(&self) -> usize {
        self.settled
    }

    /// The user pressed Enter: echo the message and open an empty streaming
    /// reply.
    pub fn start_turn(
        &mut self,
        message: &str,
        attachments: Vec<Attachment>,
        now: Duration,
    ) -> TranscriptChange {
        self.change = TranscriptChange::default();
        self.push_entry(Entry::User(UserMessage {
            text: clean(message),
            attachments,
            on_server: OnServer::Sending,
            ..UserMessage::default()
        }));
        self.push_entry(Entry::Assistant(AssistantMessage::new(
            Phase::Processing,
            now,
        )));
        self.turn.status = TurnStatus::Submitting;
        self.turn.started_at = Some(now);
        self.turn.queue = None;
        self.turn.queued_request_ids.clear();
        self.turn.compacting = None;
        self.active_tools.clear();
        self.settle();
        self.change
    }

    /// The thread's last exchange: the last reply with the user message
    /// before it (the Python client's `_undo_last_exchange_from_renderer`
    /// cut), and the turn's notices and summary line under the reply. A
    /// turn's summary goes under its notices, so what follows the summary
    /// came after the turn; with no summary, the session's own notes
    /// ([`NoticeKind::System`]: a background turn, a connection note) are
    /// not the turn's either. Command exchanges after it are not part of
    /// it. Only the current segment is searched. `None` when there is no
    /// exchange.
    #[must_use]
    pub fn last_exchange(&self) -> Option<Range<usize>> {
        let reply = self.segment_start
            + self
                .segment()
                .iter()
                .rposition(|entry| matches!(entry, Entry::Assistant(_)))?;
        let start = self.segment_start
            + self.transcript[self.segment_start..reply]
                .iter()
                .rposition(|entry| matches!(entry, Entry::User(_)))?;
        let under: Vec<&Entry> = self.transcript[reply + 1..]
            .iter()
            .take_while(|entry| matches!(entry, Entry::TurnSummary(_) | Entry::Notice(_)))
            .collect();
        let turns = match under
            .iter()
            .rposition(|entry| matches!(entry, Entry::TurnSummary(_)))
        {
            Some(summary) => summary + 1,
            None => under
                .iter()
                .take_while(|entry| {
                    !matches!(entry, Entry::Notice(notice) if notice.kind == NoticeKind::System)
                })
                .count(),
        };
        Some(start..reply + 1 + turns)
    }

    /// The message of the turn this client started last, its turn over:
    /// whether the server holds it ([`UserMessage::on_server`]).
    pub fn sent(&mut self, on_server: OnServer) {
        let sending = self
            .transcript
            .iter_mut()
            .rev()
            .find_map(|entry| match entry {
                Entry::User(user) if user.on_server == OnServer::Sending => Some(user),
                _ => None,
            });
        if let Some(user) = sending {
            user.on_server = on_server;
        }
    }

    /// The line typed for the turn just started ([`Session::start_turn`]),
    /// when it was sent with files: more than the text sent.
    pub fn typed(&mut self, line: &str) {
        if let Some(Entry::User(user)) = self
            .transcript
            .iter_mut()
            .rfind(|entry| matches!(entry, Entry::User(_)))
        {
            line.clone_into(&mut user.typed);
        }
    }

    /// The messages the last `turn_rewound` was about, oldest first, once:
    /// the provider refused them and the server took them out of the thread.
    /// None when that event repeats one already reduced.
    pub fn take_refused(&mut self) -> Vec<UserMessage> {
        std::mem::take(&mut self.refused)
    }

    /// The thread was rewound one exchange (`/undo`, `/retry`): the
    /// [`Session::last_exchange`] goes. Returns the indices its entries
    /// had, so a view that printed them can forget them.
    pub fn remove_last_exchange(&mut self) -> Option<Range<usize>> {
        let Range { start, end } = self.last_exchange()?;
        let removed = end - start;
        self.transcript.drain(start..end);
        let shift = |index: usize| match index {
            index if index <= start => index,
            index if index < end => start,
            index => index - removed,
        };
        self.open_summary = self
            .open_summary
            .filter(|index| !(start..end).contains(index))
            .map(shift);
        self.settled = shift(self.settled);
        self.stream = None;
        Some(start..end)
    }

    /// Reduces one event and says what it changed in the transcript.
    pub fn apply(&mut self, parsed: &Parsed, now: Duration) -> TranscriptChange {
        self.change = TranscriptChange::default();
        if let Some(thread) = parsed
            .thread_id
            .as_deref()
            .filter(|thread| !thread.is_empty())
            && self.thread_id.as_deref() != Some(thread)
        {
            self.thread_id = Some(thread.to_owned());
        }
        if ends_compaction(&parsed.event) {
            self.turn.compacting = None;
        }
        self.reduce(&parsed.event, now);
        self.record_turn_end(matches!(parsed.event, Event::Done { .. }));
        self.settle();
        self.change
    }

    /// The server's own reading of the context, taken at rest: where it
    /// stands replaces what the last turn ended with, whose other figures
    /// (its rate, its price) stay. Nothing to do before a turn has reported.
    /// True when it differs.
    pub fn context_read_again(&mut self, context: &JsonMap) -> bool {
        if self.context_stats.is_empty() || !context.contains_key("total_tokens") {
            return false;
        }
        let mut changed = false;
        for key in CONTEXT_USAGE_KEYS.into_iter().chain(SLIDING_WINDOW_KEYS) {
            let read = context.get(key).map(clean_json);
            if self.context_stats.get(key) != read.as_ref() {
                changed = true;
                match read {
                    Some(value) => self.context_stats.insert(key.to_owned(), value),
                    None => self.context_stats.remove(key),
                };
            }
        }
        changed
    }

    /// Something the client itself has to say in the transcript (an approval
    /// is waiting, a message stayed queued): a system notice at the end.
    /// Like any entry after an open reply, it is final once that reply is.
    pub fn note(&mut self, text: &str) -> TranscriptChange {
        self.change = TranscriptChange::default();
        self.push_notice(NoticeKind::System, text, JsonMap::new());
        self.settle();
        self.change
    }

    /// A slash command this client ran, with what it printed: appended at
    /// the end, its text cleaned (D54). Nothing changes it afterwards. With
    /// no reply open it is final at once. Run while a reply is still open, it
    /// lands after that reply and is final when the reply is: the reply's
    /// later output goes on into the reply above it, so the rows printed
    /// live and the rows a replay draws stay the same. (A notice after it
    /// splits the reply there, D66, and the command is final with the part
    /// above.) The turn's summary line is then put above it, under the
    /// reply.
    pub fn command(&mut self, exchange: CommandExchange) -> TranscriptChange {
        self.change = TranscriptChange::default();
        self.push_entry(Entry::Command(CommandExchange {
            line: clean(&exchange.line),
            output: clean(&exchange.output),
            level: exchange.level,
            notes: exchange.notes.iter().map(|note| clean(note)).collect(),
        }));
        self.settle();
        self.change
    }

    /// A loaded history is final as a whole: what arrives later belongs to
    /// a new reply. So is one drawn again with what the screen showed after
    /// it kept below.
    pub fn settle_all(&mut self) {
        self.settled = self.transcript.len();
    }

    fn reduce(&mut self, event: &Event, now: Duration) {
        match event {
            Event::Queued {
                message,
                holder,
                held_seconds,
            } => {
                self.turn.status = TurnStatus::Queued;
                self.turn.queue = Some(QueueInfo {
                    message: clean(message),
                    holder: clean(holder),
                    held_seconds: *held_seconds,
                });
            }
            Event::LlmCallStarted { reasoning, .. } => {
                if let Reply::Open(index) = self.reply()
                    && let Entry::Assistant(message) = &self.transcript[index]
                    && message.status == MessageStatus::Streaming
                {
                    let message = self.assistant_mut(index);
                    message.phase = Phase::Processing;
                    message.phase_since = now;
                    message.reasoning_call = *reasoning;
                }
            }
            Event::ContextUsage {
                usage,
                dispatched_to,
            } => {
                let used = usage.get("total_tokens").and_then(Value::as_f64);
                if dispatched_to.is_empty() && used.is_some_and(|used| used >= 0.0) {
                    for (key, value) in usage {
                        self.context_stats.insert(key.clone(), clean_json(value));
                    }
                }
            }
            Event::Thinking { content, update } => {
                if *update {
                    if content.is_empty() {
                        return;
                    }
                    self.push_delta(StreamKind::Update, content, Phase::Typing, now);
                } else if content.is_empty() {
                    // Thinking, with no text yet (Claude 5.6 sends a block's
                    // summary only as the block ends): the bar says so, and
                    // the reply gets a step only when there is text for one.
                    self.output_reply(Phase::Thinking, now);
                } else {
                    self.push_delta(StreamKind::Thinking, content, Phase::Thinking, now);
                }
                self.turn.status = TurnStatus::Streaming;
            }
            Event::ToolCallDelta { .. } => {
                self.output_reply(Phase::Formulating, now);
                self.turn.status = TurnStatus::Streaming;
                self.turn.queue = None;
            }
            Event::ToolCall { id, name, args } => self.reduce_tool_call(id, name, args, now),
            Event::ToolResult {
                id,
                name,
                result,
                status,
                duration_ms,
            } => self.reduce_tool_result(id, name, result, status, *duration_ms, now),
            Event::WorkspaceArtifact {
                tool_call_id,
                tool_name,
                path,
                artifact,
            } => self.reduce_workspace_artifact(tool_call_id, tool_name, path, artifact, now),
            Event::Response { content } => {
                self.push_delta(StreamKind::Text, content, Phase::Typing, now);
                self.turn.status = TurnStatus::Streaming;
            }
            Event::Compacting { message } => self.turn.compacting = Some(clean(message)),
            Event::Compacted {
                summary,
                messages_removed,
                auto_resumed,
            } => {
                let compaction = Compaction {
                    summary: clean(summary),
                    messages_removed: *messages_removed,
                    auto_resumed: *auto_resumed,
                };
                self.close_live_replies(now);
                self.segment_start = self.transcript.len();
                self.push_entry(Entry::Notice(Notice {
                    kind: NoticeKind::Compaction(compaction.clone()),
                    text: "Context compacted".to_owned(),
                    dedupe_key: None,
                    details: JsonMap::new(),
                }));
                self.turn.status = if *auto_resumed {
                    self.push_entry(Entry::Assistant(AssistantMessage::new(
                        Phase::Processing,
                        now,
                    )));
                    TurnStatus::Streaming
                } else {
                    TurnStatus::Complete
                };
                self.turn.queue = None;
                self.turn.compacting = None;
                self.last_compaction = Some(compaction);
                self.active_tools.clear();
                self.open_summary = None;
            }
            Event::ContextAttached { summary } => {
                let summary = clean(summary);
                let start = self.segment_start.max(self.settled);
                if let Some(offset) = self.transcript[start..]
                    .iter()
                    .rposition(|entry| matches!(entry, Entry::User(_)))
                    && let Entry::User(user) = self.entry_mut(start + offset)
                {
                    user.context_summary.clone_from(&summary);
                }
                self.context_attached = Some(summary);
            }
            Event::IterationLimit {
                content,
                scope,
                reason,
                max_iterations,
                tool_call_count,
                agent_name,
                repeated_tool_name,
                repeated_count,
            } => {
                let details = details([
                    ("scope", scope.as_str().into()),
                    ("reason", reason.as_str().into()),
                    ("max_iterations", (*max_iterations).into()),
                    ("tool_call_count", (*tool_call_count).into()),
                    ("agent_name", agent_name.as_str().into()),
                    ("repeated_tool_name", repeated_tool_name.as_str().into()),
                    ("repeated_count", (*repeated_count).into()),
                ]);
                let text = or(content, "Reached turn safety limit.");
                self.push_notice(NoticeKind::IterationLimit, text, details);
            }
            Event::TurnRewound {
                content,
                to_message_id,
                reason,
                removed,
                model,
                autonomous,
                ..
            } => {
                let details = details([
                    ("reason", reason.as_str().into()),
                    ("removed", (*removed).into()),
                    ("to_message_id", to_message_id.as_str().into()),
                    ("model", model.as_str().into()),
                    ("autonomous", (*autonomous).into()),
                ]);
                self.rewind_refused(!autonomous);
                let text = or(content, "The turn was rewound after a provider refusal.");
                self.push_notice(NoticeKind::TurnRewound, text, details);
            }
            Event::TaskStarted {
                task_id,
                prompt,
                todo_id,
                source,
            } => {
                let details = details([
                    ("task_id", task_id.as_str().into()),
                    ("todo_id", todo_id.as_str().into()),
                    ("source", source.as_str().into()),
                ]);
                self.push_notice(
                    NoticeKind::Autonomous,
                    &copy::autonomous_started(prompt, todo_id),
                    details,
                );
                self.push_entry(Entry::Assistant(AssistantMessage::new(
                    Phase::Processing,
                    now,
                )));
                self.turn.status = TurnStatus::Streaming;
                self.turn.started_at = Some(now);
                self.turn.queue = None;
                self.active_tools.clear();
            }
            Event::TaskCompleted {
                task_id,
                content,
                todo_id,
                error,
                error_message,
            } => self.reduce_task_completed(task_id, content, todo_id, *error, error_message, now),
            Event::ToolReload {
                tools,
                ttl,
                ttl_seconds,
                source,
                skill_name,
                reason,
            } => {
                let reload = ToolReload {
                    tools: tools.iter().map(|tool| clean(tool)).collect(),
                    ttl: clean(ttl),
                    ttl_seconds: *ttl_seconds,
                    source: clean(source),
                    skill_name: skill_name.as_deref().map(clean),
                    reason: clean(reason),
                };
                if let Reply::Open(index) = self.reply() {
                    self.assistant_mut(index).tool_reload = Some(reload);
                } else {
                    let details = details([
                        ("tools", reload.tools.clone().into()),
                        ("ttl", reload.ttl.as_str().into()),
                        ("ttl_seconds", reload.ttl_seconds.into()),
                        ("source", reload.source.as_str().into()),
                        ("skill_name", reload.skill_name.clone().into()),
                        ("reason", reload.reason.as_str().into()),
                    ]);
                    self.push_notice(NoticeKind::ToolReload, "Tools reloaded", details);
                }
            }
            Event::Dispatched {
                target_thread_id,
                title,
                original_thread_id,
                matched_ref,
                ..
            } => {
                let dispatch = Dispatch {
                    thread_id: clean(target_thread_id),
                    title: clean(title),
                    original_thread_id: clean(original_thread_id),
                    matched_ref: clean(matched_ref),
                };
                let index = match self.reply() {
                    Reply::Open(index) => index,
                    Reply::Absent => self.output_reply(Phase::Processing, now),
                    Reply::Settled => self.push_reply(Phase::Processing, now),
                };
                self.assistant_mut(index).dispatch = Some(dispatch);
            }
            Event::ProviderFallback {
                from_model,
                to_model,
                hold_seconds,
                permanent,
                reason,
                http_status,
                rewound,
            } => {
                let text = copy::provider_fallback(
                    from_model,
                    to_model,
                    *hold_seconds,
                    *permanent,
                    reason,
                    *http_status,
                    *rewound,
                );
                self.push_notice(NoticeKind::ProviderStatus, &text, JsonMap::new());
            }
            Event::FallbackHoldReclaimed {
                outcome,
                from_model,
                to_model,
                expires_at,
                permanent,
            } => {
                let text =
                    copy::hold_reclaimed(outcome, from_model, to_model, expires_at, *permanent);
                self.push_notice(NoticeKind::ProviderStatus, &text, JsonMap::new());
            }
            Event::ProviderRetry {
                model,
                attempt,
                max_retries,
                reason,
            } => {
                let text = copy::provider_retry(model, *attempt, *max_retries, reason);
                self.push_notice(NoticeKind::ProviderStatus, &text, JsonMap::new());
            }
            Event::Error {
                content,
                code,
                details,
            } => self.reduce_error(content, code, details, now),
            Event::Done {
                context_stats,
                model,
                status,
                tool_call_count,
                dispatched_to,
                ..
            } => self.reduce_done(
                context_stats,
                model,
                status,
                *tool_call_count,
                dispatched_to,
                now,
            ),
            Event::PromptQueue {
                kind,
                prompts,
                prompt_id,
                ..
            } => match kind {
                QueueKind::PromptQueued if !prompt_id.is_empty() => {
                    self.turn.queued_request_ids.push(prompt_id.clone());
                }
                QueueKind::PromptInjected => {
                    for prompt in prompts {
                        let entry = absorbed_entry(prompt, &self.turn.queued_request_ids);
                        if let Some(entry) = entry {
                            self.push_entry(entry);
                        }
                    }
                }
                _ => {}
            },
            Event::Notice {
                content,
                dedupe_key,
                ..
            } => {
                if content.is_empty() {
                    return;
                }
                let key = Some(dedupe_key.clone()).filter(|key| !key.is_empty());
                if key.is_some()
                    && self.segment().iter().any(
                        |entry| matches!(entry, Entry::Notice(notice) if notice.dedupe_key == key),
                    )
                {
                    return;
                }
                self.push_entry(Entry::Notice(Notice {
                    kind: NoticeKind::ProviderStatus,
                    text: clean(content),
                    dedupe_key: key,
                    details: JsonMap::new(),
                }));
            }
            Event::Diagnostic {
                source_type,
                message,
                payload,
            } => self.diagnostics.push(Diagnostic {
                source_type: clean(source_type),
                message: clean(message),
                payload: clean_map(payload),
            }),
            // A re-attach frame on a chat stream: the Python client knows
            // the type only in its re-attach loop, so here it is unknown.
            Event::TurnAttach { payload, .. } => self.diagnostics.push(Diagnostic {
                source_type: "turn_attach".to_owned(),
                message: "Unknown stream event type: turn_attach".to_owned(),
                payload: clean_map(payload),
            }),
            // Answered by a runtime, or consumed by the turn protocol.
            Event::Interactive { .. } | Event::TurnStarted { .. } | Event::TurnReplayGap { .. } => {
            }
        }
    }

    /// Appends one streamed delta to the trailing step of its kind, cleaned
    /// as part of everything streamed into that step so far: a control
    /// sequence cut between two deltas is removed whole.
    fn push_delta(&mut self, kind: StreamKind, content: &str, phase: Phase, now: Duration) {
        let index = self.output_reply(phase, now);
        let stream = self.stream.take();
        let message = self.assistant_mut(index);
        let continues = matches!(
            (kind, message.steps.last()),
            (StreamKind::Text, Some(Step::Text(_)))
                | (StreamKind::Thinking, Some(Step::Thinking(_)))
                | (StreamKind::Update, Some(Step::Update(_)))
        );
        let step = message.steps.len().saturating_sub(1);
        let mut sanitizer = match stream {
            Some(stream) if continues && stream.entry == index && stream.step == step => {
                stream.sanitizer
            }
            _ => Sanitizer::default(),
        };
        let delta = sanitizer.push(content);
        match kind {
            StreamKind::Text => message.push_text(&delta),
            StreamKind::Thinking => message.push_thinking(&delta),
            StreamKind::Update => message.push_update(&delta),
        }
        set_phase(message, phase, now);
        self.stream = Some(TextStream {
            entry: index,
            step: message.steps.len() - 1,
            sanitizer,
        });
    }

    fn reduce_tool_call(&mut self, id: &str, name: &str, args: &JsonMap, now: Duration) {
        let id = if id.is_empty() {
            self.local_id(name, "tool")
        } else {
            id.to_owned()
        };
        let step = ToolStep {
            id: id.clone(),
            name: clean(name),
            args: clean_map(args),
            result: Value::String(String::new()),
            status: ToolStatus::Running,
            artifacts: Vec::new(),
            duration_ms: None,
            started: Some(now),
            ended: None,
        };
        self.set_active(step.clone());
        // A repeated call leaves the reply part it was in, as it leaves the
        // reply in the Python client, wherever the new one lands.
        if let Some(open) = self.open_reply_with_tool(&id) {
            self.assistant_mut(open).remove_tool_steps(&id);
        }
        let index = self.output_reply(Phase::Waiting, now);
        let message = self.assistant_mut(index);
        message.remove_tool_steps(&id);
        message.steps.push(Step::Tool(Box::new(step)));
        set_phase(message, Phase::Waiting, now);
        self.turn.status = TurnStatus::Streaming;
    }

    fn reduce_tool_result(
        &mut self,
        id: &str,
        name: &str,
        result: &Value,
        status: &str,
        duration_ms: Option<i64>,
        now: Duration,
    ) {
        let id = if !id.is_empty() {
            id.to_owned()
        } else if let Some(running) = self.running_tool_named(name) {
            running
        } else {
            self.local_id(name, "tool-result")
        };
        // A result for a row of the open reply lands on that row: it adds no
        // output below a notice.
        let in_place = self.open_reply_with_tool(&id).is_some();
        let index = self.reply_for_output(Phase::ProcessingResults, now, !in_place);
        let existing = self.active_tools.iter().find(|tool| tool.id == id);
        let step = ToolStep {
            name: if name.is_empty() {
                existing.map(|tool| tool.name.clone()).unwrap_or_default()
            } else {
                clean(name)
            },
            args: existing.map(|tool| tool.args.clone()).unwrap_or_default(),
            result: clean_json(result),
            status: ToolStatus::from_wire(status),
            artifacts: existing
                .map(|tool| tool.artifacts.clone())
                .unwrap_or_default(),
            duration_ms,
            started: existing.map_or(Some(now), |tool| tool.started),
            ended: Some(now),
            id,
        };
        self.set_active(step.clone());
        let message = self.assistant_mut(index);
        let mut replaced = false;
        for existing in &mut message.steps {
            if let Step::Tool(tool) = existing
                && tool.id == step.id
            {
                **tool = step.clone();
                replaced = true;
            }
        }
        if !replaced {
            message.steps.push(Step::Tool(Box::new(step)));
        }
        let running = message
            .steps
            .iter()
            .any(|step| matches!(step, Step::Tool(tool) if tool.status == ToolStatus::Running));
        set_phase(
            message,
            if running {
                Phase::Waiting
            } else {
                Phase::ProcessingResults
            },
            now,
        );
        self.turn.status = TurnStatus::Streaming;
    }

    fn reduce_workspace_artifact(
        &mut self,
        tool_call_id: &str,
        tool_name: &str,
        path: &str,
        payload: &JsonMap,
        now: Duration,
    ) {
        let path = if path.is_empty() {
            pytext::text(payload.get("path"))
        } else {
            path.to_owned()
        };
        let name = Some(truthy_text(payload.get("name")))
            .filter(|name| !name.is_empty())
            .unwrap_or_else(|| path_name(&path).to_owned());
        let mime_type = [payload.get("mime_type"), payload.get("mimeType")]
            .into_iter()
            .map(truthy_text)
            .find(|mime| !mime.is_empty())
            .unwrap_or_default();
        let size = if payload.contains_key("size_bytes") {
            payload.get("size_bytes")
        } else {
            payload.get("sizeBytes")
        };
        let artifact = Artifact {
            path: clean(&path),
            name: clean(&name),
            mime_type: clean(&mime_type),
            size_bytes: size.and_then(Value::as_i64),
        };
        merge_artifact(&mut self.artifacts, artifact.clone());
        // Tool names are held cleaned: compare like with like.
        let tool_name = clean(tool_name);
        let tool_id = if tool_call_id.is_empty() {
            self.active_tools
                .iter()
                .find(|tool| !tool_name.is_empty() && tool.name == tool_name)
                .map(|tool| tool.id.clone())
        } else {
            Some(tool_call_id.to_owned())
        };
        let Some(tool_id) = tool_id else {
            return;
        };
        if let Some(active) = self.active_tools.iter_mut().find(|tool| tool.id == tool_id) {
            merge_artifact(&mut active.artifacts, artifact.clone());
        }
        if let Some(message) = self.reply_to_update(now) {
            for tool in message.tool_steps_mut() {
                if tool.id == tool_id {
                    merge_artifact(&mut tool.artifacts, artifact.clone());
                }
            }
        }
    }

    fn reduce_task_completed(
        &mut self,
        task_id: &str,
        content: &str,
        todo_id: &str,
        error: bool,
        error_message: &str,
        now: Duration,
    ) {
        let content = if content.is_empty() && !error_message.is_empty() {
            format!("Task failed: {error_message}")
        } else {
            content.to_owned()
        };
        let cleaned = clean(&content);
        // A task's completion repeats its whole reply as a fallback: only
        // the part not already shown is added. A reply already settled (the
        // turn's `done` came first) is the one compared against; a new reply
        // opens only for text it did not show.
        if let Some(shown) = self.settled_reply_text() {
            if let Some(suffix) = completion_suffix(&cleaned, &shown) {
                self.push_text(suffix, Phase::Typing, now);
            }
        } else {
            // Compared with the whole reply, all its parts (D66), as the
            // output would go on into it; only text it adds splits it at a
            // notice.
            let shown = match self.reply() {
                Reply::Open(index)
                    if !self.transcript[index + 1..]
                        .iter()
                        .any(|entry| matches!(entry, Entry::User(_))) =>
                {
                    self.reply_text(index)
                }
                _ => String::new(),
            };
            let suffix = completion_suffix(&cleaned, &shown);
            let index = self.reply_for_output(Phase::Typing, now, suffix.is_some());
            if let Some(suffix) = suffix {
                let message = self.assistant_mut(index);
                message.push_text(suffix);
                set_phase(message, Phase::Typing, now);
            }
        }
        self.update_running_tools(
            if error {
                ToolStatus::Error
            } else {
                ToolStatus::Success
            },
            now,
        );
        if error {
            let text = [error_message, content.as_str()]
                .into_iter()
                .find(|text| !text.is_empty())
                .unwrap_or("Autonomous task failed.");
            self.errors.push(ErrorNotice {
                code: "autonomous_task_error".to_owned(),
                text: clean(text),
                details: details([("task_id", task_id.into()), ("todo_id", todo_id.into())]),
            });
        }
        let ending = if error {
            Outcome::Error
        } else {
            Outcome::Complete
        };
        self.close_turn_timing(ending, now);
        if let Some(message) = self.reply_to_update(now) {
            message.status = if error {
                MessageStatus::Error
            } else {
                MessageStatus::Complete
            };
        }
        self.turn.status = if error {
            TurnStatus::Error
        } else {
            TurnStatus::Complete
        };
        self.turn.queue = None;
        self.active_tools.clear();
    }

    fn reduce_error(&mut self, content: &str, code: &str, details: &JsonMap, now: Duration) {
        let stopped = code == error_code::CANCELLED;
        let index = self.reply_for_output(Phase::Processing, now, !stopped);
        if stopped {
            // A stop is the user's request, not a failure: no error record,
            // no error text in the reply, one marker. Not terminal: the
            // `done` that follows closes the turn.
            self.update_running_tools(ToolStatus::Cancelled, now);
            self.assistant_mut(index).status = MessageStatus::Complete;
            self.turn.status = TurnStatus::Cancelling;
            self.turn.queue = None;
            self.push_notice(NoticeKind::TurnStopped, "Stopped.", JsonMap::new());
            return;
        }
        self.errors.push(ErrorNotice {
            code: clean(code),
            text: clean(content),
            details: clean_map(details),
        });
        self.close_turn_timing(Outcome::Error, now);
        let message = self.assistant_mut(index);
        message.push_error(clean(or(content, "Unknown error")));
        set_phase(message, Phase::Typing, now);
        message.status = MessageStatus::Error;
        self.turn.status = TurnStatus::Error;
        self.turn.queue = None;
    }

    fn reduce_done(
        &mut self,
        context_stats: &JsonMap,
        model: &str,
        status: &str,
        tool_call_count: Option<i64>,
        dispatched_to: &JsonMap,
        now: Duration,
    ) {
        if status == "cancelled" {
            self.update_running_tools(ToolStatus::Cancelled, now);
        }
        // A dispatched turn ran elsewhere: its figures are another thread's.
        if dispatched_to.is_empty() {
            if !context_stats.is_empty() {
                self.context_stats = clean_map(context_stats);
            }
            if !model.is_empty() {
                self.model = clean(model);
            }
            // Only the done's own figures count. The Python client re-adds
            // the previous turn's figures when a done carries none (a
            // command answered without a turn): deviation D51.
            self.accumulate_usage(context_stats);
            // The summary recorded at the turn's error took the figures of
            // the turn before; these are its own.
            if let Some(index) = self.open_summary {
                let (model, stats) = (self.model.clone(), self.context_stats.clone());
                if let Entry::TurnSummary(summary) = self.entry_mut(index) {
                    summary.model = model;
                    summary.context_stats = stats;
                }
            }
        }
        self.open_summary = None;
        let failed = self.turn.status == TurnStatus::Error;
        let stopped = status == "cancelled" || self.turn.status == TurnStatus::Cancelling;
        let outcome = if stopped {
            Outcome::Cancelled
        } else if failed {
            Outcome::Error
        } else {
            Outcome::Complete
        };
        self.close_turn_timing(outcome, now);
        if let Some(message) = self.reply_to_update(now) {
            message.status = if failed {
                MessageStatus::Error
            } else {
                MessageStatus::Complete
            };
        }
        self.turn.status = if failed {
            TurnStatus::Error
        } else {
            TurnStatus::Complete
        };
        self.turn.queue = None;
        self.turn.compacting = None;
        self.turn.tool_call_count = tool_call_count;
    }

    /// Adds a done's token figures, unless the server says it recorded no
    /// usage for the turn (`turn_recorded: false`) or both are zero. A
    /// figure beyond `i64` counts as the bound it passed, and sums saturate
    /// there (deviation D55).
    fn accumulate_usage(&mut self, stats: &JsonMap) {
        if stats.get("turn_recorded") == Some(&Value::Bool(false)) {
            return;
        }
        let tokens = |key: &str| match stats.get(key) {
            Some(Value::Number(number)) => number
                .as_i64()
                .or_else(|| number.as_u64().map(|_| i64::MAX))
                .or_else(|| {
                    // An integral float, as `int()` reads it; `as` saturates.
                    number
                        .as_f64()
                        .filter(|float| float.fract() == 0.0)
                        .map(|float| float as i64)
                })
                .unwrap_or(0),
            _ => 0,
        };
        let (input, output) = (tokens("input_tokens"), tokens("output_tokens"));
        if input == 0 && output == 0 {
            return;
        }
        let model = if self.model.is_empty() {
            "unknown".to_owned()
        } else {
            self.model.clone()
        };
        self.usage.input = self.usage.input.saturating_add(input);
        self.usage.output = self.usage.output.saturating_add(output);
        self.usage.turns = self.usage.turns.saturating_add(1);
        match self
            .usage
            .per_model
            .iter_mut()
            .find(|(name, _, _)| *name == model)
        {
            Some((_, model_in, model_out)) => {
                *model_in = model_in.saturating_add(input);
                *model_out = model_out.saturating_add(output);
            }
            None => self.usage.per_model.push((model, input, output)),
        }
    }

    /// Closes the running turn's clock at an ending. A turn this session
    /// saw start gets its length; a redundant ending (the `done` after an
    /// error) changes nothing; a turn joined mid-way gets an outcome and no
    /// length, rather than a misleading partial one.
    fn close_turn_timing(&mut self, outcome: Outcome, now: Duration) {
        if let Some(started) = self.turn.started_at.take() {
            self.turn.last_duration = Some(now.saturating_sub(started));
            self.turn.outcome = outcome;
        } else if !matches!(self.turn.status, TurnStatus::Complete | TurnStatus::Error) {
            self.turn.last_duration = None;
            self.turn.outcome = outcome;
        }
    }

    /// Records the summary line's data once per reply, when a turn has
    /// ended on a reply that shows something. Recorded at any other ending
    /// than a `done`, it stays open for the `done` that follows.
    fn record_turn_end(&mut self, at_done: bool) {
        if !matches!(self.turn.status, TurnStatus::Complete | TurnStatus::Error) {
            return;
        }
        let Reply::Open(index) = self.reply() else {
            return;
        };
        if !self.parts(index).any(AssistantMessage::has_body)
            || self.transcript[index + 1..]
                .iter()
                .any(|entry| matches!(entry, Entry::TurnSummary(_)))
        {
            return;
        }
        let summary = Entry::TurnSummary(TurnSummary {
            duration: self.turn.last_duration,
            outcome: self.turn.outcome,
            model: self.model.clone(),
            context_stats: self.context_stats.clone(),
            scripts: self.scripts.clone(),
        });
        let at = self.insert_under_reply(index, summary);
        if !at_done {
            self.open_summary = Some(at);
        }
    }

    /// Puts the summary line under the open reply at `reply` and returns
    /// its index: after the reply and the turn's notices, above any command
    /// run meanwhile. Such a command is no part of the turn, and a summary
    /// under its output would read as the command's own time. The commands
    /// are still held behind the open reply, never printed, so moving them
    /// rewrites no printed row.
    fn insert_under_reply(&mut self, reply: usize, summary: Entry) -> usize {
        let is_command = |entry: &Entry| matches!(entry, Entry::Command(_));
        let Some(first) = self.transcript[reply + 1..]
            .iter()
            .position(is_command)
            .map(|offset| reply + 1 + offset)
        else {
            self.push_entry(summary);
            return self.transcript.len() - 1;
        };
        debug_assert!(self.settled <= first, "a held command is not final");
        self.touch(first);
        let (commands, turn): (Vec<Entry>, Vec<Entry>) =
            self.transcript.drain(first..).partition(is_command);
        self.transcript.extend(turn);
        let at = self.transcript.len();
        self.transcript.push(summary);
        self.transcript.extend(commands);
        self.change.appended += 1;
        at
    }

    /// Moves the settled prefix up to the first entry an event can still
    /// change.
    fn settle(&mut self) {
        let floor = self.settled.max(self.segment_start);
        let tail = &self.transcript[floor..];
        // A summary still open for its `done` closes nothing yet: output
        // after an error goes on into the reply, as in the Python client, and
        // that reply (above the summary) holds the frontier.
        let open = self.open_summary.map(|index| index - floor);
        let summary_after = |offset: usize| {
            tail.iter()
                .enumerate()
                .skip(offset + 1)
                .any(|(at, entry)| matches!(entry, Entry::TurnSummary(_)) && Some(at) != open)
        };
        let reply = tail
            .iter()
            .rposition(|entry| matches!(entry, Entry::Assistant(_)))
            .filter(|offset| !summary_after(*offset));
        let user = tail
            .iter()
            .rposition(|entry| matches!(entry, Entry::User(_)))
            .filter(|offset| !summary_after(*offset));
        let frontier = [reply, user]
            .into_iter()
            .flatten()
            .min()
            .map_or(self.transcript.len(), |offset| floor + offset);
        self.settled = self.settled.max(frontier);
    }

    /// The provider refused the messages the turn ends on: the last run of
    /// user messages (a queued batch is several), kept for
    /// [`Session::take_refused`]. `cut`: an interactive turn's, so its
    /// exchange goes, from the run to the end. The search stops at an
    /// autonomous or rewind notice before reaching one; a run from before
    /// the last compaction is out of the reducer's reach and stays.
    ///
    /// The server takes back only messages nothing ran for, so a run with a
    /// tool call after it is not the one it means (that was an input drawn
    /// as a notice): it is not reported. It is cut all the same, as the
    /// Python client cuts it.
    ///
    /// A command run during the refused turn is not part of the refusal:
    /// one held behind the open reply, so never printed, is appended again
    /// after the cut. One above it (before the turn, or before a notice that
    /// split the reply) was printed, and a copy would print it twice, so it
    /// goes with the cut.
    fn rewind_refused(&mut self, cut: bool) {
        self.refused.clear();
        let mut run = None;
        let mut ran = false;
        for index in (0..self.transcript.len()).rev() {
            match &self.transcript[index] {
                Entry::User(_) => {
                    // A command run between two messages parts nothing.
                    let first = self.transcript[..=index]
                        .iter()
                        .enumerate()
                        .rev()
                        .take_while(|(_, entry)| {
                            matches!(entry, Entry::User(_) | Entry::Command(_))
                        })
                        .filter(|(_, entry)| matches!(entry, Entry::User(_)))
                        .last();
                    run = first.map(|(first, _)| first..index + 1);
                    break;
                }
                Entry::Notice(Notice {
                    kind: NoticeKind::Autonomous | NoticeKind::TurnRewound,
                    ..
                }) => break,
                Entry::Assistant(reply) => {
                    ran |= reply.steps.iter().any(|step| matches!(step, Step::Tool(_)));
                }
                Entry::Notice(_) | Entry::TurnSummary(_) | Entry::Command(_) => {}
            }
        }
        let Some(run) = run else {
            return;
        };
        if !ran {
            self.refused = self.transcript[run.clone()]
                .iter()
                .filter_map(|entry| match entry {
                    Entry::User(user) => Some(user.clone()),
                    _ => None,
                })
                .collect();
        }
        if !cut || run.start < self.segment_start {
            return;
        }
        let open = (self.settled..self.transcript.len()).find(|&index| {
            matches!(self.transcript[index], Entry::Assistant(_))
                && !continued(&self.transcript, index)
        });
        let held: Vec<Entry> = self.transcript
            [open.map_or(self.transcript.len(), |open| open.max(run.start))..]
            .iter()
            .filter(|entry| matches!(entry, Entry::Command(_)))
            .cloned()
            .collect();
        self.truncate_entries(run.start);
        for entry in held {
            self.push_entry(entry);
        }
    }

    /// Closes everything still live before a compaction notice: a streaming
    /// reply becomes complete, a running or pending tool call is cancelled.
    fn close_live_replies(&mut self, now: Duration) {
        let floor = self.settled.max(self.segment_start);
        for index in floor..self.transcript.len() {
            let Entry::Assistant(message) = &self.transcript[index] else {
                continue;
            };
            let live = message.status == MessageStatus::Streaming
                || message.steps.iter().any(|step| {
                    matches!(step, Step::Tool(tool)
                        if matches!(tool.status, ToolStatus::Running | ToolStatus::Pending))
                });
            if !live {
                continue;
            }
            let message = self.assistant_mut(index);
            if message.status == MessageStatus::Streaming {
                message.status = MessageStatus::Complete;
            }
            for tool in message.tool_steps_mut() {
                if matches!(tool.status, ToolStatus::Running | ToolStatus::Pending) {
                    tool.status = ToolStatus::Cancelled;
                    tool.ended = Some(now);
                }
            }
        }
    }

    /// Marks every running tool of the turn, and of the open reply, with an
    /// ending status.
    fn update_running_tools(&mut self, status: ToolStatus, now: Duration) {
        for tool in self
            .active_tools
            .iter_mut()
            .filter(|tool| tool.status == ToolStatus::Running)
        {
            tool.status = status;
            tool.ended = Some(now);
        }
        if let Some(message) = self.reply_to_update(now) {
            for tool in message.tool_steps_mut() {
                if tool.status == ToolStatus::Running {
                    tool.status = status;
                    tool.ended = Some(now);
                }
            }
        }
    }

    fn push_notice(&mut self, kind: NoticeKind, text: &str, details: JsonMap) {
        self.push_entry(Entry::Notice(Notice {
            kind,
            text: clean(text),
            dedupe_key: None,
            details: clean_map(&details),
        }));
    }

    /// Appends text that is not a streamed delta to the reply output goes
    /// into.
    fn push_text(&mut self, text: &str, phase: Phase, now: Duration) {
        let index = self.output_reply(phase, now);
        let message = self.assistant_mut(index);
        message.push_text(text);
        set_phase(message, phase, now);
    }

    fn set_active(&mut self, step: ToolStep) {
        match self.active_tools.iter_mut().find(|tool| tool.id == step.id) {
            Some(existing) => *existing = step,
            None => self.active_tools.push(step),
        }
    }

    fn running_tool_named(&self, name: &str) -> Option<String> {
        if name.is_empty() {
            return None;
        }
        self.active_tools
            .iter()
            .find(|tool| tool.name == clean(name) && tool.status == ToolStatus::Running)
            .map(|tool| tool.id.clone())
    }

    /// An id for a call the wire did not name. The digits are a counter, so
    /// a session reduces the same way every time.
    fn local_id(&mut self, name: &str, fallback: &str) -> String {
        self.next_local_id += 1;
        let prefix: String = name
            .to_lowercase()
            .chars()
            .filter(|c| c.is_alphanumeric() || *c == '-')
            .collect();
        let prefix = if prefix.is_empty() { fallback } else { &prefix };
        format!("{prefix}-local{:04}", self.next_local_id)
    }

    fn last_assistant_index(&self) -> Option<usize> {
        let start = self.segment_start;
        self.transcript[start..]
            .iter()
            .rposition(|entry| matches!(entry, Entry::Assistant(_)))
            .map(|offset| start + offset)
    }

    fn reply(&self) -> Reply {
        match self.last_assistant_index() {
            Some(index) if index >= self.settled => Reply::Open(index),
            Some(_) => Reply::Settled,
            None => Reply::Absent,
        }
    }

    /// The text of the segment's last reply when it is settled and output
    /// would have gone into it (no user message after it).
    fn settled_reply_text(&self) -> Option<String> {
        if self.reply() != Reply::Settled {
            return None;
        }
        let index = self.last_assistant_index()?;
        (!self.transcript[index + 1..]
            .iter()
            .any(|entry| matches!(entry, Entry::User(_))))
        .then(|| self.reply_text(index))
    }

    /// The reply an adjustment (a status, an artifact, a tool settling)
    /// applies to: the open reply, or a new streaming one when the segment
    /// has none, as in the Python client. `None` when the last reply is
    /// settled.
    fn reply_to_update(&mut self, now: Duration) -> Option<&mut AssistantMessage> {
        let index = match self.reply() {
            Reply::Open(index) => index,
            Reply::Absent => self.output_reply(Phase::Processing, now),
            Reply::Settled => return None,
        };
        Some(self.assistant_mut(index))
    }

    /// The index of the reply model output goes into, streaming in `phase`.
    ///
    /// Output after a user message the turn absorbed mid-turn opens a NEW
    /// reply (closing the interrupted one), so the transcript reads in the
    /// order things happened. Output after a notice that came in the middle
    /// of the reply goes on into a new part of the same reply below the
    /// notice (`continues`, D66). Either split waits for that output: a turn
    /// that ends right after one closes on the reply it had. Output after a
    /// settled reply opens a new one too (D56).
    fn output_reply(&mut self, phase: Phase, now: Duration) -> usize {
        self.reply_for_output(phase, now, true)
    }

    /// [`output_reply`](Self::output_reply), where `at_notice` says whether
    /// the output splits the reply at a notice: not for what adds nothing
    /// to show (a stop's marker, a task's completion that repeats the
    /// reply).
    fn reply_for_output(&mut self, phase: Phase, now: Duration, at_notice: bool) -> usize {
        self.turn.status = TurnStatus::Streaming;
        self.turn.queue = None;
        let index = match self.reply() {
            Reply::Open(index)
                if self.transcript[index + 1..]
                    .iter()
                    .any(|entry| matches!(entry, Entry::User(_))) =>
            {
                self.close_part(index);
                return self.push_reply(phase, now);
            }
            Reply::Open(index) if at_notice && self.noticed_mid_reply(index) => {
                self.close_part(index);
                let Entry::Assistant(above) = &self.transcript[index] else {
                    unreachable!("the reducer addresses replies by their index")
                };
                let mut part = AssistantMessage::new(above.phase, above.phase_since);
                part.reasoning_call = above.reasoning_call;
                part.continues = true;
                self.push_entry(Entry::Assistant(part));
                self.transcript.len() - 1
            }
            Reply::Open(index) => index,
            Reply::Settled | Reply::Absent => return self.push_reply(phase, now),
        };
        let message = self.assistant_mut(index);
        if message.status != MessageStatus::Streaming || message.phase != phase {
            message.status = MessageStatus::Streaming;
            set_phase(message, phase, now);
        }
        index
    }

    fn push_reply(&mut self, phase: Phase, now: Duration) -> usize {
        self.push_entry(Entry::Assistant(AssistantMessage::new(phase, now)));
        self.transcript.len() - 1
    }

    /// Closes the open reply at `index` where output leaves it.
    fn close_part(&mut self, index: usize) {
        let interrupted = self.assistant_mut(index);
        if interrupted.status == MessageStatus::Streaming {
            interrupted.status = MessageStatus::Complete;
        }
    }

    /// Whether a notice came after the open reply at `index` while it was
    /// still being written, so that its next output goes below the notice.
    /// Not while one of its tool calls is still running (its result lands
    /// on its row above), and not once its turn's summary is recorded
    /// (output after an error goes on into the reply, as in the Python
    /// client).
    fn noticed_mid_reply(&self, index: usize) -> bool {
        let Entry::Assistant(reply) = &self.transcript[index] else {
            return false;
        };
        let live_tool = reply.steps.iter().any(|step| {
            matches!(step, Step::Tool(tool)
                if matches!(tool.status, ToolStatus::Running | ToolStatus::Pending))
        });
        let after = &self.transcript[index + 1..];
        !live_tool
            && after.iter().any(|entry| matches!(entry, Entry::Notice(_)))
            && !after
                .iter()
                .any(|entry| matches!(entry, Entry::TurnSummary(_)))
    }

    /// The open reply output would go on into, when it has a row for the
    /// tool call `id`.
    fn open_reply_with_tool(&self, id: &str) -> Option<usize> {
        let Reply::Open(index) = self.reply() else {
            return None;
        };
        let after = &self.transcript[index + 1..];
        match &self.transcript[index] {
            Entry::Assistant(reply)
                if !after.iter().any(|entry| matches!(entry, Entry::User(_)))
                    && reply
                        .steps
                        .iter()
                        .any(|step| matches!(step, Step::Tool(tool) if tool.id == id)) =>
            {
                Some(index)
            }
            _ => None,
        }
    }

    /// The first part of the reply whose last part is at `index`.
    fn first_part(&self, mut index: usize) -> usize {
        while let Entry::Assistant(part) = &self.transcript[index]
            && part.continues
            && let Some(above) = self.transcript[self.segment_start..index]
                .iter()
                .rposition(|entry| matches!(entry, Entry::Assistant(_)))
        {
            index = self.segment_start + above;
        }
        index
    }

    /// The parts of the reply whose last part is at `index`, in order.
    fn parts(&self, index: usize) -> impl Iterator<Item = &AssistantMessage> {
        self.transcript[self.first_part(index)..=index]
            .iter()
            .filter_map(|entry| match entry {
                Entry::Assistant(part) => Some(part),
                _ => None,
            })
    }

    /// The reply text of the reply whose last part is at `index`, all its
    /// parts.
    fn reply_text(&self, index: usize) -> String {
        self.parts(index)
            .map(AssistantMessage::response_text)
            .collect()
    }

    // The reducer changes the transcript through the five functions below,
    // which keep `change` (and the open summary and text stream) right. Two
    // others do their own bookkeeping: `insert_under_reply`, which moves the
    // commands a summary goes above, and `remove_last_exchange`, which is no
    // event's and reports the entries it took by their indices.

    fn touch(&mut self, index: usize) {
        self.change.first = Some(self.change.first.map_or(index, |first| first.min(index)));
    }

    fn entry_mut(&mut self, index: usize) -> &mut Entry {
        self.touch(index);
        &mut self.transcript[index]
    }

    fn assistant_mut(&mut self, index: usize) -> &mut AssistantMessage {
        match self.entry_mut(index) {
            Entry::Assistant(message) => message,
            _ => unreachable!("the reducer addresses replies by their index"),
        }
    }

    fn push_entry(&mut self, entry: Entry) {
        if matches!(entry, Entry::Assistant(_)) {
            // A new reply: a `done` from here on is its turn's.
            self.open_summary = None;
        }
        self.touch(self.transcript.len());
        self.transcript.push(entry);
        self.change.appended += 1;
    }

    /// Removes entries from `len` on. Only the rewind calls it, and before
    /// it appends its notice: `removed` counts entries the event found.
    fn truncate_entries(&mut self, len: usize) {
        let count = self.transcript.len().saturating_sub(len);
        if count == 0 {
            return;
        }
        debug_assert_eq!(self.change.appended, 0, "a cut follows no append");
        self.touch(len);
        self.transcript.truncate(len);
        self.change.removed += count;
        self.settled = self.settled.min(len);
        self.open_summary = self.open_summary.filter(|index| *index < len);
        self.stream = None;
    }
}

/// What a task's completion adds to a reply that shows `shown`: all of it
/// when nothing is shown, the rest when it repeats what is shown, nothing
/// otherwise.
fn completion_suffix<'a>(content: &'a str, shown: &str) -> Option<&'a str> {
    if content.is_empty() {
        return None;
    }
    if shown.is_empty() {
        return Some(content);
    }
    content
        .strip_prefix(shown)
        .filter(|suffix| !suffix.is_empty())
}

fn set_phase(message: &mut AssistantMessage, phase: Phase, now: Duration) {
    message.phase = phase;
    message.phase_since = now;
}

fn details<const N: usize>(pairs: [(&str, Value); N]) -> JsonMap {
    pairs
        .into_iter()
        .map(|(key, value)| (key.to_owned(), value))
        .collect()
}

/// What a turn absorbing one queued input adds to the transcript. A user
/// message becomes a user entry, unless it is this client's own queued
/// request (already echoed when it was sent); any other input becomes a
/// one-line marker.
pub(crate) fn absorbed_entry(prompt: &JsonMap, already_echoed: &[String]) -> Option<Entry> {
    if truthy_text(prompt.get("source")) == "user" {
        let prompt_id = truthy_text(prompt.get("prompt_id"));
        return (!already_echoed.contains(&prompt_id)).then(|| {
            Entry::User(UserMessage {
                text: clean(&truthy_text(prompt.get("text"))),
                prompt_id,
                ..UserMessage::default()
            })
        });
    }
    Some(Entry::Notice(Notice {
        kind: NoticeKind::QueuedInput,
        text: clean(&copy::queued_input(prompt)),
        dedupe_key: None,
        details: details([("source", clean(&truthy_text(prompt.get("source"))).into())]),
    }))
}
