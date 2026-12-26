//! Stream events: one wire payload (a JSON object as text) to one typed event.
//!
//! The port of the Python client's normalization (`triggers/cli/events.py`):
//! the same aliases, defaults and coercions, so both clients read a payload
//! the same way. Parsing never fails on content: an unknown type becomes a
//! [`Event::Diagnostic`], an unknown field is ignored, a field of the wrong
//! JSON type takes its default.
//!
//! Events carry the wire text EXACTLY as sent. Cleaning text for display
//! happens once, where it enters the transcript (`state`), so the one-shot
//! JSON output (`oneshot`) can still report what the server said.

use serde_json::{Map, Value};

use crate::pyjson;
use crate::pytext::{self, text, truncated_int};

pub type JsonMap = Map<String, Value>;

/// One parsed payload: the event, the thread it belongs to and its resume
/// position.
#[derive(Clone, Debug, PartialEq)]
pub struct Parsed {
    /// The payload's `thread_id` (or `threadId`), else the default the
    /// caller gave (the request's thread).
    pub thread_id: Option<String>,
    /// The payload's `seq`, when it carries one. Mirrored queue events and
    /// `turn_replay_gap` carry none.
    pub seq: Option<u64>,
    pub event: Event,
}

impl Parsed {
    /// An error this client reports in the thread's stream itself.
    #[must_use]
    pub fn error(thread_id: &str, content: &str, code: &str, details: JsonMap) -> Self {
        Self {
            thread_id: Some(thread_id.to_owned()),
            seq: None,
            event: Event::Error {
                content: content.to_owned(),
                code: code.to_owned(),
                details,
            },
        }
    }

    /// The `done` this client makes for a turn the wire never ended.
    #[must_use]
    pub fn local_done(thread_id: &str, dispatched_to: JsonMap) -> Self {
        Self {
            thread_id: Some(thread_id.to_owned()),
            seq: None,
            event: Event::Done {
                context_stats: JsonMap::new(),
                model: String::new(),
                title: String::new(),
                status: "complete".to_owned(),
                tool_call_count: None,
                dispatched_to,
            },
        }
    }
}

/// Which of the five sub-turn queue transitions a [`Event::PromptQueue`] is.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum QueueKind {
    PromptQueued,
    PromptInjected,
    PromptAbsorbed,
    TurnHalted,
    FanoutDropped,
}

/// Events the reducer leaves alone because a runtime answers them with a
/// form or an acknowledgement. The payload is kept whole for that runtime.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum InteractiveKind {
    HookApproval,
    HookApprovalResolved,
    FallbackPrompt,
    FallbackPromptResolved,
    CliConfig,
}

/// A stream event, with the fields the Python client reads.
#[derive(Clone, Debug, PartialEq)]
pub enum Event {
    LlmCallStarted {
        reasoning: bool,
        model: String,
    },
    ContextUsage {
        /// The occupancy keys the payload carried, nulls included.
        usage: JsonMap,
        dispatched_to: JsonMap,
    },
    Thinking {
        content: String,
        /// A progress update (a note for the user), not reasoning.
        update: bool,
    },
    ToolCallDelta {
        content: String,
    },
    ToolCall {
        id: String,
        name: String,
        args: JsonMap,
    },
    ToolResult {
        id: String,
        name: String,
        result: Value,
        status: String,
        duration_ms: Option<i64>,
    },
    Response {
        content: String,
    },
    WorkspaceArtifact {
        tool_call_id: String,
        tool_name: String,
        path: String,
        artifact: JsonMap,
    },
    ToolReload {
        tools: Vec<String>,
        ttl: String,
        ttl_seconds: Option<i64>,
        source: String,
        skill_name: Option<String>,
        reason: String,
    },
    Dispatched {
        target_thread_id: String,
        title: String,
        original_thread_id: String,
        matched_ref: String,
        /// The payload's `dispatched_to` object (the turn protocol finalizes
        /// a dispatched stream with it).
        dispatched_to: JsonMap,
    },
    Queued {
        message: String,
        holder: String,
        held_seconds: Option<f64>,
    },
    Compacting {
        message: String,
    },
    Compacted {
        summary: String,
        messages_removed: i64,
        auto_resumed: bool,
    },
    ContextAttached {
        summary: String,
    },
    IterationLimit {
        content: String,
        scope: String,
        reason: String,
        max_iterations: Option<i64>,
        tool_call_count: Option<i64>,
        agent_name: String,
        repeated_tool_name: String,
        repeated_count: Option<i64>,
    },
    TurnRewound {
        content: String,
        prompt: String,
        to_message_id: String,
        reason: String,
        removed: Option<i64>,
        model: String,
        autonomous: bool,
    },
    TaskStarted {
        task_id: String,
        prompt: String,
        todo_id: String,
        source: String,
    },
    TaskCompleted {
        task_id: String,
        content: String,
        todo_id: String,
        error: bool,
        error_message: String,
    },
    ProviderFallback {
        from_model: String,
        to_model: String,
        hold_seconds: Option<i64>,
        permanent: bool,
        reason: String,
        http_status: Option<i64>,
        rewound: bool,
    },
    FallbackHoldReclaimed {
        outcome: String,
        from_model: String,
        to_model: String,
        expires_at: String,
        permanent: bool,
    },
    ProviderRetry {
        model: String,
        attempt: Option<i64>,
        max_retries: Option<i64>,
        reason: String,
    },
    Error {
        content: String,
        code: String,
        details: JsonMap,
    },
    Done {
        context_stats: JsonMap,
        model: String,
        title: String,
        status: String,
        tool_call_count: Option<i64>,
        dispatched_to: JsonMap,
    },
    PromptQueue {
        kind: QueueKind,
        prompts: Vec<JsonMap>,
        prompt_id: String,
        prompt_ids: Vec<String>,
        /// `prompt_queued`: the thread whose queue holds the request, which
        /// is where it is withdrawn (another thread's when an `@thread`
        /// request was routed away). Not parsed by the Python client.
        queue_thread_id: String,
        /// `prompt_queued`: its place in that queue, 1 first.
        position: Option<i64>,
    },
    /// A known event shown as at most one transcript line; `content` empty
    /// for the silent ones.
    Notice {
        source_type: String,
        content: String,
        dedupe_key: String,
    },
    Interactive {
        kind: InteractiveKind,
        payload: JsonMap,
    },
    /// Turn protocol frames, consumed by `turn`. A `turn_attach` that
    /// reaches the reducer is out of place (deviation D55 notes it).
    TurnStarted {
        turn_id: Option<String>,
    },
    /// The frame that opens a re-attach stream: the buffered turn's id,
    /// and its snapshot (`state`, `last_seq`, `user_message_id`, ...) as
    /// sent.
    TurnAttach {
        turn_id: Option<String>,
        payload: JsonMap,
    },
    TurnReplayGap {
        turn_id: Option<String>,
    },
    /// An unknown or malformed event, kept for diagnostics.
    Diagnostic {
        source_type: String,
        message: String,
        payload: JsonMap,
    },
}

