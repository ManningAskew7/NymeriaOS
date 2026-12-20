//! Payloads shaped as the server sends them, for tests that script the
//! mock backend: the account feed's events, a thread's status and history,
//! and the attach stream's first frame. The shapes are the dev stack's
//! (recorded under `conformance/cli/watch/`): feed events are flat, a
//! mirrored turn event carries its `task_id` and buffer `seq`, a history
//! entry's `id` is positional and only a user entry carries `message_id`.
//!
//! Each builder returns a [`Value`]: change a field before sending it with
//! `value["field"] = ...`, send it with `to_string()`.

use serde_json::{Value, json};

/// `task_started` for a scheduled task (the ticker's: no `source`, no turn
/// id; `task_id` is the TODO's id).
#[must_use]
pub fn task_started(thread_id: &str, task_id: &str, prompt: &str) -> Value {
    json!({"type": "task_started", "thread_id": thread_id, "task_id": task_id,
        "prompt": prompt, "todo_id": task_id})
}

/// `message_added` for another device's message on the thread.
#[must_use]
pub fn message_added(thread_id: &str, content: &str) -> Value {
    json!({"type": "message_added", "thread_id": thread_id, "task_id": "",
        "role": "user", "content": content})
}

/// A task's turn event as the feed mirrors it: `event` (a stream payload
/// such as `{"type": "response", "content": "..."}`) with the thread, the
/// task and its buffer `seq`.
#[must_use]
pub fn mirrored(thread_id: &str, task_id: &str, seq: u64, mut event: Value) -> Value {
    event["thread_id"] = Value::from(thread_id);
    event["task_id"] = Value::from(task_id);
    event["seq"] = Value::from(seq);
    event
}

/// `task_completed` for a task that succeeded with `content`.
#[must_use]
pub fn task_completed(thread_id: &str, task_id: &str, content: &str) -> Value {
    json!({"type": "task_completed", "thread_id": thread_id, "task_id": task_id,
        "notify": false, "content": content, "todo_id": task_id})
}

/// `hook_approval`: a tool call held for a decision (the fields of the
/// server's `public_entry`, which `GET /hooks/approvals` lists too).
#[must_use]
pub fn hook_approval(thread_id: &str, record_id: &str, tool_name: &str, preview: &str) -> Value {
    json!({"type": "hook_approval", "record_id": record_id, "user_id": "default",
        "thread_id": thread_id, "hook_id": "hook-1", "hook_name": "approve tools",
        "tool_name": tool_name, "tool_call_id": "call-1", "tool_args_preview": preview,
        "prompt": "", "is_autonomous": false,
        "created_at": "2000-01-01T00:00:00+00:00", "expires_at": "2000-01-01T00:05:00+00:00"})
}

/// `hook_approval_resolved` with `outcome` (`approved`, `denied`,
/// `timeout`, `aborted`, `stale`).
#[must_use]
pub fn hook_approval_resolved(
    thread_id: &str,
    record_id: &str,
    tool_name: &str,
    outcome: &str,
) -> Value {
    json!({"type": "hook_approval_resolved", "thread_id": thread_id, "record_id": record_id,
        "tool_call_id": "call-1", "tool_name": tool_name, "outcome": outcome,
        "resolved_by": "default", "note": ""})
}

/// `fallback_prompt`: a model swap waiting for consent, `kind`
/// `transport` or `refusal`, the server's hold presets with 2 h the
/// default.
#[must_use]
pub fn fallback_prompt(thread_id: &str, record_id: &str, kind: &str) -> Value {
    json!({"type": "fallback_prompt", "record_id": record_id, "kind": kind,
        "user_id": "default", "thread_id": thread_id,
        "from_provider": "anthropic", "from_model": "model-a",
        "to_provider": "openrouter", "to_model": "model-b",
        "reason": "overloaded", "http_status": 529, "timeout_seconds": 120,
        "hold_options": [600, 3600, 7200, 28800], "allow_permanent": true,
        "default_hold_seconds": 7200, "is_autonomous": false,
        "created_at": "2000-01-01T00:00:00+00:00", "expires_at": "2000-01-01T00:02:00+00:00"})
}

/// `fallback_prompt_resolved` with `outcome` (`approved`, `declined`,
/// `timeout`, `aborted`, `stale`) and the hold an approval chose.
#[must_use]
pub fn fallback_prompt_resolved(
    thread_id: &str,
    record_id: &str,
    outcome: &str,
    hold_seconds: Option<u64>,
    hold_permanent: bool,
) -> Value {
    json!({"type": "fallback_prompt_resolved", "thread_id": thread_id,
        "record_id": record_id, "kind": "transport", "outcome": outcome,
        "resolved_by": "default", "hold_seconds": hold_seconds,
        "hold_permanent": hold_permanent, "note": ""})
}

/// The status block's `turn`: live, not truncated, answering
/// `user_message_id`, held by `holder_kind` (`user` or `autonomous`, the
/// latter with `source_label`).
#[must_use]
pub fn turn(turn_id: &str, user_message_id: &str, holder_kind: &str, source_label: &str) -> Value {
    let autonomous = holder_kind == "autonomous";
    json!({"turn_id": turn_id, "state": "live", "last_seq": 2, "truncated": false,
        "user_message_id": user_message_id, "holder_kind": holder_kind,
        "source_label": if source_label.is_empty() { Value::Null } else { Value::from(source_label) },
        "user_message_internal": autonomous})
}

/// `GET /threads/{id}/status` with `turn` (see [`turn`]); `processing`
/// follows the turn's `state`.
#[must_use]
pub fn status(thread_id: &str, turn: Option<Value>) -> Value {
    let processing = turn
        .as_ref()
        .is_some_and(|turn| turn.get("state").and_then(Value::as_str) == Some("live"));
    json!({"thread_id": thread_id, "revision": "rev-1", "processing": processing,
        "turn": turn})
}

/// The attach stream's first frame for `turn` (see [`turn`]): the status
/// block's fields after `type` and `thread_id`, and no `seq`.
#[must_use]
pub fn turn_attach(thread_id: &str, turn: &Value) -> Value {
    let mut frame = json!({"type": "turn_attach", "thread_id": thread_id});
    if let (Some(frame), Some(turn)) = (frame.as_object_mut(), turn.as_object()) {
        frame.extend(turn.clone());
    }
    frame
}

/// `GET /threads/{id}/history` with `entries`, each given its positional
/// `id` (`<thread>-<n>`, from 1) in order.
#[must_use]
pub fn history(thread_id: &str, entries: &[Value]) -> Value {
    let messages: Vec<Value> = entries
        .iter()
        .enumerate()
        .map(|(index, entry)| {
            let mut entry = entry.clone();
            entry["id"] = Value::from(format!("{thread_id}-{}", index + 1));
            entry
        })
        .collect();
    json!({"thread_id": thread_id, "messages": messages})
}

/// A user entry of [`history`].
#[must_use]
pub fn user(content: &str, message_id: &str) -> Value {
    json!({"role": "user", "content": content, "message_id": message_id})
}

/// An assistant entry of [`history`]: no `message_id`.
#[must_use]
pub fn assistant(content: &str) -> Value {
    json!({"role": "assistant", "content": content})
}

/// The stub `include_hidden_anchors=true` puts where a hidden user message
/// (an autonomous turn's wakeup) is.
#[must_use]
pub fn hidden(message_id: &str) -> Value {
    json!({"role": "user", "hidden": true, "content": "", "message_id": message_id})
}
