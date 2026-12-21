//! A thread's stored history (`GET /threads/{id}/history`) as the session
//! a resumed client starts from.
//!
//! The entries are the ones the reducer builds when it reduces the same
//! turns live, so a resumed thread renders as it streamed (EB19). The
//! history holds less than the stream did; what it cannot give back is
//! listed in the slice report and on [`session_from_history`].
//!
//! Where the Python client's `history.py` builds something the live path
//! never would, this follows the live path (deviation D50): adjacent steps
//! of one kind merge as streamed deltas do, a queued batch becomes the
//! entries `prompt_injected` adds, a model-fallback note is a provider
//! notice, hidden anchor stubs are skipped, and only a typed compaction
//! entry is a compaction notice.

use serde_json::Value;

use crate::event::{JsonMap, opt_int, text};
use crate::state::copy::truthy_text;
use crate::state::{
    Artifact, AssistantMessage, Attachment, Compaction, Entry, MessageStatus, Notice, NoticeKind,
    OnServer, Phase, Session, Step, ToolReload, ToolStatus, ToolStep, UserMessage, absorbed_entry,
    clean, clean_json, clean_map, merge_artifact, path_name,
};

/// The idle session a client resuming `thread_id` starts from.
///
/// `history` is the endpoint's body (`{"messages": [...]}`) or the bare
/// message list. Malformed entries are skipped, never fatal.
///
/// Not in a thread's history, so not in the session: errors, the stop
/// marker and a stopped reply's partial text, turn summaries, provider,
/// rewind and iteration-limit notices (except model-fallback notes), the
/// context summary on a user message, where a dispatched turn ran, live
/// tool timings and ids, everything before the last compaction, and the
/// model, context figures and session usage (idle defaults).
#[must_use]
pub fn session_from_history(history: &Value, thread_id: Option<&str>) -> Session {
    let mut session = Session::new(thread_id.map(str::to_owned));
    let messages = match history {
        Value::Object(body) => body.get("messages").and_then(Value::as_array),
        Value::Array(items) => Some(items),
        _ => None,
    };
    for message in messages.into_iter().flatten().filter_map(Value::as_object) {
        let role = text(truthy(message, &["role", "type"])).to_lowercase();
        match role.as_str() {
            "human" | "user" if message.get("hidden") != Some(&Value::Bool(true)) => {
                session.transcript.push(Entry::User(user(message)));
            }
            "assistant" | "ai" => {
                let reply = assistant(message);
                for artifact in reply
                    .steps
                    .iter()
                    .filter_map(tool)
                    .flat_map(|tool| &tool.artifacts)
                {
                    merge_artifact(&mut session.artifacts, artifact.clone());
                }
                session.transcript.push(Entry::Assistant(reply));
            }
            "system" => system(message, &mut session.transcript),
            _ => {}
        }
    }
    session.settle_all();
    session
}

fn tool(step: &Step) -> Option<&ToolStep> {
    match step {
        Step::Tool(tool) => Some(tool.as_ref()),
        _ => None,
    }
}

pub(crate) fn user(message: &JsonMap) -> UserMessage {
    UserMessage {
        text: clean(&content_text(message.get("content"))),
        attachments: objects(message.get("attachments"))
            .map(|attachment| Attachment {
                name: clean(&truthy_text(attachment.get("name"))),
                mime_type: clean(&truthy_text(truthy(attachment, &["mime_type", "mimeType"]))),
                path: None,
            })
            .collect(),
        context_summary: clean(&truthy_text(message.get("context_summary"))),
        on_server: OnServer::Yes,
    }
}

fn assistant(message: &JsonMap) -> AssistantMessage {
    let mut reply = AssistantMessage::new(Phase::Processing, std::time::Duration::ZERO);
    reply.status = MessageStatus::Complete;
    for (index, step) in objects(message.get("steps")).enumerate() {
        match truthy_text(step.get("type")).to_lowercase().as_str() {
            "thinking" if step.get("update") == Some(&Value::Bool(true)) => {
                let content = truthy_text(step.get("content"));
                if !content.is_empty() {
                    reply.push_update(&clean(&content));
                }
            }
            "thinking" => reply.push_thinking(&clean(&truthy_text(step.get("content")))),
            "response" => reply.push_text(&clean(&content_text(step.get("content")))),
            "tool_call" => reply
                .steps
                .push(Step::Tool(Box::new(tool_step(step, index)))),
            _ => {}
        }
    }
    if reply.steps.is_empty() {
        let legacy = ["tool_calls", "toolCalls", "toolcalls"]
            .into_iter()
            .find_map(|key| message.get(key).filter(|value| !is_falsy(value)));
        for (index, call) in objects(legacy).enumerate() {
            reply
                .steps
                .push(Step::Tool(Box::new(tool_step(call, index))));
        }
    }
    let content = content_text(message.get("content"));
    if reply.steps.is_empty() && !content.is_empty() {
        reply.push_text(&clean(&content));
    }
    reply.tool_reload = message
        .get("tool_reload_info")
        .and_then(Value::as_object)
        .filter(|info| !info.is_empty())
        .map(|info| ToolReload {
            tools: match info.get("tools") {
                Some(Value::Array(tools)) => {
                    tools.iter().map(|tool| clean(&text(Some(tool)))).collect()
                }
                _ => Vec::new(),
            },
            ttl: clean(&truthy_text(info.get("ttl"))),
            ttl_seconds: opt_int(info.get("ttl_seconds")),
            source: clean(&truthy_text(info.get("source"))),
            skill_name: info
                .get("skill_name")
                .filter(|name| !name.is_null())
                .map(|name| clean(&text(Some(name)))),
            reason: clean(&truthy_text(info.get("reason"))),
        });
    reply
}