/// The `error` codes a client branches on (`Event::Error::code`).
pub mod code {
    /// A stop ended the turn. A turn's own stream says it before its
    /// `done`, and the backend mirrors it to every message that turn had
    /// absorbed.
    pub const CANCELLED: &str = "cancelled";
    /// A user's stop took the queued request back out of the queue
    /// (`core/pending_prompt_queue.RESTORED_ERROR_CODE`).
    pub const RESTORED: &str = "restored";
    /// A client withdrew the queued request (`DELETE
    /// /threads/{id}/queue/{prompt_id}`).
    pub const WITHDRAWN: &str = "withdrawn";
    /// The client's own: a queued request's stream ended before the backend
    /// said what became of it (`transport/base.py` `QUEUE_OBSERVER_LOST`).
    pub const QUEUE_OBSERVER_LOST: &str = "queue_observer_lost";
    /// The client's own: the rest of a turn cannot be drawn, because its
    /// stream could not be rejoined or something else took the screen.
    pub const TURN_LOST: &str = "turn_lost";
}

/// Where a sliding window stands: in a `done` payload's `context_stats` and
/// the overview's `context`, in that mode alone, and never in `context_usage`.
pub const SLIDING_WINDOW_KEYS: [&str; 2] = ["context_cycles", "sliding_window_cycles"];

/// The occupancy keys a `context_usage` payload can carry: a subset of the
/// `done` payload's `context_stats` keys, with the same meaning.
pub const CONTEXT_USAGE_KEYS: [&str; 7] = [
    "total_tokens",
    "context_limit",
    "usage_percentage",
    "compact_trigger_tokens",
    "compact_threshold_mode",
    "context_management",
    "model",
];

/// Known events that render nothing.
const SILENT_TYPES: [&str; 8] = [
    "turn_resumed",
    "response_refused",
    "thinking_reasoning_dropped",
    "empty_turn",
    "empty_turn_retry",
    "reply_suppressed",
    "ui_prompt_result",
    "workflow_step",
];

/// Known events that render as one line ([`notice_text`]).
const NOTICE_TYPES: [&str; 11] = [
    "output_truncated",
    "image_input_unsupported",
    "thinking_display_unsupported",
    "hook_activity",
    "auth_prompt",
    "auth_prompt_resolved",
    "auth_prompt_cancelled",
    "ui_prompt",
    "workflow_approval",
    "workflow_approval_resolved",
    "workflow_run_finished",
];

/// Parses one payload.
///
/// `None` for text that is not JSON, and for JSON `null`: the Python
/// client's SSE layer drops both before normalization, so they leave no
/// trace. Any other non-object value is a malformed-event diagnostic
/// (where the Python transport ends the stream: deviation D55), and so is
/// a payload nested deeper than this parser reads (127 levels; Python reads
/// it), so that it does not vanish without a trace. The parser stops at
/// that depth before it can tell a valid payload from a broken one, so the
/// diagnostic covers both.
///
/// The server writes payloads with Python's `json.dumps`, which spells a
/// non-finite float as a bare `NaN`, `Infinity` or `-Infinity`, and the
/// Python client reads them back. Strict JSON has no such tokens, so a
/// payload that fails only because of them is read with each one as `null`:
/// a `done` with a non-finite figure still ends its turn.
#[must_use]
pub fn parse(payload: &str, default_thread_id: Option<&str>) -> Option<Parsed> {
    Some(match read_object(payload)? {
        Ok(outer) => typed(outer, default_thread_id),
        Err(diagnostic) => diagnostic,
    })
}

