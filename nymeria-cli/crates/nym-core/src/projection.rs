//! The conformance projection (`conformance/cli/README.md`, version 1):
//! the shape both terminal clients must agree on after every event of a
//! corpus stream, and its digest.
//!
//! This module maps [`Session`] onto the shape `conformance/cli/tools/
//! projection.py` builds from the Python client's state. Where the two
//! models differ on purpose, a named filter below says what is left out and
//! why; nothing else is adjusted.

use std::borrow::Cow;

use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use crate::pyjson;
use crate::state::{
    AssistantMessage, ERROR_SEPARATOR, Entry, MessageStatus, Notice, NoticeKind, Outcome, Phase,
    Session, Step, ToolStatus, TurnStatus, UPDATE_LABEL, joins,
};

/// The projection version this module implements (`PROJECTION_VERSION`).
pub const PROJECTION_VERSION: u64 = 1;

/// Hex characters of the SHA-256 a digest keeps.
const DIGEST_HEX_CHARS: usize = 16;

/// The session projected onto the corpus shape.
#[must_use]
pub fn project(session: &Session) -> Value {
    let mut refs: Vec<String> = Vec::new();
    let entries: Vec<&Entry> = python_working_set(session)
        .iter()
        .filter(|entry| python_models(entry))
        .collect();
    let transcript: Vec<Value> = python_replies(&entries)
        .iter()
        .map(|entry| entry_value(entry, &mut refs))
        .collect();
    let turn = &session.turn;
    let usage = &session.usage;
    json!({
        "thread_id": session.thread_id,
        "turn": {
            "status": turn_status(turn.status),
            "outcome": outcome(turn.outcome),
            "tool_call_count": turn.tool_call_count,
            "queued": turn.queue.is_some(),
            "queue": turn.queue.as_ref().map(|queue| json!({
                "message": queue.message,
                "holder": queue.holder,
                "held_seconds": queue.held_seconds,
            })),
            "queued_request_ids": turn.queued_request_ids,
            "compacting": turn.compacting,
        },
        "transcript": transcript,
        "errors": session.errors.iter().map(|error| json!({"code": error.code, "text": error.text})).collect::<Vec<_>>(),
        "diagnostics": session
            .diagnostics
            .iter()
            .map(|diagnostic| json!({"source_type": diagnostic.source_type, "message": diagnostic.message}))
            .collect::<Vec<_>>(),
        "context_stats": session.context_stats,
        "model": session.model,
        "session_usage": {
            "input": usage.input,
            "output": usage.output,
            "turns": usage.turns,
            "per_model": usage
                .per_model
                .iter()
                .map(|(model, input, output)| (model.clone(), json!([input, output])))
                .collect::<Map<String, Value>>(),
        },
        "last_compaction": session.last_compaction.as_ref().map(|compaction| json!({
            "summary": compaction.summary,
            "messages_removed": compaction.messages_removed,
            "auto_resumed": compaction.auto_resumed,
        })),
        "context_attached": session.context_attached,
        "artifacts": session
            .artifacts
            .iter()
            .map(|artifact| json!({
                "path": artifact.path,
                "name": artifact.name,
                "mime_type": artifact.mime_type,
                "size_bytes": artifact.size_bytes,
            }))
            .collect::<Vec<_>>(),
    })
}

/// The digest input: keys sorted, no whitespace, UTF-8 (`canonical_bytes`).
#[must_use]
pub fn canonical_bytes(value: &Value) -> Vec<u8> {
    pyjson::canonical(value).into_bytes()
}

/// The first 16 hex characters of the SHA-256 of [`canonical_bytes`].
#[must_use]
pub fn digest(value: &Value) -> String {
    let hash = Sha256::digest(canonical_bytes(value));
    let mut hex = String::with_capacity(DIGEST_HEX_CHARS);
    for byte in hash.iter().take(DIGEST_HEX_CHARS / 2) {
        hex.push_str(&format!("{byte:02x}"));
    }
    hex
}

/// Filter D14: the Python client discards the transcript before a
/// compaction notice, this one keeps it (deviation D14). The projection
/// shows the working set both clients share, from the last notice on.
fn python_working_set(session: &Session) -> &[Entry] {
    session.segment()
}

