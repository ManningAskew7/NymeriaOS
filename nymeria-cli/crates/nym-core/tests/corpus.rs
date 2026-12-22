//! The reducer, and the state half of `PLAN.md` behavior 19 (a resumed
//! thread is what the live session was), against the shared corpus at the
//! repo root (`conformance/cli/`, whose README is the contract).
//!
//! Every fixture directory is replayed the way the exporter replays it for
//! the Python client: the user's message is echoed, each payload goes
//! through the turn protocol and the reducer, the digest of the projection
//! is taken after every line, and whatever the protocol does once the body
//! has ended (a local `done`, a `turn_lost`) lands in `final` only. A
//! fixture with a `history.json` must also load into `history_final`.
//! New fixtures are picked up without touching this file.

use std::fmt::Write as _;
use std::time::Duration;

use nym_core::history::session_from_history;
use nym_core::projection::{PROJECTION_VERSION, digest, project};
use nym_core::pyjson;
use nym_core::state::Session;
use nym_core::turn::{Ending, StreamEnd, TurnStream};
use nym_testkit::corpus::{self, Fixture};
use serde_json::Value;

struct Replay {
    start: Value,
    after_line: Vec<Value>,
    last: Value,
}

fn replay(fixture: &Fixture) -> Replay {
    let thread_id = fixture.request("thread_id");
    let mut session = Session::new(Some(thread_id.to_owned()));
    session.start_turn(fixture.request("message"), Vec::new(), Duration::ZERO);
    let start = project(&session);
    let mut protocol = TurnStream::new(thread_id);
    let mut clock = Duration::ZERO;
    let mut after_line = Vec::new();
    for line in &fixture.lines {
        clock += Duration::from_millis(line.delay_ms);
        if let Some(parsed) = protocol.accept(&line.payload) {
            session.apply(&parsed, clock);
        }
        after_line.push(project(&session));
    }
    match protocol.finish(StreamEnd::Clean) {
        Ending::Finished => {}
        Ending::LocalDone(done) => {
            session.apply(&done, clock);
        }
        // A fixture is a closed recording: the exporter's status route says
        // the turn is gone, so re-attaching gives up at once.
        Ending::Recover { .. } => {
            session.apply(
                &protocol.turn_lost(
                    corpus::BASE_URL,
                    "chat stream ended without a terminal event",
                ),
                clock,
            );
        }
    }
    Replay {
        start,
        after_line,
        last: project(&session),
    }
}

/// Field-level differences, one line each, as `path: expected X, got Y`.
fn diff(path: &str, expected: &Value, actual: &Value, out: &mut Vec<String>) {
    match (expected, actual) {
        (Value::Object(want), Value::Object(got)) => {
            let mut keys: Vec<&String> = want.keys().chain(got.keys()).collect();
            keys.sort();
            keys.dedup();
            for key in keys {
                let child = format!("{path}.{key}");
                match (want.get(key), got.get(key)) {
                    (Some(want), Some(got)) => diff(&child, want, got, out),
                    (Some(_), None) => out.push(format!("{child}: missing")),
                    (None, Some(got)) => out.push(format!("{child}: unexpected {}", short(got))),
                    (None, None) => {}
                }
            }
        }
        (Value::Array(want), Value::Array(got)) => {
            if want.len() != got.len() {
                out.push(format!(
                    "{path}: expected {} items, got {}",
                    want.len(),
                    got.len()
                ));
            }
            for (index, (want, got)) in want.iter().zip(got).enumerate() {
                diff(&format!("{path}[{index}]"), want, got, out);
            }
        }
        _ if pyjson::canonical(expected) != pyjson::canonical(actual) => {
            out.push(format!(
                "{path}: expected {}, got {}",
                short(expected),
                short(actual)
            ));
        }
        _ => {}
    }
}

fn short(value: &Value) -> String {
    let text = pyjson::canonical(value);
    if text.chars().count() > 200 {
        format!("{}...", text.chars().take(200).collect::<String>())
    } else {
        text
    }
}