/// [`parse`]'s first half: the payload as the object it holds, for a reader
/// that needs a mark the typed event does not carry. `Err` is the
/// diagnostic that stands for a payload that is no readable object.
pub(crate) fn read_object(payload: &str) -> Option<Result<JsonMap, Parsed>> {
    let value: Value = match serde_json::from_str(payload) {
        Ok(value) => value,
        Err(error) => match non_finite_as_null(payload).map(|text| serde_json::from_str(&text)) {
            Some(Ok(value)) => value,
            Some(Err(retry)) if too_deep(&retry) => {
                return Some(Err(nested_too_deeply(payload)));
            }
            _ if too_deep(&error) => return Some(Err(nested_too_deeply(payload))),
            _ => return None,
        },
    };
    match value {
        Value::Null => None,
        Value::Object(outer) => Some(Ok(outer)),
        other => {
            let mut detail = JsonMap::new();
            detail.insert("value".to_owned(), Value::String(pyjson::dumps(&other)));
            Some(Err(malformed(
                "Malformed stream event: expected a mapping.",
                detail,
            )))
        }
    }
}

/// [`parse`]'s second half: the event `outer` is.
pub(crate) fn typed(outer: JsonMap, default_thread_id: Option<&str>) -> Parsed {
    let seq = outer.get("seq").and_then(Value::as_u64);
    let payload = envelope_payload(outer);
    let thread_id = opt_text(first(&payload, &["thread_id", "threadId"]))
        .or(default_thread_id.map(str::to_owned));
    let event_type = text(first(&payload, &["type"]));
    let event = event_from(&event_type, &payload);
    Parsed {
        thread_id,
        seq,
        event,
    }
}

/// The nesting `serde_json` reads: 127 levels, the payload object included.
fn too_deep(error: &serde_json::Error) -> bool {
    error.to_string().starts_with("recursion limit exceeded")
}

fn nested_too_deeply(payload: &str) -> Parsed {
    let mut detail = JsonMap::new();
    detail.insert("length".to_owned(), Value::from(payload.len()));
    malformed("Malformed stream event: nested too deeply to read.", detail)
}

fn malformed(message: &str, detail: JsonMap) -> Parsed {
    Parsed {
        thread_id: None,
        seq: None,
        event: Event::Diagnostic {
            source_type: "malformed".to_owned(),
            message: message.to_owned(),
            payload: detail,
        },
    }
}

/// `text` with every bare `NaN`, `Infinity` and `-Infinity` outside a
/// string replaced by `null`; `None` when there is none.
fn non_finite_as_null(text: &str) -> Option<String> {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    let mut in_string = false;
    let mut replaced = false;
    while let Some(c) = rest.chars().next() {
        if in_string {
            match c {
                '\\' => {
                    // An escape and the character it escapes, whatever it is.
                    let escaped: String = rest.chars().take(2).collect();
                    out.push_str(&escaped);
                    rest = &rest[escaped.len()..];
                    continue;
                }
                '"' => in_string = false,
                _ => {}
            }
        } else if c == '"' {
            in_string = true;
        } else if let Some(token) = ["-Infinity", "Infinity", "NaN"]
            .into_iter()
            .find(|token| rest.starts_with(token))
        {
            out.push_str("null");
            rest = &rest[token.len()..];
            replaced = true;
            continue;
        }
        out.push(c);
        rest = &rest[c.len_utf8()..];
    }
    replaced.then_some(out)
}

/// The `{type, thread_id, data: {...}}` envelope some producers used: the
/// nested object is the payload, with the outer identity keys as defaults.
fn envelope_payload(outer: JsonMap) -> JsonMap {
    let Some(Value::Object(nested)) = outer.get("data") else {
        return outer;
    };
    let mut payload = nested.clone();
    for key in ["type", "thread_id", "threadId"] {
        if let Some(value) = outer.get(key) {
            payload.entry(key).or_insert_with(|| value.clone());
        }
    }
    payload
}

