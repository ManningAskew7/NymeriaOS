//! The reducer's invariants (S2 to S8, and EB40, behavior 40 of `PLAN.md`
//! section 6), each on hand-built events.
//!
//! Assertions read the projection where it says what the user sees, and the
//! session itself where the projection cannot (D14 keeps entries the
//! projection leaves out). Where the Rust client means to match the Python
//! one, the test also pins the digest the Python reducer reaches on the same
//! payloads (`create_initial_state`, `start_turn`, `normalize_stream_event`,
//! `reduce_stream_event`, then `projection.py`'s `digest`), so the whole
//! state agrees, not only the fields asserted.

use std::time::Duration;

use nym_core::event::parse;
use nym_core::projection::{digest, project};
use nym_core::state::{Entry, NoticeKind, Session, Step, TurnStatus};
use serde_json::{Value, json};

fn session(message: &str) -> Session {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn(message, Vec::new(), Duration::ZERO);
    session
}

fn feed(session: &mut Session, payload: Value) {
    let parsed = parse(&payload.to_string(), Some("thread-1")).expect("a payload");
    session.apply(&parsed, Duration::ZERO);
}

fn transcript(session: &Session) -> Vec<Value> {
    project(session)["transcript"]
        .as_array()
        .expect("a transcript")
        .clone()
}

/// The projected steps of the last assistant entry.
fn last_steps(session: &Session) -> Vec<Value> {
    transcript(session)
        .iter()
        .rev()
        .find(|entry| entry["kind"] == "assistant")
        .expect("an assistant entry")["steps"]
        .as_array()
        .expect("steps")
        .clone()
}

/// The digest of the Python reducer's state after the same payloads.
fn python_agrees(session: &Session, python_digest: &str) {
    assert_eq!(
        digest(&project(session)),
        python_digest,
        "{}",
        project(session)
    );
}

fn kinds(session: &Session) -> Vec<String> {
    transcript(session)
        .iter()
        .map(|entry| match entry["kind"].as_str() {
            Some("system") => format!("system:{}", entry["notice"].as_str().unwrap_or("")),
            Some(kind) => kind.to_owned(),
            None => String::new(),
        })
        .collect()
}

// EB40

#[test]
fn an_unknown_event_adds_one_diagnostic_and_changes_nothing_else() {
    let mut session = session("hi");
    feed(&mut session, json!({"type": "response", "content": "Hel"}));
    let before = project(&session);

    feed(
        &mut session,
        json!({"type": "brand_new_event", "content": "ignored", "seq": 9}),
    );

    let mut after = project(&session);
    assert_eq!(
        after["diagnostics"],
        json!([{"source_type": "brand_new_event", "message": "Unknown stream event type: brand_new_event"}])
    );
    python_agrees(&session, "912eb89012e6c3cc");
    after["diagnostics"] = before["diagnostics"].clone();
    assert_eq!(after, before);

    // The session goes on, and a known event with fields it does not know
    // is read for the fields it does.
    feed(
        &mut session,
        json!({"type": "response", "content": "lo", "brand_new_field": {"x": [1]}}),
    );
    assert_eq!(
        last_steps(&session),
        [json!({"kind": "response", "text": "Hello", "update": false})]
    );
}

#[test]
fn a_payload_that_is_not_an_object_is_one_diagnostic() {
    let mut session = session("hi");
    let before = project(&session);
    for payload in ["[1, 2]", "\"text\"", "7"] {
        session.apply(
            &parse(payload, Some("thread-1")).expect("parsed"),
            Duration::ZERO,
        );
    }
    let after = project(&session);
    assert_eq!(after["diagnostics"].as_array().map(Vec::len), Some(3));
    assert_eq!(after["transcript"], before["transcript"]);
    assert_eq!(after["turn"], before["turn"]);
    // Text that is not JSON never reaches the reducer, as with the Python
    // client's SSE layer.
    assert!(parse("not json", None).is_none());
}

// S2

#[test]
fn tool_results_match_their_call_by_id() {
    let mut session = session("run both");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "a", "name": "bash", "args": {"command": "one"}}),
    );
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "b", "name": "bash", "args": {"command": "two"}}),
    );
    feed(
        &mut session,
        json!({"type": "tool_result", "id": "b", "name": "bash", "result": "2", "duration_ms": 7}),
    );

    let steps = last_steps(&session);
    assert_eq!(steps.len(), 2);
    assert_eq!(
        (&steps[0]["status"], &steps[0]["result"]),
        (&json!("running"), &json!(""))
    );
    assert_eq!(steps[1]["status"], "success");
    assert_eq!(steps[1]["result"], "2");
    assert_eq!(steps[1]["args"], json!({"command": "two"}));
    assert_eq!(steps[1]["duration_ms"], 7);
    assert_eq!((&steps[0]["ref"], &steps[1]["ref"]), (&json!(1), &json!(2)));
}

