//! `PLAN.md` behavior 19, state half: a thread's stored history loads into
//! the transcript entries the reducer builds from the same turns live.
//!
//! The history bodies are shaped as the server's
//! `core/agent_history.py::format_conversation_history` writes them (checked
//! by running it on equivalent conversations); the live halves are the
//! events the same turns stream.

use std::time::Duration;

use nym_core::event::parse;
use nym_core::history::session_from_history;
use nym_core::projection::project;
use nym_core::state::{Session, TurnStatus};
use serde_json::{Value, json};

fn live(message: &str, payloads: &[Value]) -> Session {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn(message, Vec::new(), Duration::ZERO);
    for payload in payloads {
        let parsed = parse(&payload.to_string(), Some("thread-1")).expect("a payload");
        session.apply(&parsed, Duration::ZERO);
    }
    session
}

fn loaded(history: &Value) -> Session {
    session_from_history(history, Some("thread-1"))
}

fn transcript(session: &Session) -> Value {
    project(session)["transcript"].clone()
}

fn user(content: &str) -> Value {
    json!({"id": "thread-1-1", "role": "user", "content": content,
           "timestamp": "2026-12-19T14:22:00+00:00", "message_id": "m1"})
}

#[test]
fn a_plain_reply_loads_as_it_streamed() {
    let streamed = live(
        "Say hello.",
        &[
            json!({"type": "response", "content": "Hello "}),
            json!({"type": "response", "content": "there."}),
            json!({"type": "done", "model": "m", "status": "complete"}),
        ],
    );
    let history = json!({"thread_id": "thread-1", "messages": [
        user("Say hello."),
        {"id": "thread-1-2", "role": "assistant", "content": "Hello there."},
    ]});
    assert_eq!(transcript(&loaded(&history)), transcript(&streamed));
}

#[test]
fn reasoning_a_tool_and_a_reply_load_as_they_streamed() {
    let streamed = live(
        "Count, then run it.",
        &[
            json!({"type": "thinking", "content": "Counting "}),
            json!({"type": "thinking", "content": "first.\n\n"}),
            json!({"type": "tool_call", "id": "6f1c-uuid", "name": "bash_execute", "args": {"command": "echo hi"}}),
            json!({"type": "tool_result", "id": "6f1c-uuid", "name": "bash_execute", "result": "hi", "duration_ms": 94}),
            json!({"type": "thinking", "content": "Checked the output.", "update": true}),
            json!({"type": "response", "content": "- 8\n- `hi`"}),
            json!({"type": "done", "model": "m", "status": "complete"}),
        ],
    );
    let call = json!({"type": "tool_call", "id": "toolu_01", "name": "bash_execute",
                      "arguments": {"command": "echo hi"}, "status": "success", "result": "hi",
                      "duration_ms": 94, "startTime": "2000-01-01T00:00:00+00:00",
                      "endTime": "2000-01-01T00:00:00.094000+00:00"});
    let history = json!({"thread_id": "thread-1", "messages": [
        user("Count, then run it."),
        {"id": "thread-1-2", "role": "assistant", "content": "- 8\n- `hi`",
         "steps": [
             {"type": "thinking", "content": "Counting first.\n\n"},
             call,
             {"type": "thinking", "content": "Checked the output.", "update": true},
             {"type": "response", "content": "- 8\n- `hi`"},
         ],
         "intermediate_content": "Counting first.\n\n", "tool_calls": [call]},
    ]});
    // The tool's ids differ (a run id live, the provider's id stored); the
    // projection names tools by order of appearance, so it does not see it.
    assert_eq!(transcript(&loaded(&history)), transcript(&streamed));
}

#[test]
fn a_message_absorbed_mid_turn_loads_as_it_streamed() {
    let streamed = live(
        "Run the slow one.",
        &[
            json!({"type": "tool_call", "id": "t1", "name": "bash_execute", "args": {"command": "sleep 8"}}),
            json!({"type": "tool_result", "id": "t1", "name": "bash_execute", "result": "first", "duration_ms": 8138}),
            json!({"type": "prompt_injected", "prompts": [
                {"source": "user", "text": "Also say second.", "prompt_id": "p3", "source_label": "default"}]}),
            json!({"type": "thinking", "content": "Weighing it."}),
            json!({"type": "response", "content": "Printed first. second"}),
            json!({"type": "done", "model": "m", "status": "complete"}),
        ],
    );
    let history = json!({"thread_id": "thread-1", "messages": [
        user("Run the slow one."),
        {"id": "thread-1-2", "role": "assistant", "content": "", "steps": [
            {"type": "tool_call", "id": "toolu_01", "name": "bash_execute", "arguments": {"command": "sleep 8"},
             "status": "success", "result": "first", "duration_ms": 8138}]},
        {"id": "thread-1-3", "role": "system", "kind": "queued_batch",
         "queued_batch": {"id": "b1", "total": 1, "inputs": [
             {"id": "b1", "position": 1, "total": 1, "prompt_id": "p3", "message_id": "m4", "source": "user",
              "source_label": "default", "user_id": "user-1", "enqueued_at": 946_684_800.03,
              "text": "Also say second.",
              "model_content": "[Trigger: User Message | queued request 1/1 | source: default]\n\nAlso say second."}]},
         "content": "Queued input\n\n[Trigger: User Message | queued request 1/1 | source: default]\n\nAlso say second."},
        {"id": "thread-1-4", "role": "assistant", "content": "Printed first. second", "steps": [
            {"type": "thinking", "content": "Weighing it."},
            {"type": "response", "content": "Printed first. second"}]},
    ]});
    assert_eq!(transcript(&loaded(&history)), transcript(&streamed));
}

