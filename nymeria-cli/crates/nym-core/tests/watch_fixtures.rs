//! The watch fixtures at the repo root (`conformance/cli/watch/`, the
//! README's Watch section): turns recorded on a dev stack by a client that
//! did not start them. Each is opened mid-turn through the watch machine,
//! drawn from its history cut at the anchor, and its attach stream reduced
//! through `turn::Rejoin::watch` and the reducer, to the projection the
//! Python reducer gives (plan-m5 W1 to W3, W8). New scenarios are picked up
//! without touching this file.

mod common;

use std::path::{Path, PathBuf};
use std::time::Duration;

use nym_core::anchor::{Anchors, trim_after};
use nym_core::event::Event;
use nym_core::history::session_from_history;
use nym_core::projection::{digest, project};
use nym_core::state::Session;
use nym_core::turn::{AttachEnd, Rejoin, Step};
use nym_core::watch::{Effect, FeedEvent, StandIn, Status, TurnView, Watch};
use serde_json::Value;

use common::{read_json, stream_line};

const THREAD: &str = "thread-1";

struct Scenario {
    id: String,
    status: Value,
    history: Value,
    feed: Vec<String>,
    attach: Vec<String>,
    expected: Value,
}

fn watch_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../conformance/cli/watch")
}

fn lines(path: &Path) -> Vec<String> {
    std::fs::read_to_string(path)
        .unwrap_or_else(|error| panic!("{}: {error}", path.display()))
        .split('\n')
        .filter(|line| !line.is_empty())
        .map(|line| stream_line(line).payload)
        .collect()
}

fn scenarios() -> Vec<Scenario> {
    let mut dirs: Vec<PathBuf> = std::fs::read_dir(watch_dir())
        .expect("the corpus at conformance/cli/watch")
        .map(|entry| entry.expect("a directory entry").path())
        .filter(|path| path.join("meta.json").is_file())
        .collect();
    dirs.sort();
    assert!(dirs.len() >= 2, "both recorded scenarios: {dirs:?}");
    dirs.iter()
        .map(|dir| Scenario {
            id: read_json(&dir.join("meta.json"))["id"]
                .as_str()
                .expect("an id")
                .to_owned(),
            status: read_json(&dir.join("status.json")),
            history: read_json(&dir.join("history.json")),
            feed: lines(&dir.join("feed.jsonl")),
            attach: lines(&dir.join("attach.jsonl")),
            expected: read_json(&dir.join("expected.json")),
        })
        .collect()
}

/// The status block as the session hands it to the watcher.
fn status(scenario: &Scenario) -> Status {
    let turn = &scenario.status["turn"];
    let text = |key: &str| turn[key].as_str().unwrap_or_default().to_owned();
    Status {
        turn: Some(TurnView {
            turn_id: text("turn_id"),
            live: text("state") == "live",
            last_seq: turn["last_seq"].as_u64().unwrap_or(0),
            truncated: turn["truncated"].as_bool().unwrap_or(false),
            anchor: turn["user_message_id"].as_str().map(str::to_owned),
            autonomous: text("holder_kind") == "autonomous",
            source_label: text("source_label"),
        }),
    }
}

fn anchor(scenario: &Scenario) -> String {
    scenario.status["turn"]["user_message_id"]
        .as_str()
        .expect("an anchor")
        .to_owned()
}

/// The entries of the history before the turn's anchor: the screen of a
/// client that had the thread open when the turn began.
fn before_the_turn(scenario: &Scenario) -> Value {
    let anchor = anchor(scenario);
    let messages = scenario.history["messages"].as_array().expect("messages");
    let at = messages
        .iter()
        .position(|entry| entry["message_id"].as_str() == Some(anchor.as_str()))
        .expect("the anchor in the history");
    Value::Array(messages[..at].to_vec())
}

/// Opens the thread mid-turn: the effects of the load's answer.
fn open(scenario: &Scenario, history: &Value) -> (Watch, Vec<Effect>) {
    let mut watch = Watch::new();
    watch.feed_up();
    let effects = watch.open(THREAD);
    let [Effect::Load { ticket }] = effects[..] else {
        panic!("{}: {effects:?}", scenario.id)
    };
    let effects = watch.loaded(ticket, Some(status(scenario)), &Anchors::of(history));
    (watch, effects)
}

fn first_difference(expected: &Value, actual: &Value) -> String {
    let (Some(want), Some(got)) = (expected.as_object(), actual.as_object()) else {
        return format!("expected {expected}, got {actual}");
    };
    want.keys()
        .chain(got.keys())
        .find(|key| want.get(*key) != got.get(*key))
        .map_or_else(String::new, |key| {
            format!(
                "{key}: expected {:?}, got {:?}",
                want.get(key),
                got.get(key)
            )
        })
}