fn event_from(event_type: &str, p: &JsonMap) -> Event {
    match event_type {
        "llm_call_started" => Event::LlmCallStarted {
            reasoning: boolean(first(p, &["reasoning"]), false),
            model: text(first(p, &["model"])),
        },
        "context_usage" => Event::ContextUsage {
            usage: CONTEXT_USAGE_KEYS
                .iter()
                .filter_map(|key| p.get(*key).map(|value| ((*key).to_owned(), value.clone())))
                .collect(),
            dispatched_to: as_map(first(p, &["dispatched_to", "dispatchedTo"])),
        },
        "thinking" => Event::Thinking {
            content: text(first(p, &["content", "message"])),
            update: boolean(first(p, &["update"]), false),
        },
        "tool_call_delta" => Event::ToolCallDelta {
            content: text(first(p, &["content", "message"])),
        },
        "tool_call" => Event::ToolCall {
            id: text(first(p, &["id", "tool_call_id", "toolCallId"])),
            name: text(first(p, &["name", "tool_name", "toolName"])),
            args: as_map(first(p, &["args", "arguments"])),
        },
        "tool_result" => Event::ToolResult {
            id: text(first(p, &["id", "tool_call_id", "toolCallId"])),
            name: text(first(p, &["name", "tool_name", "toolName"])),
            result: first(p, &["result", "content"])
                .cloned()
                .unwrap_or_else(|| Value::String(String::new())),
            status: text_or(first(p, &["status"]), "success"),
            duration_ms: first(p, &["duration_ms", "durationMs"]).and_then(truncated_int),
        },
        "response" => Event::Response {
            content: text(first(p, &["content", "message"])),
        },
        "workspace_artifact" => {
            let mut artifact = as_map(first(p, &["artifact"]));
            for key in [
                "path",
                "name",
                "mime_type",
                "mimeType",
                "size_bytes",
                "sizeBytes",
            ] {
                if let Some(value) = p.get(key).filter(|value| !value.is_null()) {
                    artifact.entry(key).or_insert_with(|| value.clone());
                }
            }
            Event::WorkspaceArtifact {
                tool_call_id: text(first(p, &["tool_call_id", "toolCallId"])),
                tool_name: text(first(p, &["tool_name", "toolName"])),
                path: text(first(p, &["path"]).or_else(|| artifact.get("path"))),
                artifact,
            }
        }
        "tool_reload" => Event::ToolReload {
            tools: text_list(first(p, &["tools"])),
            ttl: text(first(p, &["ttl"])),
            ttl_seconds: opt_int(first(p, &["ttl_seconds", "ttlSeconds"])),
            source: text(first(p, &["source"])),
            skill_name: opt_text(first(p, &["skill_name", "skillName"])),
            reason: text(first(p, &["reason"])),
        },
        "dispatched" => {
            let dispatched_to = as_map(first(p, &["dispatched_to", "dispatchedTo"]));
            Event::Dispatched {
                target_thread_id: text(
                    first(p, &["target_thread_id", "targetThreadId"])
                        .or_else(|| first(&dispatched_to, &["thread_id", "threadId"])),
                ),
                title: text(first(p, &["title"]).or_else(|| first(&dispatched_to, &["title"]))),
                original_thread_id: text(first(p, &["original_thread_id", "originalThreadId"])),
                matched_ref: text(first(p, &["matched_ref", "matchedRef"])),
                dispatched_to,
            }
        }
        "queued" => Event::Queued {
            message: text(first(p, &["content", "message"])),
            holder: text(first(p, &["holder"])),
            held_seconds: opt_float(first(p, &["held_seconds", "heldSeconds"])),
        },
        "compacting" => Event::Compacting {
            message: text(first(p, &["message", "content"])),
        },
        "compacted" | "compact_result" => {
            let result = as_map(first(p, &["result"]));
            let source = if result.is_empty() { p } else { &result };
            Event::Compacted {
                summary: text(first(source, &["summary"])),
                messages_removed: opt_int(first(source, &["messages_removed", "messagesRemoved"]))
                    .unwrap_or(0),
                auto_resumed: boolean(first(source, &["auto_resumed", "autoResumed"]), false),
            }
        }
        "context_attached" => Event::ContextAttached {
            summary: text(first(p, &["summary", "content"])),
        },
        "iteration_limit" => Event::IterationLimit {
            content: text(first(p, &["content", "message"])),
            scope: text(first(p, &["scope"])),
            reason: text(first(p, &["reason"])),
            max_iterations: opt_int(first(p, &["max_iterations", "maxIterations"])),
            tool_call_count: opt_int(first(p, &["tool_call_count", "toolCallCount"])),
            agent_name: text(first(p, &["agent_name", "agentName"])),
            repeated_tool_name: text(first(p, &["repeated_tool_name", "repeatedToolName"])),
            repeated_count: opt_int(first(p, &["repeated_count", "repeatedCount"])),
        },
        "turn_rewound" => Event::TurnRewound {
            content: text(first(p, &["content", "message"])),
            prompt: text(first(p, &["prompt"])),
            to_message_id: text(first(p, &["to_message_id", "toMessageId"])),
            reason: text(first(p, &["reason"])),
            removed: opt_int(first(p, &["removed"])),
            model: text(first(p, &["model", "model_name", "modelName"])),
            autonomous: boolean(first(p, &["autonomous"]), false),
        },
        "task_started" => Event::TaskStarted {
            task_id: text(first(p, &["task_id", "taskId"])),
            prompt: text(first(p, &["prompt", "message", "content"])),
            todo_id: text(first(p, &["todo_id", "todoId"])),
            source: text(first(p, &["source"])),
        },
        "task_completed" => Event::TaskCompleted {
            task_id: text(first(p, &["task_id", "taskId"])),
            content: text(first(p, &["content", "message"])),
            todo_id: text(first(p, &["todo_id", "todoId"])),
            error: boolean(first(p, &["error"]), false),
            error_message: text(first(p, &["error_message", "errorMessage"])),
        },
        "provider_fallback" => Event::ProviderFallback {
            from_model: text(first(p, &["from_model", "fromModel"])),
            to_model: text(first(p, &["to_model", "toModel"])),
            hold_seconds: opt_int(first(p, &["hold_seconds", "holdSeconds"])),
            permanent: boolean(first(p, &["permanent"]), false),
            reason: text(first(p, &["reason"])),
            http_status: opt_int(first(p, &["http_status", "httpStatus"])),
            rewound: boolean(first(p, &["rewound"]), false),
        },
        "fallback_hold_reclaimed" => Event::FallbackHoldReclaimed {
            outcome: text(first(p, &["outcome"])),
            from_model: text(first(p, &["from_model", "fromModel"])),
            to_model: text(first(p, &["to_model", "toModel"])),
            expires_at: text(first(p, &["expires_at", "expiresAt"])),
            permanent: boolean(first(p, &["permanent"]), false),
        },
        "provider_retry" => Event::ProviderRetry {
            model: text(first(p, &["model"])),
            attempt: opt_int(first(p, &["attempt"])),
            max_retries: opt_int(first(p, &["max_retries", "maxRetries"])),
            reason: text(first(p, &["reason"])),
        },
        "error" => Event::Error {
            content: text_or(first(p, &["content", "message", "error"]), "Unknown error"),
            code: text(first(p, &["code"])),
            details: as_map(first(p, &["details"])),
        },
        "done" => Event::Done {
            context_stats: as_map(first(p, &["context_stats", "contextStats"])),
            model: text(first(p, &["model"])),
            title: text(first(p, &["title"])),
            status: text(first(p, &["status"])),
            tool_call_count: opt_int(first(p, &["tool_call_count", "toolCallCount"])),
            dispatched_to: as_map(first(p, &["dispatched_to", "dispatchedTo"])),
        },
        "prompt_queued" | "prompt_injected" | "prompt_absorbed" | "turn_halted"
        | "fanout_dropped" => Event::PromptQueue {
            kind: match event_type {
                "prompt_queued" => QueueKind::PromptQueued,
                "prompt_injected" => QueueKind::PromptInjected,
                "prompt_absorbed" => QueueKind::PromptAbsorbed,
                "turn_halted" => QueueKind::TurnHalted,
                _ => QueueKind::FanoutDropped,
            },
            prompts: match first(p, &["prompts"]) {
                Some(Value::Array(items)) => items
                    .iter()
                    .filter_map(|item| item.as_object().cloned())
                    .collect(),
                _ => Vec::new(),
            },
            prompt_id: text(first(p, &["prompt_id"])),
            prompt_ids: text_list(first(p, &["prompt_ids"])),
            queue_thread_id: text(first(p, &["queue_thread_id"])),
            position: opt_int(first(p, &["position"])),
        },
        "hook_approval"
        | "hook_approval_resolved"
        | "fallback_prompt"
        | "fallback_prompt_resolved"
        | "cli_config" => Event::Interactive {
            kind: match event_type {
                "hook_approval" => InteractiveKind::HookApproval,
                "hook_approval_resolved" => InteractiveKind::HookApprovalResolved,
                "fallback_prompt" => InteractiveKind::FallbackPrompt,
                "fallback_prompt_resolved" => InteractiveKind::FallbackPromptResolved,
                _ => InteractiveKind::CliConfig,
            },
            payload: p.clone(),
        },
        "turn_started" => Event::TurnStarted {
            turn_id: p
                .get("turn_id")
                .and_then(Value::as_str)
                .filter(|id| !id.is_empty())
                .map(str::to_owned),
        },
        "turn_attach" => Event::TurnAttach {
            turn_id: p
                .get("turn_id")
                .and_then(Value::as_str)
                .filter(|id| !id.is_empty())
                .map(str::to_owned),
            payload: p.clone(),
        },
        "turn_replay_gap" => Event::TurnReplayGap {
            turn_id: p.get("turn_id").and_then(Value::as_str).map(str::to_owned),
        },
        known if SILENT_TYPES.contains(&known) || NOTICE_TYPES.contains(&known) => Event::Notice {
            source_type: known.to_owned(),
            content: notice_text(known, p),
            dedupe_key: notice_dedupe_key(known, p),
        },
        unknown => Event::Diagnostic {
            source_type: if unknown.is_empty() {
                "unknown"
            } else {
                unknown
            }
            .to_owned(),
            message: if unknown.is_empty() {
                "Malformed stream event: missing type.".to_owned()
            } else {
                format!("Unknown stream event type: {unknown}")
            },
            payload: p.clone(),
        },
    }
}