#[test]
fn a_queued_system_input_loads_as_the_marker_it_streamed_as() {
    let notice = "[System notice] The tools web_search expired.";
    let streamed = live(
        "Go.",
        &[
            json!({"type": "response", "content": "Done."}),
            json!({"type": "prompt_injected", "prompts": [{"source": "system", "text": notice}]}),
            json!({"type": "done", "status": "complete"}),
        ],
    );
    let history = json!([
        user("Go."),
        {"id": "thread-1-2", "role": "assistant", "content": "Done."},
        {"id": "thread-1-3", "role": "system", "kind": "queued_batch", "content": "Queued input\n\n...",
         "queued_batch": {"id": "b", "total": 1, "inputs": [{"source": "system", "text": notice}]}},
    ]);
    let entries = transcript(&loaded(&history));
    assert_eq!(entries, transcript(&streamed));
    assert_eq!(entries[2]["notice"], "queued_input");
    assert_eq!(entries[2]["text"], format!("Picked up mid-turn: {notice}"));
}

#[test]
fn a_compacted_thread_loads_as_the_working_set_it_streamed() {
    let streamed = live(
        "Run it.",
        &[
            json!({"type": "response", "content": "Before."}),
            json!({"type": "compacted", "summary": "Ran it.", "messages_removed": 6, "auto_resumed": true}),
            json!({"type": "response", "content": "The command printed conformance."}),
            json!({"type": "done", "model": "m", "status": "complete"}),
        ],
    );
    let history = json!({"thread_id": "thread-1", "messages": [
        {"id": "thread-1-1", "role": "system", "kind": "compaction_notice", "content": "Context compacted",
         "context_summary": "Ran it.", "messages_removed": 6, "auto_resumed": true},
        {"id": "thread-1-2", "role": "assistant", "content": "The command printed conformance."},
    ]});
    assert_eq!(transcript(&loaded(&history)), transcript(&streamed));
}

#[test]
fn a_stored_tool_failure_keeps_the_status_the_server_recorded() {
    // Live results carry no status (every one reads as a success); the
    // stored step says error when the result begins with "[Error]".
    let history = json!({"messages": [
        user("Run it."),
        {"id": "thread-1-2", "role": "assistant", "content": "It failed.", "steps": [
            {"type": "response", "content": "Running it."},
            {"type": "tool_call", "id": "toolu_01", "name": "bash_execute", "arguments": {"command": "false"},
             "status": "error", "result": "[Error] exit status 1", "duration_ms": 12},
            {"type": "response", "content": "It failed."}]},
    ]});
    assert_eq!(
        transcript(&loaded(&history))[1]["steps"],
        json!([
            {"kind": "response", "text": "Running it.", "update": false},
            {"kind": "tool", "ref": 1, "name": "bash_execute", "status": "error", "args": {"command": "false"},
             "result": "[Error] exit status 1", "duration_ms": 12, "artifacts": []},
            {"kind": "response", "text": "It failed.", "update": false},
        ])
    );
}

#[test]
fn adjacent_steps_of_one_kind_read_as_one_streamed_block() {
    let history = json!([
        user("q"),
        {"role": "assistant", "content": "ab", "steps": [
            {"type": "thinking", "content": "x"}, {"type": "thinking", "content": "y"},
            {"type": "response", "content": "a"}, {"type": "response", "content": "b"}]},
    ]);
    assert_eq!(
        transcript(&loaded(&history))[1]["steps"],
        json!([{"kind": "thinking", "text": "xy"}, {"kind": "response", "text": "ab", "update": false}])
    );
}