#[test]
fn a_result_without_an_id_goes_to_the_first_running_call_of_that_name() {
    let mut session = session("read twice");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "r1", "name": "read", "args": {"path": "a"}}),
    );
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "r2", "name": "read", "args": {"path": "b"}}),
    );
    feed(
        &mut session,
        json!({"type": "tool_result", "name": "read", "result": "A"}),
    );
    feed(
        &mut session,
        json!({"type": "tool_result", "name": "read", "result": "B"}),
    );

    let steps = last_steps(&session);
    assert_eq!(steps.len(), 2, "{steps:?}");
    assert_eq!(steps[0]["args"], json!({"path": "a"}));
    assert_eq!(
        (&steps[0]["result"], &steps[0]["status"]),
        (&json!("A"), &json!("success"))
    );
    assert_eq!(
        (&steps[1]["result"], &steps[1]["status"]),
        (&json!("B"), &json!("success"))
    );
    python_agrees(&session, "974be27e9ffd60bc");
}

#[test]
fn a_result_matching_nothing_is_a_step_of_its_own() {
    let mut session = session("x");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "a", "name": "bash"}),
    );
    feed(
        &mut session,
        json!({"type": "tool_result", "name": "grep", "result": "hit"}),
    );

    let steps = last_steps(&session);
    assert_eq!(steps.len(), 2);
    assert_eq!(steps[0]["status"], "running");
    assert_eq!(
        (&steps[1]["name"], &steps[1]["result"]),
        (&json!("grep"), &json!("hit"))
    );
    python_agrees(&session, "eab742d93907ed38");
}

// S3

#[test]
fn an_absorbed_user_message_closes_the_reply_and_the_next_output_opens_one() {
    let mut session = session("first");
    feed(
        &mut session,
        json!({"type": "prompt_queued", "prompt_id": "mine"}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "Working on first."}),
    );
    feed(
        &mut session,
        json!({"type": "prompt_injected", "prompts": [
            {"source": "user", "text": "and second", "prompt_id": "other"},
            {"source": "user", "text": "my own queued one", "prompt_id": "mine"},
        ]}),
    );
    // Nothing has opened a new reply yet.
    assert_eq!(kinds(&session), ["user", "assistant", "user"]);
    python_agrees(&session, "ea1c0e41071ba2b9");

    feed(
        &mut session,
        json!({"type": "response", "content": "Both done."}),
    );

    let entries = transcript(&session);
    assert_eq!(kinds(&session), ["user", "assistant", "user", "assistant"]);
    assert_eq!(entries[1]["status"], "complete");
    assert_eq!(entries[1]["steps"][0]["text"], "Working on first.");
    assert_eq!(entries[2]["text"], "and second");
    assert_eq!(entries[3]["status"], "streaming");
    assert_eq!(entries[3]["steps"][0]["text"], "Both done.");
    python_agrees(&session, "1d3b0814187d2819");
}

#[test]
fn a_turn_that_ends_right_after_absorbing_closes_on_its_reply() {
    let mut session = session("first");
    feed(
        &mut session,
        json!({"type": "response", "content": "Reply."}),
    );
    feed(
        &mut session,
        json!({"type": "prompt_injected", "prompts": [{"source": "user", "text": "late"}]}),
    );
    feed(&mut session, json!({"type": "done", "status": "complete"}));

    assert_eq!(kinds(&session), ["user", "assistant", "user"]);
    assert_eq!(transcript(&session)[1]["status"], "complete");
    python_agrees(&session, "7a171a9dfab61e04");
}

// S4

#[test]
fn a_cancelled_error_ends_the_turn_as_stopped() {
    let mut session = session("count");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t", "name": "bash"}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "one, two"}),
    );
    feed(
        &mut session,
        json!({"type": "error", "content": "Operation was cancelled.", "code": "cancelled"}),
    );
    feed(
        &mut session,
        json!({"type": "done", "model": "m", "status": "complete"}),
    );

    let projection = project(&session);
    assert_eq!(projection["turn"]["status"], "complete");
    assert_eq!(projection["turn"]["outcome"], "cancelled");
    assert_eq!(projection["errors"], json!([]));
    assert_eq!(
        kinds(&session),
        ["user", "assistant", "system:turn_stopped"]
    );
    let reply = &transcript(&session)[1];
    assert_eq!(reply["status"], "complete");
    assert_eq!(reply["steps"][0]["status"], "cancelled");
    assert_eq!(
        reply["steps"][1]["text"], "one, two",
        "no error text in the reply"
    );
    python_agrees(&session, "25cd8605123822c4");
}

