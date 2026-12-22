//! What `nym -m` writes, in both formats, against what the Python
//! client's `OneshotRenderer` writes for the same stream.
//!
//! The reference is in the corpus, beside each fixture's stream:
//! `oneshot-json.jsonl` (the `--format json` lines exactly as printed) and
//! `oneshot-plain.json` (`{stdout, stderr}` of the plain format), both
//! written by `conformance/cli/tools/exporter.py`. JSON mode adds one `done`
//! line where Python's output had none last (D49); plain mode matches byte
//! for byte (it is cleaned, D53, and no fixture holds a character cleaning
//! removes).

use nym_core::event::{Parsed, parse};
use nym_core::oneshot::{OneShotJson, OneShotPlain, PlainOutput, json_object, line};
use nym_core::turn::{Ending, StreamEnd, TurnStream};
use nym_testkit::corpus::{self, Fixture};
use serde_json::{Value, json};

/// Every event a request's stream yields, as the binary would see them:
/// the turn protocol over the payloads, then its ending.
fn events(thread_id: &str, payloads: &[String]) -> Vec<Parsed> {
    let mut protocol = TurnStream::new(thread_id);
    let mut out: Vec<Parsed> = payloads
        .iter()
        .filter_map(|payload| protocol.accept(payload))
        .collect();
    match protocol.finish(StreamEnd::Clean) {
        Ending::Finished => {}
        Ending::LocalDone(done) => out.push(done),
        Ending::Recover { .. } => {
            out.push(protocol.turn_lost(corpus::BASE_URL, "ended without a terminal event"));
        }
    }
    out
}

/// The `--format json` lines for a stream.
fn run(thread_id: &str, payloads: &[String]) -> Vec<String> {
    let mut mapping = OneShotJson::new();
    let mut out: Vec<String> = events(thread_id, payloads)
        .iter()
        .filter_map(|parsed| mapping.event(parsed))
        .map(|object| line(&object))
        .collect();
    out.extend(mapping.finish().as_ref().map(line));
    out
}

/// The plain format's stdout and stderr for a stream.
fn run_plain(thread_id: &str, payloads: &[String]) -> PlainOutput {
    let mut mapping = OneShotPlain::new();
    let mut out = PlainOutput::default();
    let mut outputs: Vec<PlainOutput> = events(thread_id, payloads)
        .iter()
        .map(|parsed| mapping.event(parsed))
        .collect();
    outputs.push(mapping.finish());
    for output in outputs {
        out.stdout.push_str(&output.stdout);
        out.stderr.push_str(&output.stderr);
    }
    out
}

/// A file the exporter generates beside a fixture's stream.
fn generated(fixture: &Fixture, name: &str) -> String {
    std::fs::read_to_string(fixture.dir.join(name)).unwrap_or_else(|error| {
        panic!(
            "{}/{name}: {error}; regenerate with python3 conformance/cli/tools/exporter.py --write {}",
            fixture.id, fixture.id
        )
    })
}

fn is_done(line: &str) -> bool {
    serde_json::from_str::<Value>(line).is_ok_and(|object| object["type"] == "done")
}

fn fixture_payloads(fixture: &Fixture) -> Vec<String> {
    fixture
        .lines
        .iter()
        .map(|line| line.payload.clone())
        .collect()
}

#[test]
fn every_fixture_prints_what_the_python_client_prints_then_a_done() {
    let mut problems = Vec::new();
    for fixture in corpus::streams() {
        let text = generated(&fixture, "oneshot-json.jsonl");
        let python: Vec<&str> = text.lines().collect();
        let rust = run(fixture.request("thread_id"), &fixture_payloads(&fixture));
        for (index, want) in python.iter().enumerate() {
            match rust.get(index) {
                Some(got) if got == want => {}
                got => problems.push(format!(
                    "{}: line {}: expected {want}, got {got:?}",
                    fixture.id,
                    index + 1
                )),
            }
        }
        // The one addition: a done when the Python client's output had none last.
        let extra = usize::from(!python.last().copied().is_some_and(is_done));
        if rust.len() != python.len() + extra || !rust.last().is_some_and(|last| is_done(last)) {
            problems.push(format!(
                "{}: expected the Python lines plus {extra} done, got {} lines ending {:?}",
                fixture.id,
                rust.len(),
                rust.last()
            ));
        }
    }
    assert!(problems.is_empty(), "{}", problems.join("\n"));
}