/// The one line a notice-style event shows ("" for none), word for word
/// the Python client's `_stream_notice_text`.
fn notice_text(event_type: &str, p: &JsonMap) -> String {
    let field = |keys: &[&str]| pytext::strip(&text(first(p, keys))).to_owned();
    let model = non_empty(field(&["model"]), "the model");
    match event_type {
        "output_truncated" => {
            let tokens = opt_int(first(p, &["output_tokens"])).filter(|n| *n != 0);
            if boolean(first(p, &["produced_output"]), true) {
                let size = tokens.map(|n| format!("{n} tokens, ")).unwrap_or_default();
                format!(
                    "Reply cut off at the output limit ({size}{model}). Say \"continue\" to pick it up."
                )
            } else {
                let spent = tokens.map(|n| format!(" ({n} tokens)")).unwrap_or_default();
                format!("{model} used its whole output limit thinking and wrote no reply{spent}.")
            }
        }
        "image_input_unsupported" => format!(
            "{model} cannot read images or PDFs: the attachment was dropped and the turn retried without it."
        ),
        "thinking_display_unsupported" => non_empty(
            field(&["content"]),
            &format!(
                "Updates are not supported for {model}, continuing in summarized reasoning mode."
            ),
        ),
        "hook_activity" => {
            let name = non_empty(field(&["name"]), "hook");
            let tool = field(&["tool_name"]);
            let status = field(&["status"]);
            let detail = field(&["detail"]);
            let what = if !status.is_empty() && status != "ok" {
                if detail.is_empty() {
                    status
                } else {
                    format!("{status}: {detail}")
                }
            } else if !detail.is_empty() {
                detail
            } else {
                non_empty(field(&["event"]), "ran")
            };
            let tool = if tool.is_empty() {
                String::new()
            } else {
                format!(" ({tool})")
            };
            format!("Hook {name}{tool}: {what}")
        }
        "auth_prompt" | "auth_prompt_resolved" | "auth_prompt_cancelled" => {
            let name = non_empty(
                non_empty(
                    field(&["display_name", "provider"]),
                    &field(&["request_code"]),
                ),
                "the credential",
            );
            let code = field(&["request_code"]);
            match event_type {
                "auth_prompt" => {
                    let command = field(&["command_line"]);
                    let link = field(&["connect_url", "verification_uri", "auth_url"]);
                    let how = if !command.is_empty() {
                        format!(" Reply with: {command}")
                    } else if !link.is_empty() {
                        format!(" Sign in at {link}")
                    } else {
                        " Finish it in the desktop app.".to_owned()
                    };
                    let deny = if code.is_empty() {
                        String::new()
                    } else {
                        format!(" (or /auth deny {code} to decline)")
                    };
                    format!("Credential needed: {name}.{how}{deny}")
                }
                "auth_prompt_resolved" => {
                    if field(&["via"]) == "command" {
                        return String::new();
                    }
                    let status = field(&["status"]);
                    if ["", "ok", "active", "fulfilled", "verified"].contains(&status.as_str()) {
                        format!("Credential saved: {name}.")
                    } else {
                        format!("Credential request for {name}: {status}.")
                    }
                }
                _ => {
                    let reason = field(&["reason"]);
                    match reason.as_str() {
                        "cancelled" | "user_exited" | "user_message" => String::new(),
                        "link_expired" => {
                            let again = if code.is_empty() {
                                String::new()
                            } else {
                                format!(" Run /auth show {code} for a new one.")
                            };
                            format!("Sign-in link for {name} expired.{again}")
                        }
                        "sign_in_failed" => {
                            format!("Sign-in for {name} failed; the request is still open.")
                        }
                        _ => format!(
                            "Credential request for {name} {}.",
                            non_empty(reason, "closed")
                        ),
                    }
                }
            }
        }
        "ui_prompt" => "The agent opened an interactive form this terminal cannot show; \
                        answer it in the desktop app (the turn waits until it times out)."
            .to_owned(),
        "workflow_approval" | "workflow_approval_resolved" | "workflow_run_finished" => {
            let workflow = non_empty(field(&["workflow_id"]), "workflow");
            match event_type {
                "workflow_approval" => {
                    let prompt = field(&["prompt"]);
                    let ask = if prompt.is_empty() {
                        String::new()
                    } else {
                        format!(": {prompt}")
                    };
                    format!(
                        "Workflow {workflow} is waiting for your approval{ask}. \
                         Approve or decline it in the desktop app."
                    )
                }
                "workflow_approval_resolved" => {
                    let verdict = if boolean(first(p, &["approved"]), false) {
                        "approved"
                    } else {
                        "declined"
                    };
                    format!("Workflow {workflow} {verdict}.")
                }
                _ => {
                    let status = field(&["status"]);
                    if ["", "ok", "completed", "succeeded"].contains(&status.as_str()) {
                        return String::new();
                    }
                    let run_id = field(&["run_id"]);
                    let run = if run_id.is_empty() {
                        String::new()
                    } else {
                        format!(" (run {run_id})")
                    };
                    format!("Workflow {workflow} finished: {status}{run}.")
                }
            }
        }
        _ => String::new(),
    }
}