#[test]
fn an_error_then_a_done_stays_an_error() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "Partial"}),
    );
    feed(
        &mut session,
        json!({"type": "error", "content": "Overloaded", "code": "agent_runtime_error"}),
    );
    feed(
        &mut session,
        json!({"type": "done", "model": "m", "status": "complete"}),
    );

    let projection = project(&session);
    assert_eq!(projection["turn"]["status"], "error");
    assert_eq!(projection["turn"]["outcome"], "error");
    assert_eq!(
        projection["errors"],
        json!([{"code": "agent_runtime_error", "text": "Overloaded"}])
    );
    let reply = &transcript(&session)[1];
    assert_eq!(reply["status"], "error");
    assert_eq!(
        reply["steps"],
        json!([{"kind": "response", "text": "Partial\n\n---\nError: Overloaded", "update": false}])
    );
    python_agrees(&session, "5bc960662f97512b");
}

#[test]
fn reply_text_after_an_error_stays_its_own_step_and_projects_as_the_python_block() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t", "name": "bash"}),
    );
    feed(
        &mut session,
        json!({"type": "error", "content": "Overloaded", "code": "agent_runtime_error"}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "Recovered."}),
    );

    let Some(Entry::Assistant(reply)) = session.transcript.get(1) else {
        panic!("a reply")
    };
    assert!(matches!(
        &reply.steps[1..],
        [Step::Error(error), Step::Text(text)] if error == "Overloaded" && text == "Recovered."
    ));
    assert_eq!(
        last_steps(&session)[1]["text"],
        "\n\n---\nError: OverloadedRecovered."
    );
    python_agrees(&session, "5ca723875f7c0443");
}

// S5

#[test]
fn a_rewind_cuts_back_over_a_run_of_user_messages() {
    let mut session = session("earlier");
    feed(
        &mut session,
        json!({"type": "response", "content": "Earlier reply."}),
    );
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    session.start_turn("ask", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "response", "content": "Partial."}),
    );
    feed(
        &mut session,
        json!({"type": "prompt_injected", "prompts": [
            {"source": "user", "text": "b1"},
            {"source": "user", "text": "b2"},
        ]}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "Refused."}),
    );
    assert_eq!(
        kinds(&session),
        [
            "user",
            "assistant",
            "user",
            "assistant",
            "user",
            "user",
            "assistant"
        ]
    );

    feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Rewound.", "removed": 3, "autonomous": false}),
    );

    assert_eq!(
        kinds(&session),
        [
            "user",
            "assistant",
            "user",
            "assistant",
            "system:turn_rewound"
        ]
    );
    let entries = transcript(&session);
    assert_eq!(entries[2]["text"], "ask");
    assert_eq!(entries[3]["steps"][0]["text"], "Partial.");
    python_agrees(&session, "30117a64012e4e2d");
}

#[test]
fn an_autonomous_rewind_cuts_nothing() {
    let mut session = session("earlier");
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    feed(
        &mut session,
        json!({"type": "response", "content": "Wakeup reply."}),
    );
    let before = kinds(&session);

    feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Rewound.", "autonomous": true}),
    );

    assert_eq!(
        kinds(&session),
        [before, vec!["system:turn_rewound".to_owned()]].concat()
    );
    python_agrees(&session, "cbfd3c0d3765fddf");
}

#[test]
fn a_rewind_stops_at_an_autonomous_turn() {
    let mut session = session("earlier");
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    feed(
        &mut session,
        json!({"type": "task_started", "task_id": "t", "prompt": "check the inbox"}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "Refused."}),
    );
    let before = kinds(&session);
    assert_eq!(before.last().map(String::as_str), Some("assistant"));

    feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Rewound."}),
    );

    assert_eq!(
        kinds(&session),
        [before, vec!["system:turn_rewound".to_owned()]].concat()
    );
    python_agrees(&session, "054ad367836d43d7");
}

// S6

#[test]
fn a_progress_update_never_merges_into_reply_text() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "Before."}),
    );
    feed(
        &mut session,
        json!({"type": "thinking", "content": "Checked ", "update": true}),
    );
    feed(
        &mut session,
        json!({"type": "thinking", "content": "the logs.", "update": true}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "After."}),
    );

    assert_eq!(
        last_steps(&session),
        [
            json!({"kind": "response", "text": "Before.", "update": false}),
            json!({"kind": "response", "text": "_Update (summary):_ Checked the logs.", "update": true}),
            json!({"kind": "response", "text": "After.", "update": false}),
        ]
    );
    let Some(Entry::Assistant(reply)) = session.transcript.get(1) else {
        panic!("a reply")
    };
    assert_eq!(reply.response_text(), "Before.After.");
    python_agrees(&session, "0d7d1849dcceaa43");
}

/// Claude 5.6 opens a thinking block with no text and sends the whole
/// summary at its end: the bar says Thinking, the transcript waits.
#[test]
fn thinking_with_no_text_yet_changes_the_phase_and_adds_no_step() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "First."}),
    );
    feed(&mut session, json!({"type": "thinking", "content": ""}));
    let reply = &project(&session)["transcript"][1];
    assert_eq!(reply["activity"]["phase"], "thinking");
    assert_eq!(
        last_steps(&session),
        [json!({"kind": "response", "text": "First.", "update": false})]
    );
    feed(
        &mut session,
        json!({"type": "thinking", "content": "Plan the search."}),
    );
    assert_eq!(
        last_steps(&session),
        [
            json!({"kind": "response", "text": "First.", "update": false}),
            json!({"kind": "thinking", "text": "Plan the search."}),
        ]
    );
}