#[test]
fn every_fixture_writes_what_the_python_client_writes_in_plain_format() {
    let mut problems = Vec::new();
    for fixture in corpus::streams() {
        let python: Value =
            serde_json::from_str(&generated(&fixture, "oneshot-plain.json")).expect("JSON");
        let rust = run_plain(fixture.request("thread_id"), &fixture_payloads(&fixture));
        for (stream, got) in [("stdout", &rust.stdout), ("stderr", &rust.stderr)] {
            if python[stream].as_str() != Some(got.as_str()) {
                problems.push(format!(
                    "{}: {stream}: expected {}, got {got:?}",
                    fixture.id, python[stream]
                ));
            }
        }
    }
    assert!(problems.is_empty(), "{}", problems.join("\n"));
}

fn payload(value: &Value) -> String {
    value.to_string()
}

#[test]
fn a_cut_stream_prints_the_lost_turn_then_an_error_done() {
    let out = run(
        "thread-1",
        &[
            payload(&json!({"type": "turn_started", "turn_id": "t1", "seq": 1})),
            payload(&json!({"type": "response", "content": "Hel", "seq": 2})),
        ],
    );
    assert_eq!(
        out,
        [
            r#"{"type": "response", "content": "Hel"}"#,
            concat!(
                r#"{"type": "error", "content": "Lost connection while this reply was streaming and could not "#,
                r#"rejoin it. The turn may still finish on the server; its result is saved to the thread "#,
                r#"history.", "code": "turn_lost"}"#
            ),
            r#"{"type": "done", "model": "", "status": "error", "dispatched_to": {}}"#,
        ]
    );
}

