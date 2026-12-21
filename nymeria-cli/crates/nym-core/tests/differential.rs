//! Random streams against the Python client: the payloads and digests in
//! `differential/cases.json` come from `differential/generate.py`, which
//! replays seeded random streams (out of order, wrong value types, envelopes,
//! frames that are not JSON) through the Python client's live path. Each
//! stream is replayed here the way `corpus.rs` replays a fixture, and the
//! projection digest must match after the start, after every payload and at
//! the end.
//!
//! A stream stops being compared at the first event that reaches an entry
//! the Rust client has settled (deviation D56): from there the two clients
//! hold the late output in different replies by design.

use std::time::Duration;

use nym_core::event::{Event, Parsed};
use nym_core::projection::{digest, project};
use nym_core::state::{
    AssistantMessage, Entry, MessageStatus, Session, Step, ToolStatus, ToolStep, TurnStatus,
};
use nym_core::turn::{Ending, StreamEnd, TurnStream};
use serde_json::Value;

const THREAD: &str = "thread-1";
const BASE_URL: &str = "http://conformance.invalid";

fn cases() -> Vec<Value> {
    let path = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/differential/cases.json");
    let text = std::fs::read_to_string(path).unwrap_or_else(|error| {
        panic!(
            "{path}: {error}; regenerate with \
             python3 nymeria-cli/crates/nym-core/tests/differential/generate.py"
        )
    });
    let body: Value = serde_json::from_str(&text).expect("cases.json is JSON");
    body["cases"].as_array().expect("a case list").clone()
}

fn last_index(session: &Session, user: bool) -> Option<usize> {
    let start = session.segment_start;
    session.transcript[start..]
        .iter()
        .rposition(|entry| {
            if user {
                matches!(entry, Entry::User(_))
            } else {
                matches!(entry, Entry::Assistant(_))
            }
        })
        .map(|offset| start + offset)
}

/// The parts above the reply part at `last` (`continues`, D66), nearest
/// first.
fn earlier_parts(session: &Session, last: usize) -> impl Iterator<Item = &AssistantMessage> {
    let mut at = last;
    std::iter::from_fn(move || {
        let Entry::Assistant(part) = &session.transcript[at] else {
            return None;
        };
        if !part.continues {
            return None;
        }
        at = session.transcript[session.segment_start..at]
            .iter()
            .rposition(|entry| matches!(entry, Entry::Assistant(_)))?
            + session.segment_start;
        match &session.transcript[at] {
            Entry::Assistant(above) => Some(above),
            _ => None,
        }
    })
}

/// Whether the Python client would change an entry this session has
/// settled: the reply it writes into (its last one, unless output follows a
/// user message), or the user message attached context annotates.
fn reaches_settled(session: &Session, event: &Event) -> bool {
    let settled = session.settled_len();
    let below = |index: Option<usize>| index.is_some_and(|index| index < settled);
    let reply = last_index(session, false);
    let user_after = reply.is_some_and(|index| {
        session.transcript[index + 1..]
            .iter()
            .any(|entry| matches!(entry, Entry::User(_)))
    });
    let message = reply.and_then(|index| match &session.transcript[index] {
        Entry::Assistant(message) => Some(message),
        _ => None,
    });
    // A part of the reply above a notice (D66) is final, settled or not: the
    // Python client still changes a tool row there that an event names
    // again (an artifact without a call id names its tool by name).
    let names = |tool: &ToolStep| match event {
        Event::ToolCall { id, .. } | Event::ToolResult { id, .. } => {
            !id.is_empty() && tool.id == *id
        }
        Event::WorkspaceArtifact {
            tool_call_id,
            tool_name,
            ..
        } if tool_call_id.is_empty() => !tool_name.is_empty() && tool.name == *tool_name,
        Event::WorkspaceArtifact { tool_call_id, .. } => tool.id == *tool_call_id,
        _ => false,
    };
    if let Some(last) = reply
        && earlier_parts(session, last).any(|part| {
            part.steps
                .iter()
                .any(|step| matches!(step, Step::Tool(tool) if names(tool)))
        })
    {
        return true;
    }
    match event {
        Event::Thinking { content, update } if *update && content.is_empty() => false,
        Event::Thinking { .. }
        | Event::Response { .. }
        | Event::ToolCallDelta { .. }
        | Event::ToolCall { .. }
        | Event::ToolResult { .. }
        | Event::Error { .. }
        | Event::TaskCompleted { .. } => {
            // Output after a user message closes the reply it interrupted.
            below(reply)
                && (!user_after
                    || message.is_some_and(|message| message.status == MessageStatus::Streaming))
        }
        Event::LlmCallStarted { .. } => {
            below(reply)
                && message.is_some_and(|message| message.status == MessageStatus::Streaming)
        }
        Event::WorkspaceArtifact { .. } => {
            below(reply)
                && message.is_some_and(|message| {
                    message
                        .steps
                        .iter()
                        .any(|step| matches!(step, Step::Tool(_)))
                })
        }
        Event::ToolReload { .. } | Event::Dispatched { .. } => below(reply),
        Event::Done { status, .. } => {
            let Some(message) = message.filter(|_| below(reply)) else {
                return false;
            };
            let target = if session.turn.status == TurnStatus::Error {
                MessageStatus::Error
            } else {
                MessageStatus::Complete
            };
            let running = message
                .steps
                .iter()
                .any(|step| matches!(step, Step::Tool(tool) if tool.status == ToolStatus::Running));
            message.status != target || (status == "cancelled" && running)
        }
        Event::ContextAttached { .. } => below(last_index(session, true)),
        _ => false,
    }
}