fn tool_step(step: &JsonMap, index: usize) -> ToolStep {
    let function = step.get("function").and_then(Value::as_object);
    let id = Some(truthy_text(truthy(step, &["id", "tool_call_id"])))
        .filter(|id| !id.is_empty())
        .unwrap_or_else(|| format!("tool-{index}"));
    let name = Some(truthy_text(step.get("name")))
        .filter(|name| !name.is_empty())
        .unwrap_or_else(|| truthy_text(function.and_then(|function| function.get("name"))));
    let arguments = if step.contains_key("arguments") {
        step.get("arguments")
    } else if step.contains_key("args") {
        step.get("args")
    } else {
        function.and_then(|function| function.get("arguments"))
    };
    let status = Some(truthy_text(step.get("status")))
        .filter(|status| !status.is_empty())
        .unwrap_or_else(|| "success".to_owned());
    ToolStep {
        id,
        name: clean(&name),
        args: clean_map(&arguments_map(arguments)),
        result: clean_json(step.get("result").unwrap_or(&Value::String(String::new()))),
        status: ToolStatus::from_wire(&status.to_lowercase()),
        artifacts: objects(step.get("artifacts")).map(artifact).collect(),
        duration_ms: match step.get("duration_ms") {
            Some(Value::Number(number)) => number
                .as_i64()
                .or_else(|| number.as_f64().map(|float| float as i64)),
            _ => None,
        },
        started: None,
        ended: None,
    }
}

/// Tool arguments as an object: a JSON string is parsed, anything that is
/// not an object ends up under `arguments`.
fn arguments_map(value: Option<&Value>) -> JsonMap {
    match value {
        Some(Value::Object(map)) => map.clone(),
        Some(Value::String(raw)) if !raw.trim().is_empty() => {
            match serde_json::from_str::<Value>(raw) {
                Ok(Value::Object(map)) => map,
                Ok(other) => JsonMap::from_iter([("arguments".to_owned(), other)]),
                Err(_) => {
                    JsonMap::from_iter([("arguments".to_owned(), Value::String(raw.clone()))])
                }
            }
        }
        _ => JsonMap::new(),
    }
}

fn artifact(value: &JsonMap) -> Artifact {
    let path = truthy_text(value.get("path"));
    let name = Some(truthy_text(value.get("name")))
        .filter(|name| !name.is_empty())
        .unwrap_or_else(|| path_name(&path).to_owned());
    let size = if value.contains_key("size_bytes") {
        value.get("size_bytes")
    } else {
        value.get("sizeBytes")
    };
    Artifact {
        path: clean(&path),
        name: clean(&name),
        mime_type: clean(&truthy_text(truthy(value, &["mime_type", "mimeType"]))),
        size_bytes: opt_int(size),
    }
}

fn system(message: &JsonMap, transcript: &mut Vec<Entry>) {
    let content = truthy_text(message.get("content"));
    match truthy_text(message.get("kind")).trim() {
        "compaction_notice" => transcript.push(Entry::Notice(Notice {
            kind: NoticeKind::Compaction(Compaction {
                summary: clean(&truthy_text(message.get("context_summary"))),
                messages_removed: opt_int(message.get("messages_removed")).unwrap_or(0),
                auto_resumed: message
                    .get("auto_resumed")
                    .is_some_and(|flag| !is_falsy(flag)),
            }),
            text: clean(if content.is_empty() {
                "Context compacted"
            } else {
                &content
            }),
            dedupe_key: None,
            details: JsonMap::new(),
        })),
        "queued_batch" => {
            let batch = message.get("queued_batch").and_then(Value::as_object);
            let inputs = batch.and_then(|batch| batch.get("inputs"));
            transcript.extend(objects(inputs).filter_map(|input| absorbed_entry(input, &[])));
        }
        kind => transcript.push(Entry::Notice(Notice {
            kind: if kind == "fallback_notice" {
                NoticeKind::ProviderStatus
            } else {
                NoticeKind::System
            },
            text: clean(&content),
            dedupe_key: None,
            details: JsonMap::new(),
        })),
    }
}

/// Message content as text: a string as it is, a block list as its text
/// blocks joined by newlines.
fn content_text(content: Option<&Value>) -> String {
    match content {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(text)) => text.clone(),
        Some(Value::Object(block)) => truthy_text(truthy(block, &["text", "content"])),
        Some(Value::Array(blocks)) => blocks
            .iter()
            .filter_map(|block| match block {
                Value::Object(block) => Some(truthy_text(truthy(block, &["text", "content"])))
                    .filter(|text| !text.is_empty()),
                Value::Null => None,
                other => Some(text(Some(other))),
            })
            .collect::<Vec<_>>()
            .join("\n"),
        Some(other) => text(Some(other)),
    }
}

fn objects(value: Option<&Value>) -> impl Iterator<Item = &JsonMap> {
    value
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter_map(Value::as_object)
}

/// Python's falsiness for a JSON value.
fn is_falsy(value: &Value) -> bool {
    truthy_text(Some(value)).is_empty()
}

/// Python's `a.get(k1) or a.get(k2)`: the first of `keys` holding a truthy
/// value.
fn truthy<'a>(map: &'a JsonMap, keys: &[&str]) -> Option<&'a Value> {
    keys.iter()
        .find_map(|key| map.get(*key).filter(|value| !is_falsy(value)))
}
