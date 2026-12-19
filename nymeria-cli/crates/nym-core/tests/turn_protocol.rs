//! The turn protocol of one chat request (the Python client's
//! `transport/api.py::_stream_request`): what reaches the reducer, and what
//! the end of the body means.

use nym_core::event::{Event, QueueKind};
use nym_core::turn::{Ending, StreamEnd, TURN_LOST_MESSAGE, TURN_REPLAY_GAP_MESSAGE, TurnStream};
use serde_json::{Value, json};

fn accept(protocol: &mut TurnStream, payload: Value) -> Option<Event> {
    protocol
        .accept(&payload.to_string())
        .map(|parsed| parsed.event)
}

fn started(turn_id: &str) -> TurnStream {
    let mut protocol = TurnStream::new("thread-1");
    assert_eq!(
        accept(
            &mut protocol,
            json!({"type": "turn_started", "turn_id": turn_id, "seq": 1})
        ),
        None
    );
    protocol
}

#[test]
fn turn_started_is_the_streams_identity_not_an_event() {
    let mut protocol = started("t1");
    assert!(matches!(
        accept(
            &mut protocol,
            json!({"type": "response", "content": "a", "seq": 2})
        ),
        Some(Event::Response { .. })
    ));
    assert_eq!(
        protocol.finish(StreamEnd::Clean),
        Ending::Recover {
            turn_id: Some("t1".to_owned()),
            from_seq: 2
        }
    );
}

#[test]
fn recovery_resumes_after_the_highest_seq_seen() {
    let mut protocol = started("t1");
    for seq in [5, 3, 9, 4] {
        accept(
            &mut protocol,
            json!({"type": "response", "content": "x", "seq": seq}),
        );
    }
    accept(
        &mut protocol,
        json!({"type": "response", "content": "no seq"}),
    );
    assert!(matches!(
        protocol.finish(StreamEnd::Dropped),
        Ending::Recover { from_seq: 9, .. }
    ));
}

#[test]
fn a_terminal_event_ends_the_turn_however_the_body_ends() {
    for terminal in [
        json!({"type": "done", "status": "complete"}),
        json!({"type": "error", "content": "boom"}),
    ] {
        for end in [StreamEnd::Clean, StreamEnd::Dropped] {
            let mut protocol = started("t1");
            assert!(accept(&mut protocol, terminal.clone()).is_some());
            assert_eq!(protocol.finish(end), Ending::Finished, "{terminal} {end:?}");
        }
    }
}

#[test]
fn a_clean_end_that_never_held_a_turn_is_finished() {
    // A command answered without a turn: no turn_started, no terminal.
    let mut protocol = TurnStream::new("thread-1");
    accept(&mut protocol, json!({"type": "response", "content": "ack"}));
    assert_eq!(protocol.finish(StreamEnd::Clean), Ending::Finished);
    // A dropped connection is recovered even so: the turn may be running.
    assert!(matches!(
        protocol.finish(StreamEnd::Dropped),
        Ending::Recover { turn_id: None, .. }
    ));
}

#[test]
fn only_prompt_queued_proves_a_queued_request() {
    let mut queued = started("t1");
    assert!(matches!(
        accept(
            &mut queued,
            json!({"type": "prompt_queued", "prompt_id": "p"})
        ),
        Some(Event::PromptQueue {
            kind: QueueKind::PromptQueued,
            ..
        })
    ));
    assert_eq!(queued.finish(StreamEnd::Clean), Ending::Finished);

    // The bare `queued` event also precedes lock handoffs that still make
    // this request the holder.
    let mut waited = started("t1");
    accept(&mut waited, json!({"type": "queued", "message": "waiting"}));
    assert!(matches!(
        waited.finish(StreamEnd::Clean),
        Ending::Recover { .. }
    ));
}

#[test]
fn a_dispatched_turn_ends_on_a_local_done() {
    let mut protocol = started("t1");
    let target = json!({"thread_id": "thread-2", "title": "Other"});
    accept(
        &mut protocol,
        json!({"type": "dispatched", "target_thread_id": "thread-2", "dispatched_to": target}),
    );
    accept(
        &mut protocol,
        json!({"type": "response", "content": "From there."}),
    );
    let Ending::LocalDone(done) = protocol.finish(StreamEnd::Clean) else {
        panic!("a local done")
    };
    assert_eq!(done.thread_id.as_deref(), Some("thread-1"));
    let Event::Done {
        status,
        dispatched_to,
        ..
    } = done.event
    else {
        panic!("a done event")
    };
    assert_eq!(status, "complete");
    assert_eq!(Value::Object(dispatched_to), target);
    // A dropped dispatched stream is still recovered.
    assert!(matches!(
        protocol.finish(StreamEnd::Dropped),
        Ending::Recover { .. }
    ));
}

#[test]
fn a_replay_gap_is_an_error_and_nothing_after_it_is_read() {
    let mut protocol = started("t1");
    let Some(Event::Error {
        content,
        code,
        details,
    }) = accept(
        &mut protocol,
        json!({"type": "turn_replay_gap", "turn_id": "t1", "seq": 4}),
    )
    else {
        panic!("an error")
    };
    assert_eq!(
        (content.as_str(), code.as_str()),
        (TURN_REPLAY_GAP_MESSAGE, "turn_replay_gap")
    );
    assert_eq!(details.get("turn_id"), Some(&json!("t1")));
    assert_eq!(
        accept(
            &mut protocol,
            json!({"type": "response", "content": "late"})
        ),
        None
    );
    assert_eq!(accept(&mut protocol, json!({"type": "done"})), None);
    assert_eq!(protocol.finish(StreamEnd::Clean), Ending::Finished);
    assert_eq!(protocol.finish(StreamEnd::Dropped), Ending::Finished);
}

#[test]
fn a_lost_turn_is_an_error_naming_where_it_was_lost() {
    let protocol = started("t1");
    let lost = protocol.turn_lost("http://host:8000", "connection reset");
    assert_eq!(lost.thread_id.as_deref(), Some("thread-1"));
    let Event::Error {
        content,
        code,
        details,
    } = lost.event
    else {
        panic!("an error")
    };
    assert_eq!(
        (content.as_str(), code.as_str()),
        (TURN_LOST_MESSAGE, "turn_lost")
    );
    assert_eq!(
        Value::Object(details),
        json!({"api_url": "http://host:8000", "cause": "connection reset"})
    );
}

#[test]
fn text_that_is_not_json_is_skipped() {
    let mut protocol = started("t1");
    assert!(protocol.accept("not json").is_none());
    assert!(protocol.accept("null").is_none());
    assert!(matches!(
        protocol.finish(StreamEnd::Clean),
        Ending::Recover { .. }
    ));
}

#[test]
fn a_done_with_a_non_finite_figure_still_ends_the_turn() {
    // The server's json.dumps writes float("nan") as a bare NaN token.
    let mut protocol = started("t1");
    accept(
        &mut protocol,
        json!({"type": "response", "content": "Done.", "seq": 2}),
    );
    let done = protocol.accept(
        r#"{"type": "done", "model": "m", "status": "complete", "context_stats": {"cost": NaN, "input_tokens": 5}, "seq": 3}"#,
    );
    assert!(matches!(
        done.map(|parsed| parsed.event),
        Some(Event::Done { .. })
    ));
    assert_eq!(
        protocol.finish(StreamEnd::Clean),
        Ending::Finished,
        "no recovery, no turn_lost"
    );
}