/// Filter: the turn summary and a command exchange are things the Python
/// client prints (the summary line at the end of a turn, a command's output
/// above the prompt) without keeping them in its state, so the projection
/// cannot hold them.
fn python_models(entry: &Entry) -> bool {
    !matches!(entry, Entry::TurnSummary(_) | Entry::Command(_))
}

/// Filter D66: a reply a notice came in the middle of is held here in two
/// parts, the notice between them; the Python client keeps one message and
/// the notice after it. The projection joins each part that `continues` a
/// reply onto the part above.
fn python_replies<'a>(entries: &[&'a Entry]) -> Vec<Cow<'a, Entry>> {
    let mut out: Vec<Cow<'a, Entry>> = Vec::with_capacity(entries.len());
    for entry in entries {
        if let Entry::Assistant(part) = entry
            && part.continues
            && let Some(Entry::Assistant(reply)) = out
                .iter_mut()
                .rfind(|entry| matches!(entry.as_ref(), Entry::Assistant(_)))
                .map(Cow::to_mut)
        {
            reply.join(part);
            continue;
        }
        out.push(Cow::Borrowed(entry));
    }
    out
}

fn entry_value(entry: &Entry, refs: &mut Vec<String>) -> Value {
    match entry {
        Entry::User(user) => json!({
            "kind": "user",
            "text": user.text,
            "attachments": user.attachments.len(),
            "context_summary": user.context_summary,
        }),
        Entry::Assistant(message) => assistant_value(message, refs),
        Entry::Notice(notice) => notice_value(notice),
        Entry::TurnSummary(_) | Entry::Command(_) => Value::Null,
    }
}

fn assistant_value(message: &AssistantMessage, refs: &mut Vec<String>) -> Value {
    let streaming = message.status == MessageStatus::Streaming;
    json!({
        "kind": "assistant",
        "status": message_status(message.status),
        "activity": streaming.then(|| json!({
            "phase": phase(message.phase),
            "reasoning_call": message.reasoning_call,
        })),
        "steps": steps_value(message, refs),
        "dispatch": message.dispatch.as_ref().map(|dispatch| json!({
            "content": dispatch.label(),
            "thread_id": dispatch.thread_id,
            "title": dispatch.title,
            "original_thread_id": dispatch.original_thread_id,
            "matched_ref": dispatch.matched_ref,
        })),
        "tool_reload": message.tool_reload.as_ref().map(|reload| json!({
            "tools": reload.tools,
            "ttl": reload.ttl,
            "ttl_seconds": reload.ttl_seconds,
            "source": reload.source,
            "skill_name": reload.skill_name,
            "reason": reload.reason,
        })),
    })
}

/// Steps as the Python client holds them: an error is text appended to the
/// reply (after [`ERROR_SEPARATOR`]), a progress update a response step
/// that opens with its label.
fn steps_value(message: &AssistantMessage, refs: &mut Vec<String>) -> Vec<Value> {
    let mut out: Vec<Value> = Vec::new();
    let mut previous: Option<&Step> = None;
    for (index, step) in message.steps.iter().enumerate() {
        // An error joins the reply text before it, and reply text after an
        // error joins that, as the Python client appends both to one step,
        // unless the two met only when a repeated call id removed the step
        // between them.
        let joined = previous
            .filter(|previous| joins(previous, step) && !message.separate_blocks.contains(&index))
            .and_then(|_| match step {
                Step::Error(text) => Some(format!("{ERROR_SEPARATOR}{text}")),
                Step::Text(text) => Some(text.clone()),
                _ => None,
            });
        previous = Some(step);
        if let Some(joined) = joined
            && let Some(Value::String(text)) = out.last_mut().and_then(|last| last.get_mut("text"))
        {
            text.push_str(&joined);
            continue;
        }
        out.push(match step {
            Step::Text(text) => json!({"kind": "response", "text": text, "update": false}),
            Step::Error(text) => json!({"kind": "response", "text": format!("{ERROR_SEPARATOR}{text}"), "update": false}),
            Step::Thinking(text) => json!({"kind": "thinking", "text": text}),
            Step::Update(text) => json!({"kind": "response", "text": format!("{UPDATE_LABEL}{text}"), "update": true}),
            Step::Tool(tool) => {
                let index = match refs.iter().position(|id| *id == tool.id) {
                    Some(index) => index,
                    None => {
                        refs.push(tool.id.clone());
                        refs.len() - 1
                    }
                };
                json!({
                    "kind": "tool",
                    "ref": index + 1,
                    "name": tool.name,
                    "status": tool_status(tool.status),
                    "args": tool.args,
                    "result": tool.result,
                    "duration_ms": tool.duration_ms,
                    "artifacts": tool.artifacts.iter().map(|artifact| artifact.path.as_str()).collect::<Vec<_>>(),
                })
            }
        });
    }
    out
}