#[test]
fn an_empty_progress_update_adds_nothing() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "Text."}),
    );
    feed(
        &mut session,
        json!({"type": "thinking", "content": "", "update": true}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": " More."}),
    );
    assert_eq!(
        last_steps(&session),
        [json!({"kind": "response", "text": "Text. More.", "update": false})]
    );
}

// S7

fn usage(session: &Session) -> Value {
    project(session)["session_usage"].clone()
}

#[test]
fn usage_accumulates_from_done_only() {
    let mut session = session("one");
    feed(
        &mut session,
        json!({"type": "context_usage", "total_tokens": 900, "context_limit": 1000}),
    );
    assert_eq!(
        project(&session)["context_stats"],
        json!({"total_tokens": 900, "context_limit": 1000}),
        "the occupancy was read"
    );
    assert_eq!(
        usage(&session),
        json!({"input": 0, "output": 0, "turns": 0, "per_model": {}}),
        "and is not usage"
    );

    feed(
        &mut session,
        json!({"type": "done", "model": "m1", "context_stats": {"input_tokens": 10, "output_tokens": 5}}),
    );
    session.start_turn("two", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "done", "model": "m2", "context_stats": {"input_tokens": 3, "output_tokens": 1}}),
    );
    assert_eq!(
        usage(&session),
        json!({"input": 13, "output": 6, "turns": 2, "per_model": {"m1": [10, 5], "m2": [3, 1]}})
    );
}

#[test]
fn a_done_the_server_did_not_record_adds_no_usage() {
    let mut session = session("one");
    feed(
        &mut session,
        json!({"type": "done", "model": "m", "context_stats": {"input_tokens": 10, "output_tokens": 5}}),
    );
    let recorded = usage(&session);
    session.start_turn("/help", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "done", "model": "m",
               "context_stats": {"input_tokens": 10, "output_tokens": 5, "turn_recorded": false}}),
    );
    assert_eq!(usage(&session), recorded);
}

#[test]
fn a_done_without_figures_adds_no_usage() {
    // A command answered without a turn. The Python client re-adds the
    // previous turn's figures here (D51).
    let mut session = session("one");
    feed(
        &mut session,
        json!({"type": "done", "model": "m", "context_stats": {"input_tokens": 10, "output_tokens": 5}}),
    );
    let recorded = usage(&session);
    session.start_turn("/status", Vec::new(), Duration::ZERO);
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    assert_eq!(usage(&session), recorded);
    assert_eq!(
        project(&session)["context_stats"],
        json!({"input_tokens": 10, "output_tokens": 5})
    );
}

#[test]
fn a_dispatched_done_updates_neither_context_model_nor_usage() {
    let mut session = session("one");
    feed(
        &mut session,
        json!({"type": "done", "model": "home", "context_stats": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}),
    );
    let before = project(&session);
    session.start_turn("@other hi", Vec::new(), Duration::ZERO);
    let elsewhere = json!({"thread_id": "thread-2", "title": "Other"});
    feed(
        &mut session,
        json!({"type": "dispatched", "target_thread_id": "thread-2", "dispatched_to": elsewhere}),
    );
    feed(
        &mut session,
        json!({"type": "context_usage", "total_tokens": 99, "dispatched_to": elsewhere}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "From there."}),
    );
    feed(
        &mut session,
        json!({"type": "done", "model": "away", "dispatched_to": elsewhere,
               "context_stats": {"input_tokens": 50, "output_tokens": 50, "total_tokens": 100}}),
    );

    let after = project(&session);
    for field in ["context_stats", "model", "session_usage"] {
        assert_eq!(after[field], before[field], "{field}");
    }
    assert_eq!(after["turn"]["status"], "complete");
    python_agrees(&session, "fb48c0b97d79cb59");
}

// S8

#[test]
fn compaction_inserts_a_notice_and_keeps_the_transcript() {
    let mut session = session("long work");
    feed(
        &mut session,
        json!({"type": "response", "content": "Old reply."}),
    );
    feed(
        &mut session,
        json!({"type": "compacting", "message": "Compacting..."}),
    );
    assert_eq!(project(&session)["turn"]["compacting"], "Compacting...");
    feed(
        &mut session,
        json!({"type": "compacted", "summary": "Earlier work.", "messages_removed": 4, "auto_resumed": true}),
    );

    // Everything before the notice is still there (D14) ...
    assert_eq!(session.transcript.len(), 4);
    assert!(
        matches!(&session.transcript[1], Entry::Assistant(reply) if reply.response_text() == "Old reply.")
    );
    assert!(matches!(
        &session.transcript[2],
        Entry::Notice(notice) if matches!(&notice.kind, NoticeKind::Compaction(c) if c.messages_removed == 4)
    ));
    assert_eq!(session.segment_start, 2);
    // ... output after it goes to the resumed reply, not the old one ...
    feed(
        &mut session,
        json!({"type": "response", "content": "Resumed."}),
    );
    let Some(Entry::Assistant(resumed)) = session.transcript.last() else {
        panic!("a resumed reply")
    };
    assert_eq!(resumed.response_text(), "Resumed.");
    assert!(
        matches!(&session.transcript[1], Entry::Assistant(reply) if reply.response_text() == "Old reply.")
    );
    // ... and the projection shows the working set the Python client keeps.
    assert_eq!(kinds(&session), ["system:compaction_notice", "assistant"]);
    let projection = project(&session);
    assert_eq!(projection["turn"]["compacting"], Value::Null);
    assert_eq!(
        projection["last_compaction"],
        json!({"summary": "Earlier work.", "messages_removed": 4, "auto_resumed": true})
    );
}