#[test]
fn a_loaded_session_is_idle_with_nothing_but_its_entries() {
    let session = loaded(&json!({"messages": [
        user("hi"),
        {"role": "assistant", "content": "hello", "steps": [
            {"type": "tool_call", "id": "c", "name": "write", "arguments": {},
             "artifacts": [{"path": "out/report.md", "mime_type": "text/markdown", "size_bytes": 12},
                           {"path": "out/report.md", "name": "report.md"}]}]},
    ]}));
    assert_eq!(session.turn.status, TurnStatus::Idle);
    assert_eq!(session.segment_start, 0);
    let projection = project(&session);
    assert_eq!(projection["turn"]["outcome"], "");
    assert_eq!(projection["errors"], json!([]));
    assert_eq!(projection["model"], "");
    assert_eq!(projection["context_stats"], json!({}));
    assert_eq!(
        projection["session_usage"],
        json!({"input": 0, "output": 0, "turns": 0, "per_model": {}})
    );
    // The same path twice is one artifact, its name from the path when the
    // entry has none, as a live announcement reads it.
    assert_eq!(
        projection["artifacts"],
        json!([{"path": "out/report.md", "name": "report.md", "mime_type": "", "size_bytes": null}])
    );
}

#[test]
fn other_stored_shapes_load_without_failing() {
    let history = json!({"messages": [
        "not an entry",
        {"role": "narrator", "content": "unknown roles are skipped"},
        {"role": "user", "hidden": true, "content": "", "message_id": "anchor"},
        {"type": "human", "content": [{"type": "text", "text": "line one"}, {"text": ""}, "line two"],
         "attachments": [{"type": "image", "mimeType": "image/png", "name": "a.png"}, "not one"]},
        {"type": "ai", "content": "", "tool_calls": [
            {"id": "", "function": {"name": "search", "arguments": "{\"q\": \"x\"}"}},
            {"name": "echo", "args": "[1, 2]"},
            {"name": "raw", "arguments": "not json"}]},
        {"role": "system", "kind": "fallback_notice", "content": "m1 refused this turn; switched to m2.",
         "from_model": "m1", "to_model": "m2"},
        {"role": "system", "kind": "tool_expiry_notice", "content": "[System notice] Tools expired."},
        {"role": "system", "content": "A plain system note about compaction."},
    ]});
    let entries = transcript(&loaded(&history));
    assert_eq!(
        entries,
        json!([
            {"kind": "user", "text": "line one\nline two", "attachments": 1, "context_summary": ""},
            {"kind": "assistant", "status": "complete", "activity": null, "dispatch": null, "tool_reload": null,
             "steps": [
                {"kind": "tool", "ref": 1, "name": "search", "status": "success", "args": {"q": "x"},
                 "result": "", "duration_ms": null, "artifacts": []},
                {"kind": "tool", "ref": 2, "name": "echo", "status": "success", "args": {"arguments": [1, 2]},
                 "result": "", "duration_ms": null, "artifacts": []},
                {"kind": "tool", "ref": 3, "name": "raw", "status": "success", "args": {"arguments": "not json"},
                 "result": "", "duration_ms": null, "artifacts": []}]},
            {"kind": "system", "notice": "provider_status", "text": "m1 refused this turn; switched to m2.",
             "dedupe_key": null, "details": {}},
            {"kind": "system", "notice": "diagnostic", "text": "[System notice] Tools expired.",
             "dedupe_key": null, "details": {}},
            {"kind": "system", "notice": "diagnostic", "text": "A plain system note about compaction.",
             "dedupe_key": null, "details": {}},
        ])
    );
    // A body that is neither an object nor a list is an empty thread.
    assert!(loaded(&json!("nope")).transcript.is_empty());
}

#[test]
fn stored_text_is_cleaned_like_streamed_text() {
    let history = json!([
        user("hi\u{1b}[2J"),
        {"role": "assistant", "content": "ok\u{202e}", "tool_reload_info": {
            "tools": ["web\u{7}search"], "ttl": "1h", "ttl_seconds": 3600, "source": "skill",
            "skill_name": "research", "reason": "asked"}},
    ]);
    let entries = transcript(&loaded(&history));
    assert_eq!(entries[0]["text"], "hi", "the sequence goes whole");
    assert_eq!(entries[1]["steps"][0]["text"], "ok");
    assert_eq!(
        entries[1]["tool_reload"],
        json!({"tools": ["websearch"], "ttl": "1h", "ttl_seconds": 3600, "source": "skill",
               "skill_name": "research", "reason": "asked"})
    );
}

#[test]
fn a_loaded_history_is_settled_whole() {
    let history = json!({"thread_id": "thread-1", "messages": [
        user("Say hello."),
        {"id": "thread-1-2", "role": "assistant", "content": "Hello there."},
    ]});
    let mut session = loaded(&history);
    assert_eq!(session.settled_len(), 2, "every loaded entry is final");
    let reply = transcript(&session)[1].clone();
    let parsed = parse(
        &json!({"type": "response", "content": "Later."}).to_string(),
        Some("thread-1"),
    )
    .expect("a payload");
    let change = session.apply(&parsed, Duration::ZERO);
    let entries = transcript(&session);
    assert_eq!(entries[1], reply, "the loaded reply is left as it was");
    assert_eq!(entries[2]["steps"][0]["text"], "Later.");
    assert_eq!(change.first, Some(2));
}