/// The key under which an announcement that can arrive twice is shown once.
fn notice_dedupe_key(event_type: &str, p: &JsonMap) -> String {
    if event_type.starts_with("auth_prompt") {
        let prompt_id = text(first(p, &["prompt_id"]));
        let announce = text(first(p, &["announce_id", "event_id"]));
        return if prompt_id.is_empty() {
            String::new()
        } else {
            format!("{event_type}:{prompt_id}:{announce}")
        };
    }
    let key = match event_type {
        "ui_prompt" | "workflow_approval" | "workflow_approval_resolved" => {
            text(first(p, &["prompt_id", "record_id"]))
        }
        "workflow_run_finished" => text(first(p, &["run_id"])),
        _ => return String::new(),
    };
    if key.is_empty() {
        key
    } else {
        format!("{event_type}:{key}")
    }
}

// Coercions, all total: the port of events.py's `_first`, `_text` and kin.

/// The first of `keys` present with a non-null value.
pub(crate) fn first<'a>(payload: &'a JsonMap, keys: &[&str]) -> Option<&'a Value> {
    keys.iter()
        .find_map(|key| payload.get(*key).filter(|value| !value.is_null()))
}

fn text_or(value: Option<&Value>, default: &str) -> String {
    if value.is_none() {
        default.to_owned()
    } else {
        text(value)
    }
}

pub(crate) fn opt_text(value: Option<&Value>) -> Option<String> {
    Some(text(value)).filter(|text| !text.is_empty())
}