#[test]
fn a_thread_opened_mid_turn_reduces_its_attach_stream_to_the_expected_projection() {
    for scenario in scenarios() {
        let id = &scenario.id;
        let expected = &scenario.expected;
        let turn_id = scenario.status["turn"]["turn_id"].as_str().expect("a turn");
        let (_, effects) = open(&scenario, &scenario.history);
        let [
            Effect::Show {
                trim_at: Some(trim_at),
            },
            Effect::Attach {
                turn_id: attached,
                stand_in,
                ..
            },
        ] = &effects[..]
        else {
            panic!("{id}: {effects:?}")
        };
        assert_eq!(
            trim_at,
            expected["trim_at"].as_str().expect("trim_at"),
            "{id}"
        );
        assert_eq!(attached, turn_id, "{id}");

        let trimmed = trim_after(&scenario.history, trim_at).expect("the anchor is in the history");
        let mut session: Session = session_from_history(&trimmed, Some(THREAD));
        match (stand_in, &expected["stand_in"]) {
            (StandIn::Nothing, Value::Null) => {}
            (StandIn::Marker(marker), want) => {
                let Event::TaskStarted { prompt, .. } = &marker.event else {
                    panic!("{id}: the marker is a task_started")
                };
                assert_eq!(Some(prompt.as_str()), want["prompt"].as_str(), "{id}");
                session.apply(marker, Duration::ZERO);
            }
            (other, want) => panic!("{id}: stand-in {other:?}, expected {want}"),
        }
        let start = project(&session);
        assert_eq!(
            digest(&start),
            expected["start_digest"],
            "{id}: start: {}",
            first_difference(&expected["start"], &start)
        );

        let (mut rejoin, first) = Rejoin::watch(THREAD, turn_id, "http://conformance.invalid");
        assert_eq!(
            first,
            Step::Attach {
                turn_id: turn_id.to_owned(),
                from_seq: 0
            }
        );
        let digests = expected["line_digests"].as_array().expect("line_digests");
        assert_eq!(
            digests.len(),
            scenario.attach.len(),
            "{id}: one digest a line"
        );
        for (index, (payload, want)) in scenario.attach.iter().zip(digests).enumerate() {
            if let Some(parsed) = rejoin.accept(payload) {
                session.apply(&parsed, Duration::ZERO);
            }
            assert_eq!(
                &digest(&project(&session)),
                want,
                "{id}: after line {}",
                index + 1
            );
        }
        assert_eq!(
            rejoin.attach_ended(AttachEnd::Clean),
            Step::Finished,
            "{id}: it ended"
        );
        let last = project(&session);
        assert_eq!(
            digest(&last),
            expected["final_digest"],
            "{id}: final: {}",
            first_difference(&expected["final"], &last)
        );
        assert_eq!(last, expected["final"], "{id}");
    }
}

#[test]
fn the_recorded_feed_of_a_turn_begun_while_watching_attaches_it_once() {
    for scenario in scenarios() {
        let id = &scenario.id;
        let before = before_the_turn(&scenario);
        let mut watch = Watch::new();
        watch.feed_up();
        let [Effect::Load { ticket }] = watch.open(THREAD)[..] else {
            panic!("{id}")
        };
        let shown = watch.loaded(ticket, Some(Status::default()), &Anchors::of(&before));
        assert_eq!(shown, [Effect::Show { trim_at: None }], "{id}");
        let mut attached = Vec::new();
        for payload in &scenario.feed {
            let item = FeedEvent::read(payload).expect("a feed event");
            let effects = watch.feed(&item);
            match &effects[..] {
                [] => {}
                [Effect::Look { ticket, .. }] if attached.is_empty() => {
                    // The status answers with the live turn, as recorded.
                    attached = watch.looked(*ticket, Some(status(&scenario)));
                }
                other => panic!("{id}: {payload}: {other:?}"),
            }
        }
        let [
            Effect::Attach {
                turn_id, stand_in, ..
            },
        ] = &attached[..]
        else {
            panic!("{id}: {attached:?}")
        };
        assert_eq!(
            Some(turn_id.as_str()),
            scenario.status["turn"]["turn_id"].as_str(),
            "{id}"
        );
        let turn = &scenario.status["turn"];
        let anchor_entry = scenario.history["messages"]
            .as_array()
            .expect("messages")
            .iter()
            .find(|entry| entry["message_id"].as_str() == Some(anchor(&scenario).as_str()))
            .expect("the anchor entry")
            .clone();
        match stand_in {
            StandIn::Echo(text) => {
                assert_eq!(turn["holder_kind"], "user", "{id}");
                assert_eq!(
                    Some(text.as_str()),
                    anchor_entry["content"].as_str(),
                    "{id}"
                );
            }
            StandIn::Marker(marker) => {
                assert_eq!(turn["holder_kind"], "autonomous", "{id}");
                assert_eq!(anchor_entry["hidden"], true, "{id}: a hidden wakeup");
                let Event::TaskStarted { prompt, .. } = &marker.event else {
                    panic!("{id}")
                };
                assert_eq!(Some(prompt.as_str()), turn["source_label"].as_str(), "{id}");
            }
            StandIn::Nothing => panic!("{id}: the screen does not end at the anchor"),
        }
    }
}