#[test]
fn a_compaction_that_does_not_resume_ends_the_turn() {
    let mut session = session("/compact");
    feed(
        &mut session,
        json!({"type": "compacted", "summary": "s", "auto_resumed": false}),
    );
    assert_eq!(session.turn.status, TurnStatus::Complete);
    feed(
        &mut session,
        json!({"type": "response", "content": "Next."}),
    );
    // A new reply after the notice; the pre-compaction one is untouched.
    assert_eq!(kinds(&session), ["system:compaction_notice", "assistant"]);
    assert!(matches!(&session.transcript[1], Entry::Assistant(reply) if reply.steps.is_empty()));
    python_agrees(&session, "8ca4a310572566d2");
}

// Sanitizing at the transcript boundary.

#[test]
fn server_text_is_cleaned_on_its_way_into_the_transcript() {
    let mut session = session("hi");
    let hostile = "red\u{1b}[31m text\u{202e}\r\n";
    feed(
        &mut session,
        json!({"type": "response", "content": hostile}),
    );
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "id\u{7}1", "name": "ba\u{1b}sh", "args": {"k\u{1b}": ["v\u{9b}"]}}),
    );
    feed(
        &mut session,
        json!({"type": "tool_result", "id": "id\u{7}1", "result": {"out": "x\u{1b}]8;;y"}}),
    );

    let steps = last_steps(&session);
    assert_eq!(steps[0]["text"], "red text\n");
    assert_eq!(
        steps.len(),
        2,
        "the result found its call by the exact id: {steps:?}"
    );
    assert_eq!(
        steps[1]["name"], "bah",
        "`ESC s` is a whole escape (save cursor)"
    );
    assert_eq!(steps[1]["args"], json!({"k": ["v"]}));
    assert_eq!(
        steps[1]["result"],
        json!({"out": "x"}),
        "an unterminated OSC runs to the end"
    );
    assert_eq!(steps[1]["status"], "success");
}

#[test]
fn an_escape_sequence_cut_across_two_chunks_cleans_as_if_whole() {
    let reply = "red\u{1b}[1;31mbold\u{1b}]8;;https://x\u{1b}\\link\u{1b}]8;;\u{1b}\\\r\nend";
    let chars: Vec<char> = reply.chars().collect();
    for (kind, update) in [("response", false), ("thinking", false), ("thinking", true)] {
        let text_of = |session: &Session| match &session.transcript[1] {
            Entry::Assistant(message) => match message.steps.as_slice() {
                [Step::Text(text) | Step::Thinking(text) | Step::Update(text)] => text.clone(),
                other => panic!("one step expected: {other:?}"),
            },
            other => panic!("a reply expected: {other:?}"),
        };
        let mut whole = session("hi");
        feed(
            &mut whole,
            json!({"type": kind, "content": reply, "update": update}),
        );
        assert_eq!(text_of(&whole), "redboldlink\nend", "{kind}");
        for cut in 0..=chars.len() {
            let head: String = chars[..cut].iter().collect();
            let tail: String = chars[cut..].iter().collect();
            let mut pieces = session("hi");
            feed(
                &mut pieces,
                json!({"type": kind, "content": head, "update": update}),
            );
            // An event that changes no step does not interrupt the text.
            feed(
                &mut pieces,
                json!({"type": "context_usage", "total_tokens": 5}),
            );
            feed(
                &mut pieces,
                json!({"type": kind, "content": tail, "update": update}),
            );
            assert_eq!(text_of(&pieces), text_of(&whole), "{kind} cut at {cut}");
        }
    }
}

#[test]
fn a_sequence_left_open_by_one_block_does_not_reach_into_the_next() {
    let mut session = session("hi");
    feed(
        &mut session,
        json!({"type": "response", "content": "a\u{1b}]0;"}),
    );
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t", "name": "bash"}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "b\u{7}c"}),
    );
    let steps = last_steps(&session);
    assert_eq!(steps[0]["text"], "a");
    assert_eq!(steps[2]["text"], "bc", "a new block starts clean");
}

// Token figures that do not fit.