fn notice_value(notice: &Notice) -> Value {
    let details = match &notice.kind {
        NoticeKind::Compaction(compaction) => json!({
            "summary": compaction.summary,
            "messages_removed": compaction.messages_removed,
            "auto_resumed": compaction.auto_resumed,
        }),
        _ => Value::Object(notice.details.clone()),
    };
    json!({
        "kind": "system",
        "notice": notice_kind(&notice.kind),
        "text": notice.text,
        "dedupe_key": notice.dedupe_key,
        "details": details,
    })
}

fn notice_kind(kind: &NoticeKind) -> &'static str {
    match kind {
        NoticeKind::Compaction(_) => "compaction_notice",
        NoticeKind::IterationLimit => "iteration_limit",
        NoticeKind::TurnRewound => "turn_rewound",
        NoticeKind::TurnStopped => "turn_stopped",
        NoticeKind::ToolReload => "tool_reload",
        NoticeKind::Autonomous => "autonomous",
        NoticeKind::ProviderStatus => "provider_status",
        NoticeKind::QueuedInput => "queued_input",
        NoticeKind::System => "diagnostic",
    }
}

fn turn_status(status: TurnStatus) -> &'static str {
    match status {
        TurnStatus::Idle => "idle",
        TurnStatus::Submitting => "submitting",
        TurnStatus::Queued => "queued",
        TurnStatus::Streaming => "streaming",
        TurnStatus::Cancelling => "cancelling",
        TurnStatus::Complete => "complete",
        TurnStatus::Error => "error",
    }
}

fn outcome(outcome: Outcome) -> &'static str {
    match outcome {
        Outcome::None => "",
        Outcome::Complete => "complete",
        Outcome::Cancelled => "cancelled",
        Outcome::Error => "error",
    }
}

fn message_status(status: MessageStatus) -> &'static str {
    match status {
        MessageStatus::Streaming => "streaming",
        MessageStatus::Complete => "complete",
        MessageStatus::Error => "error",
    }
}

fn phase(phase: Phase) -> &'static str {
    match phase {
        Phase::Processing => "processing",
        Phase::Thinking => "thinking",
        Phase::Typing => "typing",
        Phase::Formulating => "formulating",
        Phase::Waiting => "waiting",
        Phase::ProcessingResults => "processing_results",
    }
}

fn tool_status(status: ToolStatus) -> &'static str {
    match status {
        ToolStatus::Pending => "pending",
        ToolStatus::Running => "running",
        ToolStatus::Success => "success",
        ToolStatus::Error => "error",
        ToolStatus::Cancelled => "cancelled",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn digest_is_the_python_one() {
        // python3 -c 'import hashlib,json;v={"b":[1,2.5,None],"a":"é\n"};
        //   print(hashlib.sha256(json.dumps(v,sort_keys=True,separators=(",",":"),
        //   ensure_ascii=False).encode()).hexdigest()[:16])'
        let value = json!({"b": [1, 2.5, null], "a": "é\n"});
        assert_eq!(
            pyjson::canonical(&value),
            "{\"a\":\"é\\n\",\"b\":[1,2.5,null]}"
        );
        assert_eq!(digest(&value), "040cd3949302af5d");
    }
}