struct Outcome {
    compared: usize,
    stopped: Option<usize>,
    mismatch: Option<String>,
}

fn replay(case: &Value) -> Outcome {
    let id = case["id"].as_str().expect("an id");
    let payloads: Vec<&str> = case["payloads"]
        .as_array()
        .expect("payloads")
        .iter()
        .map(|payload| payload.as_str().expect("payload text"))
        .collect();
    let digests = case["lines"].as_array().expect("line digests");
    let mut session = Session::new(Some(THREAD.to_owned()));
    session.start_turn(
        case["message"].as_str().expect("a message"),
        Vec::new(),
        Duration::ZERO,
    );
    let mut outcome = Outcome {
        compared: 0,
        stopped: None,
        mismatch: None,
    };
    if digest(&project(&session)) != case["start"] {
        outcome.mismatch = Some(format!("{id} start: {}", project(&session)));
        return outcome;
    }
    let mut protocol = TurnStream::new(THREAD);
    for (index, payload) in payloads.iter().enumerate() {
        let parsed: Option<Parsed> = protocol.accept(payload);
        if let Some(parsed) = parsed {
            if reaches_settled(&session, &parsed.event) {
                outcome.stopped = Some(index);
                return outcome;
            }
            session.apply(&parsed, Duration::ZERO);
        }
        outcome.compared += 1;
        if digest(&project(&session)) != digests[index] {
            outcome.mismatch = Some(format!(
                "{id} line {}: {payload}\n  rust: {}",
                index + 1,
                project(&session)
            ));
            return outcome;
        }
    }
    let ending = match protocol.finish(StreamEnd::Clean) {
        Ending::Finished => None,
        Ending::LocalDone(done) => Some(done),
        Ending::Recover { .. } => {
            Some(protocol.turn_lost(BASE_URL, "chat stream ended without a terminal event"))
        }
    };
    if let Some(parsed) = ending {
        if reaches_settled(&session, &parsed.event) {
            outcome.stopped = Some(payloads.len());
            return outcome;
        }
        session.apply(&parsed, Duration::ZERO);
    }
    if digest(&project(&session)) != case["final"] {
        outcome.mismatch = Some(format!("{id} final: {}", project(&session)));
    }
    outcome
}

#[test]
fn random_streams_reduce_as_the_python_client_reduces_them() {
    let cases = cases();
    assert!(cases.len() >= 100, "only {} cases", cases.len());
    let (mut compared, mut total, mut stopped) = (0, 0, 0);
    let mut mismatches = Vec::new();
    for case in &cases {
        total += case["payloads"].as_array().map_or(0, Vec::len);
        let outcome = replay(case);
        compared += outcome.compared;
        stopped += usize::from(outcome.stopped.is_some());
        mismatches.extend(outcome.mismatch);
    }
    assert!(
        mismatches.is_empty(),
        "{} of {} streams differ; first ones:\n{}",
        mismatches.len(),
        cases.len(),
        mismatches
            .iter()
            .take(4)
            .cloned()
            .collect::<Vec<_>>()
            .join("\n")
    );
    // Most of every stream is compared, not cut short by D56.
    assert!(
        compared * 10 >= total * 7,
        "compared {compared} of {total} payloads ({stopped} streams stopped at a settled entry)"
    );
}