#[test]
fn usage_saturates_instead_of_overflowing() {
    let mut session = session("one");
    for figures in [
        json!({"input_tokens": i64::MAX, "output_tokens": 1}),
        json!({"input_tokens": i64::MAX, "output_tokens": u64::MAX}),
        json!({"input_tokens": 1.0e300, "output_tokens": -1.0e300}),
    ] {
        feed(
            &mut session,
            json!({"type": "done", "model": "m", "context_stats": figures}),
        );
        session.start_turn("again", Vec::new(), Duration::ZERO);
    }
    assert_eq!(
        usage(&session),
        json!({"input": i64::MAX, "output": i64::MIN + i64::MAX, "turns": 3,
               "per_model": {"m": [i64::MAX, i64::MIN + i64::MAX]}}),
        "u64::MAX reads as i64::MAX, 1e300 as i64::MAX, -1e300 as i64::MIN"
    );
    feed(
        &mut session,
        json!({"type": "done", "model": "m", "context_stats": {"input_tokens": i64::MIN, "output_tokens": i64::MIN}}),
    );
    assert_eq!(usage(&session)["input"], json!(-1), "MAX + MIN");
    assert_eq!(usage(&session)["output"], json!(i64::MIN));
}

// Each pins a behavior a source mutation could break without any other test
// noticing.

#[test]
fn reply_text_after_a_removed_duplicate_call_is_not_joined_to_an_error() {
    // The duplicate call id removes the step between the error and "b":
    // the Python client had already started a new block for "b".
    let mut first = session("go");
    feed(&mut first, json!({"type": "response", "content": "a"}));
    feed(
        &mut first,
        json!({"type": "error", "content": "e", "code": "agent_runtime_error"}),
    );
    feed(
        &mut first,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    feed(&mut first, json!({"type": "response", "content": "b"}));
    feed(
        &mut first,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    let texts: Vec<Value> = last_steps(&first)
        .iter()
        .map(|step| step["text"].clone())
        .collect();
    assert_eq!(
        texts,
        [json!("a\n\n---\nError: e"), json!("b"), Value::Null]
    );
    python_agrees(&first, "63d94a8a2e70054a");

    // And an error is not joined to text it never followed.
    let mut other = session("go");
    feed(&mut other, json!({"type": "response", "content": "a"}));
    feed(
        &mut other,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    feed(
        &mut other,
        json!({"type": "error", "content": "e", "code": "agent_runtime_error"}),
    );
    feed(
        &mut other,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    assert_eq!(last_steps(&other).len(), 3);
    python_agrees(&other, "a593447dec3d6015");
}

#[test]
fn output_ends_a_compaction_in_progress() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "compacting", "message": "Compacting..."}),
    );
    assert_eq!(session.turn.compacting.as_deref(), Some("Compacting..."));
    python_agrees(&session, "298435ca98ed5f86");
    feed(&mut session, json!({"type": "response", "content": "x"}));
    assert_eq!(session.turn.compacting, None);
    python_agrees(&session, "ed23f246e2debd1f");
}

#[test]
fn an_announcement_that_arrives_twice_is_shown_once() {
    let mut session = session("go");
    for _ in 0..2 {
        feed(
            &mut session,
            json!({"type": "auth_prompt", "provider": "gh", "prompt_id": "p1", "event_id": "e1",
                   "request_code": "C1"}),
        );
    }
    assert_eq!(
        kinds(&session),
        ["user", "assistant", "system:provider_status"]
    );
    python_agrees(&session, "2c000c41a4c7e1cd");
}

#[test]
fn a_task_completion_adds_only_what_was_not_streamed() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "Hello"}),
    );
    feed(
        &mut session,
        json!({"type": "task_completed", "task_id": "k", "content": "Hello world"}),
    );
    assert_eq!(last_steps(&session)[0]["text"], "Hello world");
    python_agrees(&session, "4d8408fa54e7fd3d");
}

#[test]
fn an_artifact_attaches_to_its_tool_step() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    feed(
        &mut session,
        json!({"type": "tool_result", "id": "t1", "name": "bash", "result": "ok"}),
    );
    feed(
        &mut session,
        json!({"type": "workspace_artifact", "tool_call_id": "t1", "path": "/w/a.txt",
               "artifact": {"name": "a.txt", "mime_type": "text/plain", "size_bytes": 3}}),
    );
    assert_eq!(last_steps(&session)[0]["artifacts"], json!(["/w/a.txt"]));
    python_agrees(&session, "8a0e14554da81377");
}

#[test]
fn an_artifact_finds_its_tool_by_a_name_that_needed_cleaning() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash\u{7}"}),
    );
    feed(
        &mut session,
        json!({"type": "workspace_artifact", "tool_name": "bash\u{7}", "path": "/w/b.txt"}),
    );
    let steps = last_steps(&session);
    assert_eq!(steps[0]["name"], "bash");
    assert_eq!(steps[0]["artifacts"], json!(["/w/b.txt"]));
}