/// An integer, from an integer, an integral float or a numeric string;
/// booleans and everything else are no integer.
pub(crate) fn opt_int(value: Option<&Value>) -> Option<i64> {
    match value? {
        Value::Number(number) => number.as_i64().or_else(|| {
            number
                .as_f64()
                .filter(|float| float.fract() == 0.0 && float.abs() < 9.2e18)
                .map(|float| float as i64)
        }),
        Value::String(text) => pytext::strip(text).parse().ok(),
        _ => None,
    }
}

fn opt_float(value: Option<&Value>) -> Option<f64> {
    match value? {
        Value::Number(number) => number.as_f64(),
        Value::String(text) => pytext::strip(text)
            .parse::<f64>()
            .ok()
            .filter(|float| float.is_finite()),
        _ => None,
    }
}

/// Python's truthiness, with the strings "1", "true", "yes", "on" true.
pub(crate) fn boolean(value: Option<&Value>, default: bool) -> bool {
    match value {
        None | Some(Value::Null) => default,
        Some(Value::Bool(flag)) => *flag,
        Some(Value::String(text)) => {
            ["1", "true", "yes", "on"].contains(&pytext::strip(text).to_lowercase().as_str())
        }
        Some(Value::Number(number)) => number.as_f64().is_some_and(|float| float != 0.0),
        Some(Value::Array(items)) => !items.is_empty(),
        Some(Value::Object(map)) => !map.is_empty(),
    }
}

pub(crate) fn as_map(value: Option<&Value>) -> JsonMap {
    value
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default()
}

/// A list of texts: a string is one item, an object yields its keys (it
/// iterates as its keys in Python), anything else none.
fn text_list(value: Option<&Value>) -> Vec<String> {
    match value {
        Some(Value::String(text)) => vec![text.clone()],
        Some(Value::Array(items)) => items.iter().map(|item| text(Some(item))).collect(),
        Some(Value::Object(map)) => map.keys().cloned().collect(),
        _ => Vec::new(),
    }
}