#[test]
fn a_stop_without_a_done_ends_on_a_cancelled_done() {
    let out = run(
        "thread-1",
        &[
            payload(&json!({"type": "turn_started", "turn_id": "t1"})),
            payload(
                &json!({"type": "error", "content": "Operation was cancelled.", "code": "cancelled"}),
            ),
        ],
    );
    assert_eq!(
        out.last().map(String::as_str),
        Some(r#"{"type": "done", "model": "", "status": "cancelled", "dispatched_to": {}}"#)
    );
}

#[test]
fn a_wire_done_is_not_repeated() {
    let out = run(
        "thread-1",
        &[
            payload(&json!({"type": "error", "content": "boom", "code": "agent_runtime_error"})),
            payload(&json!({"type": "done", "model": "m", "status": "complete"})),
        ],
    );
    assert_eq!(out.len(), 2);
    assert_eq!(
        out[1],
        r#"{"type": "done", "model": "m", "status": "complete", "dispatched_to": {}}"#
    );
}

#[test]
fn a_stream_with_nothing_printable_still_ends_on_a_done() {
    let out = run(
        "thread-1",
        &[payload(
            &json!({"type": "context_usage", "total_tokens": 5}),
        )],
    );
    assert_eq!(
        out,
        [r#"{"type": "done", "model": "", "status": "complete", "dispatched_to": {}}"#]
    );
}

fn object(value: Value) -> Option<Value> {
    json_object(&parse(&value.to_string(), Some("thread-1")).expect("a payload"))
}

#[test]
fn shapes_follow_oneshot_py() {
    // Empty text prints nothing; a progress update says so; reasoning does not.
    assert_eq!(object(json!({"type": "response", "content": ""})), None);
    assert_eq!(object(json!({"type": "thinking", "content": ""})), None);
    assert_eq!(
        object(json!({"type": "thinking", "content": "note", "update": true})),
        Some(json!({"type": "thinking", "content": "note", "update": true}))
    );
    assert_eq!(
        object(json!({"type": "thinking", "content": "hmm"})),
        Some(json!({"type": "thinking", "content": "hmm"}))
    );
    // A result without a status is a success; extra wire fields are dropped.
    assert_eq!(
        object(
            json!({"type": "tool_result", "id": "c1", "name": "bash", "result": {"ok": 1}, "duration_ms": 3})
        ),
        Some(
            json!({"type": "tool_result", "id": "c1", "name": "bash", "result": {"ok": 1}, "status": "success"})
        )
    );
    // An error without content says so the way the Python client does.
    assert_eq!(
        object(json!({"type": "error", "code": "x"})),
        Some(json!({"type": "error", "content": "Unknown error", "code": "x"}))
    );
    // Events the Python mapping has no shape for print nothing.
    for silent in [
        json!({"type": "llm_call_started"}),
        json!({"type": "compacted", "summary": "s"}),
        json!({"type": "not_a_real_event"}),
        json!({"type": "prompt_queued", "prompt_id": "p"}),
    ] {
        assert_eq!(object(silent.clone()), None, "{silent}");
    }
}

#[test]
fn a_line_is_python_json_dumps() {
    let value = json!({"type": "response", "content": "é \"q\" \u{1}\n", "n": [1.0, 1e-7, 10]});
    // python3 -c 'import json;print(json.dumps({"type":"response","content":"é \"q\" \x01\n",
    //   "n":[1.0,1e-7,10]},ensure_ascii=False))'
    assert_eq!(
        line(&value),
        r#"{"type": "response", "content": "é \"q\" \u0001\n", "n": [1.0, 1e-07, 10]}"#
    );
}

fn payloads(values: &[Value]) -> Vec<String> {
    values.iter().map(Value::to_string).collect()
}

// The expected strings below are what Python's OneshotRenderer (plain,
// verbose) writes for the same payloads.

#[test]
fn plain_progress_updates_are_labelled_paragraphs_on_stdout() {
    let out = run_plain(
        "t1",
        &payloads(&[
            json!({"type": "response", "content": "Working"}),
            json!({"type": "thinking", "content": "Checked ", "update": true}),
            json!({"type": "thinking", "content": "the logs.", "update": true}),
            json!({"type": "response", "content": "Done."}),
        ]),
    );
    assert_eq!(
        out.stdout,
        "Working\n\n_Update (summary):_ Checked the logs.\n\nDone.\n"
    );
    assert_eq!(out.stderr, "");
}

#[test]
fn plain_update_spacing_follows_what_stdout_holds() {
    // No blank line before a note when stdout ended a line; any event
    // other than more of the note closes it, a done included.
    let out = run_plain(
        "t1",
        &payloads(&[
            json!({"type": "response", "content": "Line.\n"}),
            json!({"type": "thinking", "content": "note", "update": true}),
            json!({"type": "done"}),
            json!({"type": "response", "content": "after"}),
        ]),
    );
    assert_eq!(out.stdout, "Line.\n_Update (summary):_ noteafter\n");
}

#[test]
fn plain_stderr_lines_follow_oneshot_py() {
    let mut mapping = OneShotPlain::new();
    let mut stderr = String::new();
    for payload in payloads(&[
        json!({"type": "dispatched", "target_thread_id": "t2"}),
        json!({"type": "dispatched"}),
        json!({"type": "thinking", "content": "hmm"}),
        json!({"type": "thinking", "content": ""}),
        json!({"type": "tool_call", "id": "a", "name": "bash"}),
        json!({"type": "tool_result", "id": "a", "name": "bash", "status": "error", "result": "x".repeat(130)}),
        json!({"type": "tool_result", "id": "a", "name": "bash", "result": ""}),
        json!({"type": "error", "content": "", "code": "agent_runtime_error"}),
        json!({"type": "error", "content": "boom"}),
    ]) {
        let output = mapping.event(&parse(&payload, Some("t1")).expect("payload"));
        assert_eq!(output.stdout, "");
        stderr.push_str(&output.stderr);
    }
    assert_eq!(
        stderr,
        format!(
            "[dispatched] t2\n[dispatched] thread\n[thinking] hmm\n> bash\n< bash (error) {}\n< bash \n\
             Error: agent_runtime_error\nError: boom\n",
            "x".repeat(120)
        )
    );
    assert!(mapping.failed());
    assert_eq!(
        mapping.finish(),
        PlainOutput::default(),
        "stdout never opened a line"
    );
}

#[test]
fn plain_output_is_cleaned_where_json_output_is_raw() {
    let hostile = "red\u{1b}[31m\u{202e}\r\n";
    let reply = json!({"type": "response", "content": hostile});
    let result = json!({"type": "tool_result", "id": "a", "name": "ba\u{7}sh", "result": hostile});
    let plain = run_plain("t1", &payloads(&[reply.clone(), result.clone()]));
    assert_eq!(plain.stdout, "red\n");
    assert_eq!(plain.stderr, "< bash red\n\n");
    // JSON mode reports what the server sent; JSON escaping keeps it inert.
    let json_lines = run("t1", &payloads(&[reply, result]));
    assert_eq!(
        json_lines[0],
        "{\"type\": \"response\", \"content\": \"red\\u001b[31m\u{202e}\\r\\n\"}"
    );
    assert!(
        json_lines
            .iter()
            .all(|line| !line.chars().any(|c| c.is_control()))
    );
}