#[test]
fn attached_context_annotates_the_message_it_came_with() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "context_attached", "summary": "3 files"}),
    );
    assert_eq!(transcript(&session)[0]["context_summary"], "3 files");
    python_agrees(&session, "8efe422c52d8887b");
}

#[test]
fn a_tool_reload_during_a_reply_belongs_to_the_reply() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "tool_reload", "tools": ["a"], "ttl": "turn", "ttl_seconds": 60,
               "source": "skill", "skill_name": "s", "reason": "r"}),
    );
    assert_eq!(kinds(&session), ["user", "assistant"]);
    assert_eq!(
        transcript(&session)[1]["tool_reload"]["tools"],
        json!(["a"])
    );
    python_agrees(&session, "3ec52eab564fe0ac");
}

#[test]
fn an_event_for_another_thread_moves_the_session_there() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "x", "thread_id": "thread-2"}),
    );
    assert_eq!(session.thread_id.as_deref(), Some("thread-2"));
    python_agrees(&session, "3993ccf983ec9bf7");
}

#[test]
fn a_failed_tool_result_reads_as_an_error() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    feed(
        &mut session,
        json!({"type": "tool_result", "id": "t1", "name": "bash", "result": "no", "status": "failed"}),
    );
    assert_eq!(last_steps(&session)[0]["status"], "error");
    python_agrees(&session, "456f89b2aa6917d9");
}

#[test]
fn calls_without_an_id_stay_apart() {
    let mut session = session("go");
    for n in [1, 2] {
        feed(
            &mut session,
            json!({"type": "tool_call", "name": "bash", "args": {"n": n}}),
        );
    }
    feed(
        &mut session,
        json!({"type": "tool_result", "name": "bash", "result": "one"}),
    );
    let steps = last_steps(&session);
    assert_eq!(steps.len(), 2);
    assert_eq!(
        [&steps[0]["status"], &steps[1]["status"]],
        ["success", "running"]
    );
    python_agrees(&session, "7607688a6ba9a9ae");
}

#[test]
fn a_cancelled_done_cancels_the_running_tools() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    feed(&mut session, json!({"type": "done", "status": "cancelled"}));
    assert_eq!(last_steps(&session)[0]["status"], "cancelled");
    python_agrees(&session, "29abab79924de13c");
}

#[test]
fn an_autonomous_task_starts_with_no_running_tools() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash", "args": {"c": 1}}),
    );
    feed(
        &mut session,
        json!({"type": "task_started", "task_id": "k", "prompt": "tidy"}),
    );
    // Not matched to the earlier turn's call by name.
    feed(
        &mut session,
        json!({"type": "tool_result", "name": "bash", "result": "r"}),
    );
    assert_eq!(last_steps(&session)[0]["args"], json!({}));
    python_agrees(&session, "480e200899795c93");
}

#[test]
fn a_re_attach_frame_on_a_chat_stream_is_an_unknown_event() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "turn_attach", "turn_id": "t9", "state": "running", "last_seq": 4}),
    );
    assert_eq!(
        project(&session)["diagnostics"],
        json!([{"source_type": "turn_attach", "message": "Unknown stream event type: turn_attach"}])
    );
    python_agrees(&session, "deb65ee3c5da60e9");
}

// Seeds the differential streams (`differential.rs`) found in the settled
// prefix work.

#[test]
fn a_reply_opened_by_a_dispatch_streams() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "compacted", "summary": "s", "messages_removed": 3, "auto_resumed": false}),
    );
    feed(
        &mut session,
        json!({"type": "dispatched", "target_thread_id": "thread-2", "dispatched_to": {"thread_id": "thread-2"}}),
    );
    assert_eq!(session.turn.status, TurnStatus::Streaming);
    python_agrees(&session, "e697edbe9a5a84ee");
}

#[test]
fn output_after_an_error_stays_live_until_an_absorbed_message_closes_it() {
    let mut session = session("go");
    feed(&mut session, json!({"type": "response", "content": "a"}));
    feed(
        &mut session,
        json!({"type": "error", "content": "e", "code": "agent_runtime_error"}),
    );
    feed(&mut session, json!({"type": "response", "content": "b"}));
    feed(
        &mut session,
        json!({"type": "prompt_injected", "prompts": [{"source": "user", "text": "more", "prompt_id": "p9"}]}),
    );
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    assert_eq!(transcript(&session)[1]["status"], "complete");
    python_agrees(&session, "8b9562e09008ff23");
}

#[test]
fn an_artifact_before_any_reply_opens_one_and_the_turn_streams() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    feed(
        &mut session,
        json!({"type": "workspace_artifact", "tool_call_id": "t1", "path": "/w/a.txt", "artifact": {"name": "a.txt"}}),
    );
    assert_eq!(kinds(&session), ["assistant"]);
    assert_eq!(session.turn.status, TurnStatus::Streaming);
    python_agrees(&session, "78d8991a4db7dcbb");
}