fn check_stream(fixture: &Fixture, problems: &mut Vec<String>) {
    let id = &fixture.id;
    let expected = &fixture.expected;
    let run = replay(fixture);
    if digest(&run.start) != expected["start_digest"] {
        problems.push(format!(
            "{id}: start_digest: expected {}, got {} for {}",
            expected["start_digest"],
            digest(&run.start),
            short(&run.start)
        ));
    }
    let want: Vec<&str> = expected["line_digests"]
        .as_array()
        .expect("line_digests")
        .iter()
        .map(|digest| digest.as_str().expect("a digest"))
        .collect();
    if want.len() != run.after_line.len() {
        problems.push(format!(
            "{id}: {} line digests expected, {} lines replayed",
            want.len(),
            run.after_line.len()
        ));
    }
    // The first line that differs explains the rest; later ones are counted.
    let differing: Vec<usize> = (0..want.len().min(run.after_line.len()))
        .filter(|&index| digest(&run.after_line[index]) != want[index])
        .collect();
    if let Some(&index) = differing.first() {
        let mut report = format!(
            "{id}: line {} (of {} differing): digest expected {}, got {}\n  payload: {}\n  state after it: {}",
            index + 1,
            differing.len(),
            want[index],
            digest(&run.after_line[index]),
            fixture.lines[index]
                .payload
                .chars()
                .take(300)
                .collect::<String>(),
            short(&run.after_line[index]),
        );
        if index > 0 {
            let mut changes = Vec::new();
            diff(
                "",
                &run.after_line[index - 1],
                &run.after_line[index],
                &mut changes,
            );
            let _ = write!(
                report,
                "\n  what this line changed (before -> after): {}",
                changes.join("; ")
            );
        }
        problems.push(report);
    }
    let mut changes = Vec::new();
    diff("final", &expected["final"], &run.last, &mut changes);
    problems.extend(changes.into_iter().map(|change| format!("{id}: {change}")));
    if digest(&run.last) != expected["final_digest"] {
        problems.push(format!(
            "{id}: final_digest: expected {}, got {}",
            expected["final_digest"],
            digest(&run.last)
        ));
    }
}

fn check_history(fixture: &Fixture, history: &Value, problems: &mut Vec<String>) {
    let id = &fixture.id;
    let thread_id = fixture.request("thread_id");
    let loaded = project(&session_from_history(history, Some(thread_id)));
    let expected = &fixture.expected["history_final"];
    let mut changes = Vec::new();
    for field in ["transcript", "artifacts"] {
        diff(
            &format!("history_final.{field}"),
            &expected[field],
            &loaded[field],
            &mut changes,
        );
    }
    if changes.is_empty() {
        // The rest are the idle defaults of a loaded session.
        diff("history_final", expected, &loaded, &mut changes);
    }
    problems.extend(changes.into_iter().map(|change| format!("{id}: {change}")));
    if digest(&loaded) != fixture.expected["history_digest"] {
        problems.push(format!(
            "{id}: history_digest: expected {}, got {}",
            fixture.expected["history_digest"],
            digest(&loaded)
        ));
    }
}

fn fail_on(problems: &[String]) {
    assert!(
        problems.is_empty(),
        "{} problem(s):\n{}",
        problems.len(),
        problems.join("\n")
    );
}

#[test]
fn every_fixture_replays_to_its_expected_state() {
    let fixtures = corpus::streams();
    assert!(
        !fixtures.is_empty(),
        "no fixtures found in {}",
        corpus::path("streams").display()
    );
    let mut problems = Vec::new();
    for fixture in &fixtures {
        assert_eq!(
            fixture.expected["projection"], PROJECTION_VERSION,
            "{}: projection version",
            fixture.id
        );
        check_stream(fixture, &mut problems);
    }
    fail_on(&problems);
}

#[test]
fn every_history_loads_to_its_expected_state() {
    let fixtures = corpus::streams();
    let mut problems = Vec::new();
    let mut checked = 0;
    for fixture in &fixtures {
        match (&fixture.history, fixture.expected.get("history_final")) {
            (Some(history), Some(_)) => {
                check_history(fixture, history, &mut problems);
                checked += 1;
            }
            (None, None) => {}
            _ => problems.push(format!(
                "{}: history.json and history_final come together",
                fixture.id
            )),
        }
    }
    assert!(checked > 0, "no fixture carries a history.json");
    fail_on(&problems);
}

/// The digest itself, on the corpus's own data: Python's digest of each
/// expected object is reproduced from that object alone. This isolates the
/// canonical encoding (key order, escapes, float spelling) from the reducer.
#[test]
fn expected_objects_digest_as_python_digests_them() {
    let mut problems = Vec::new();
    for fixture in corpus::streams() {
        for (object, hash) in [
            ("final", "final_digest"),
            ("history_final", "history_digest"),
        ] {
            if let Some(value) = fixture.expected.get(object)
                && digest(value) != fixture.expected[hash]
            {
                problems.push(format!(
                    "{}: {hash}: expected {}, got {}",
                    fixture.id,
                    fixture.expected[hash],
                    digest(value)
                ));
            }
        }
    }
    fail_on(&problems);
}