fn non_empty(text: String, default: &str) -> String {
    if text.is_empty() {
        default.to_owned()
    } else {
        text
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn event(payload: &str) -> Event {
        parse(payload, Some("thread-1")).expect("a payload").event
    }

    #[test]
    fn aliases_defaults_and_coercions_follow_events_py() {
        assert_eq!(
            event(
                r#"{"type": "tool_result", "tool_call_id": "a", "tool_name": "bash", "content": 5, "duration_ms": 94.9}"#
            ),
            Event::ToolResult {
                id: "a".into(),
                name: "bash".into(),
                result: Value::from(5),
                status: "success".into(),
                duration_ms: Some(94),
            }
        );
        assert_eq!(
            event(r#"{"type": "error", "code": 7}"#),
            Event::Error {
                content: "Unknown error".into(),
                code: "7".into(),
                details: JsonMap::new()
            }
        );
        assert_eq!(
            event(r#"{"type": "queued", "message": "wait", "held_seconds": "2"}"#),
            Event::Queued {
                message: "wait".into(),
                holder: String::new(),
                held_seconds: Some(2.0)
            }
        );
        assert_eq!(
            event(r#"{"type": "thinking", "content": "x", "update": "yes"}"#),
            Event::Thinking {
                content: "x".into(),
                update: true
            }
        );
        assert_eq!(
            event(
                r#"{"type": "compact_result", "result": {"summary": "s", "messages_removed": "3", "auto_resumed": 1}}"#
            ),
            Event::Compacted {
                summary: "s".into(),
                messages_removed: 3,
                auto_resumed: true
            }
        );
    }

    #[test]
    fn a_receipt_names_the_queue_that_holds_the_request_and_its_place() {
        assert_eq!(
            event(
                r#"{"type": "prompt_queued", "prompt_id": "p1", "queue_thread_id": "thread-2", "position": 3, "holder": "user"}"#
            ),
            Event::PromptQueue {
                kind: QueueKind::PromptQueued,
                prompts: Vec::new(),
                prompt_id: "p1".into(),
                prompt_ids: Vec::new(),
                queue_thread_id: "thread-2".into(),
                position: Some(3),
            }
        );
        // An older backend names neither.
        assert!(matches!(
            event(r#"{"type": "prompt_queued", "prompt_id": "p1"}"#),
            Event::PromptQueue { ref queue_thread_id, position: None, .. } if queue_thread_id.is_empty()
        ));
    }

    #[test]
    fn thread_id_falls_back_to_the_default_and_the_envelope_is_unwrapped() {
        let parsed =
            parse(r#"{"type": "response", "content": "a"}"#, Some("req")).expect("payload");
        assert_eq!(parsed.thread_id.as_deref(), Some("req"));
        let parsed =
            parse(r#"{"type": "response", "thread_id": "t3"}"#, Some("req")).expect("payload");
        assert_eq!(
            parsed.thread_id.as_deref(),
            Some("t3"),
            "the payload's own thread wins"
        );
        let parsed = parse(
            r#"{"type": "response", "threadId": "t2", "data": {"content": "b"}}"#,
            None,
        )
        .expect("payload");
        assert_eq!(parsed.thread_id.as_deref(), Some("t2"));
        assert_eq!(
            parsed.event,
            Event::Response {
                content: "b".into()
            }
        );
    }

    #[test]
    fn non_json_and_null_are_dropped_and_other_values_are_malformed() {
        assert_eq!(parse("not json", None), None);
        assert_eq!(parse("null", None), None);
        let parsed = parse("[1, 2]", Some("t")).expect("payload");
        assert_eq!(parsed.thread_id, None);
        assert!(
            matches!(parsed.event, Event::Diagnostic { ref source_type, .. } if source_type == "malformed")
        );
    }

    fn nested(levels: usize) -> String {
        let extra = format!("{}1{}", "[".repeat(levels), "]".repeat(levels));
        format!(
            r#"{{"type": "tool_result", "id": "a", "name": "bash", "result": "ok", "extra": {extra}}}"#
        )
    }

    #[test]
    fn a_payload_too_deep_to_read_leaves_a_diagnostic() {
        // The payload object is one level of the 127 read.
        assert!(matches!(
            parse(&nested(126), Some("t")).map(|parsed| parsed.event),
            Some(Event::ToolResult { .. })
        ));
        assert!(matches!(
            parse(&nested(127), Some("t")).map(|parsed| parsed.event),
            Some(Event::Diagnostic { .. })
        ));
        let deep = nested(200);
        let Some(Parsed {
            event:
                Event::Diagnostic {
                    source_type,
                    message,
                    payload,
                },
            ..
        }) = parse(&deep, Some("t"))
        else {
            panic!("a diagnostic")
        };
        assert_eq!(source_type, "malformed");
        assert!(message.contains("nested too deeply"), "{message}");
        assert_eq!(payload["length"], deep.len());
        // Brackets inside strings are not nesting. The parser stops at the
        // depth before it can tell valid from broken, so a deep run of
        // brackets that is not JSON leaves the diagnostic too; shallow text
        // that is not JSON still leaves no trace.
        let quoted = format!(
            r#"{{"type": "response", "content": "{}"}}"#,
            "[".repeat(300)
        );
        assert!(matches!(
            parse(&quoted, Some("t")).map(|parsed| parsed.event),
            Some(Event::Response { .. })
        ));
        assert!(matches!(
            parse(&"[".repeat(300), Some("t")).map(|parsed| parsed.event),
            Some(Event::Diagnostic { .. })
        ));
        assert_eq!(parse("[[1]", Some("t")), None);
        // A non-finite number does not hide the depth.
        let both = nested(200).replace("\"ok\"", "NaN");
        assert!(matches!(
            parse(&both, Some("t")).map(|parsed| parsed.event),
            Some(Event::Diagnostic { .. })
        ));
    }

    #[test]
    fn non_finite_numbers_from_python_read_as_null() {
        // What `json.dumps` writes for float("nan") and float("inf").
        let parsed = parse(
            r#"{"type": "done", "model": "m", "status": "complete", "seq": 9,
                "context_stats": {"cost": NaN, "rate": Infinity, "low": [-Infinity], "input_tokens": 3}}"#,
            Some("t"),
        )
        .expect("the done is not dropped");
        assert_eq!(parsed.seq, Some(9));
        let Event::Done {
            context_stats,
            model,
            ..
        } = parsed.event
        else {
            panic!("a done")
        };
        assert_eq!(model, "m");
        assert_eq!(
            Value::Object(context_stats),
            serde_json::json!({"cost": null, "rate": null, "low": [null], "input_tokens": 3})
        );
        // The same tokens inside strings, escapes included, are text.
        let parsed = parse(
            r#"{"type": "done", "title": "NaN \"Infinity\" -Infinity \\", "context_stats": {"cost": NaN}}"#,
            None,
        )
        .expect("payload");
        let Event::Done { title, .. } = parsed.event else {
            panic!("a done")
        };
        assert_eq!(title, r#"NaN "Infinity" -Infinity \"#);
        // Valid JSON is never rewritten, and broken JSON stays dropped.
        assert_eq!(
            event(r#"{"type": "response", "content": "NaN"}"#),
            Event::Response {
                content: "NaN".into()
            }
        );
        assert_eq!(parse(r#"{"type": "done", "cost": NaN"#, None), None);
        assert_eq!(parse(r#"{"type": "done", "cost": NaNa}"#, None), None);
    }

    #[test]
    fn notice_events_carry_python_text_and_dedupe_keys() {
        assert_eq!(
            event(r#"{"type": "output_truncated", "output_tokens": 800, "model": "m"}"#),
            Event::Notice {
                source_type: "output_truncated".into(),
                content: "Reply cut off at the output limit (800 tokens, m). Say \"continue\" to pick it up.".into(),
                dedupe_key: String::new(),
            }
        );
        assert_eq!(
            event(r#"{"type": "auth_prompt", "provider": "gh", "request_code": "C1", "prompt_id": "p", "event_id": "e"}"#),
            Event::Notice {
                source_type: "auth_prompt".into(),
                content: "Credential needed: gh. Finish it in the desktop app. (or /auth deny C1 to decline)".into(),
                dedupe_key: "auth_prompt:p:e".into(),
            }
        );
        assert_eq!(
            event(r#"{"type": "turn_resumed"}"#),
            Event::Notice {
                source_type: "turn_resumed".into(),
                content: String::new(),
                dedupe_key: String::new()
            }
        );
    }
}