#[test]
fn a_task_completion_after_an_absorbed_message_opens_a_new_reply() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "Hello"}),
    );
    feed(&mut session, json!({"type": "done", "model": "m"}));
    feed(
        &mut session,
        json!({"type": "prompt_injected", "prompts": [{"source": "user", "text": "more", "prompt_id": "p9"}]}),
    );
    feed(
        &mut session,
        json!({"type": "task_completed", "task_id": "k", "content": "Hello"}),
    );
    assert_eq!(kinds(&session), ["user", "assistant", "user", "assistant"]);
    assert_eq!(
        last_steps(&session)[0]["text"],
        "Hello",
        "said again, below the message"
    );
    python_agrees(&session, "e9e8b442ec2845c4");
}

#[test]
fn a_live_context_reading_says_how_the_trigger_is_stated() {
    let mut session = session("go");
    let reading = json!({"total_tokens": 10, "context_limit": 1000,
                         "compact_trigger_tokens": 800, "compact_threshold_mode": "percentage"});
    let mut payload = reading.clone();
    payload["type"] = json!("context_usage");
    feed(&mut session, payload);
    assert_eq!(project(&session)["context_stats"], reading);
}

#[test]
fn a_negative_context_reading_is_ignored() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "context_usage", "total_tokens": 10, "context_limit": 1000}),
    );
    feed(
        &mut session,
        json!({"type": "context_usage", "total_tokens": -5, "context_limit": 2000}),
    );
    assert_eq!(
        project(&session)["context_stats"],
        json!({"total_tokens": 10, "context_limit": 1000})
    );
    python_agrees(&session, "ec1b5aaa0274b67e");
}

#[test]
fn a_second_removed_call_keeps_the_shifted_blocks_apart() {
    let mut session = session("go");
    for payload in [
        json!({"type": "tool_call", "id": "t0", "name": "bash"}),
        json!({"type": "response", "content": "a"}),
        json!({"type": "error", "content": "e", "code": "agent_runtime_error"}),
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
        json!({"type": "response", "content": "b"}),
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
        json!({"type": "tool_call", "id": "t0", "name": "bash"}),
    ] {
        feed(&mut session, payload);
    }
    let steps = last_steps(&session);
    assert_eq!(steps[0]["text"], "a\n\n---\nError: e");
    assert_eq!(steps[1]["text"], "b", "still its own block after t0 moved");
    python_agrees(&session, "8986bf30be2e5e86");
}

// A delta continues the cleaning state of the step the previous delta went
// into, and only that step's. A task's completion text can open a step no
// delta opened, so these three reach a step whose place an earlier stream
// once held: in a reply that took a rewound reply's place, in another reply,
// and later in the same reply.
#[test]
fn a_reply_after_a_rewind_starts_its_cleaning_afresh() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "x\u{1b}["}),
    );
    feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Rewound.", "removed": 2, "autonomous": false}),
    );
    feed(
        &mut session,
        json!({"type": "task_completed", "task_id": "k", "content": "Z"}),
    );
    feed(&mut session, json!({"type": "response", "content": "1mY"}));
    assert_eq!(
        last_steps(&session)[0]["text"],
        "Z1mY",
        "the cut reply's open sequence does not reach the reply that took its place"
    );
    python_agrees(&session, "e7b13692c7b02a56");
}

#[test]
fn another_reply_starts_its_cleaning_afresh() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "x\u{1b}["}),
    );
    feed(
        &mut session,
        json!({"type": "prompt_injected", "prompts": [{"source": "user", "text": "more", "prompt_id": "p9"}]}),
    );
    feed(
        &mut session,
        json!({"type": "task_completed", "task_id": "k", "content": "Z"}),
    );
    feed(&mut session, json!({"type": "response", "content": "1mY"}));
    assert_eq!(kinds(&session), ["user", "assistant", "user", "assistant"]);
    assert_eq!(last_steps(&session)[0]["text"], "Z1mY");
}

#[test]
fn a_later_block_of_the_same_reply_starts_its_cleaning_afresh() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "response", "content": "x\u{1b}["}),
    );
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash"}),
    );
    feed(
        &mut session,
        json!({"type": "task_completed", "task_id": "k", "content": "x more"}),
    );
    feed(&mut session, json!({"type": "response", "content": "1mY"}));
    let steps = last_steps(&session);
    assert_eq!(steps[0]["text"], "x");
    assert_eq!(steps[2]["text"], " more1mY");
}

#[test]
fn a_token_figure_with_a_fraction_counts_as_none() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "done", "model": "m", "context_stats": {"input_tokens": 1.5, "output_tokens": 2.0}}),
    );
    assert_eq!(
        usage(&session),
        json!({"input": 0, "output": 2, "turns": 1, "per_model": {"m": [0, 2]}}),
        "Python's _safe_int reads 1.5 as 0 and 2.0 as 2"
    );
    python_agrees(&session, "3ea864f2e125b83e");
}
