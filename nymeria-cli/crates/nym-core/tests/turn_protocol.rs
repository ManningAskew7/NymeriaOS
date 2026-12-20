//! The turn protocol of one chat request (the Python client's
//! `transport/api.py::_stream_request`): what reaches the reducer, and what
//! the end of the body means. Then rejoining a lost turn
//! (`_recover_interrupted_turn`, inventory-protocol-state.md 3.4): every
//! branch of the loop, as the machine is told what happened.

use std::time::Duration;

use nym_core::event::{Event, Parsed, QueueKind};
use nym_core::turn::{
    AttachEnd, Ending, REJOIN_ATTEMPTS, Rejoin, StatusReport, Step, StreamEnd, TURN_LOST_MESSAGE,
    TURN_REPLAY_GAP_MESSAGE, TURN_UNCONFIRMED_MESSAGE, TurnStream,
};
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
fn the_whole_reading_hands_turn_started_on_in_its_place_and_nothing_else_changes() {
    let payloads = [
        json!({"type": "queued", "content": "Waiting"}),
        json!({"type": "turn_started", "turn_id": "t1", "seq": 1}),
        json!({"type": "response", "content": "a", "seq": 2}),
    ];
    let mut whole = TurnStream::new("thread-1");
    let mut reduced = TurnStream::new("thread-1");
    let mut kinds = Vec::new();
    for payload in &payloads {
        let all = whole.accept_all(&payload.to_string());
        let some = reduced.accept(&payload.to_string());
        if let Some(parsed) = &all {
            kinds.push(match &parsed.event {
                Event::TurnStarted { turn_id } => format!("started {turn_id:?}"),
                Event::Queued { .. } => "queued".to_owned(),
                _ => "response".to_owned(),
            });
        }
        // What the reducer gets is the same either way.
        let all = all.filter(|parsed| !matches!(parsed.event, Event::TurnStarted { .. }));
        assert_eq!(all, some, "{payload}");
    }
    assert_eq!(kinds, ["queued", "started Some(\"t1\")", "response"]);
    // The stream knows its turn either way.
    assert_eq!(
        whole.finish(StreamEnd::Dropped),
        reduced.finish(StreamEnd::Dropped)
    );
    assert!(matches!(
        whole.finish(StreamEnd::Dropped),
        Ending::Recover {
            turn_id: Some(_),
            from_seq: 2
        }
    ));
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
fn a_queued_request_whose_stream_drops_is_over_and_is_not_called_lost() {
    // The server keeps a queued message whatever becomes of the connection
    // that sent it; there is no turn of this request's to rejoin.
    let mut queued = TurnStream::new("thread-1");
    accept(&mut queued, json!({"type": "queued", "message": "waiting"}));
    accept(
        &mut queued,
        json!({"type": "prompt_queued", "prompt_id": "p"}),
    );
    assert_eq!(queued.finish(StreamEnd::Dropped), Ending::Finished);

    // Once the server made it a turn of its own and named it, a drop is a
    // turn to rejoin like any other.
    accept(
        &mut queued,
        json!({"type": "turn_started", "turn_id": "t9", "seq": 1}),
    );
    assert_eq!(
        queued.finish(StreamEnd::Dropped),
        Ending::Recover {
            turn_id: Some("t9".to_owned()),
            from_seq: 1
        }
    );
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

#[test]
fn the_reading_stops_at_a_replay_gap_and_only_there() {
    let mut protocol = started("t1");
    accept(
        &mut protocol,
        json!({"type": "response", "content": "a", "seq": 2}),
    );
    assert!(!protocol.stopped());
    accept(&mut protocol, json!({"type": "done", "seq": 3}));
    assert!(!protocol.stopped(), "a done ends the turn, not the reading");
    accept(&mut protocol, json!({"type": "turn_replay_gap"}));
    assert!(protocol.stopped());
}

// Rejoining a lost turn.

const SECOND: Duration = Duration::from_secs(1);

fn begin(from_seq: u64) -> (Rejoin, Step) {
    Rejoin::begin(
        "thread-1",
        Some("t1"),
        from_seq,
        "http://host:8000",
        "connection reset",
    )
}

fn report(processing: bool, turn_id: Option<&str>) -> Option<StatusReport<'_>> {
    Some(StatusReport {
        processing,
        turn_id,
    })
}

fn live() -> Option<StatusReport<'static>> {
    report(true, Some("t1"))
}

fn check(after: u64) -> Step {
    Step::CheckStatus {
        after: SECOND * u32::try_from(after).unwrap(),
    }
}

fn attach(from_seq: u64) -> Step {
    Step::Attach {
        turn_id: "t1".to_owned(),
        from_seq,
    }
}

/// The `turn_lost` error a step gives up with: its text and details.
fn lost(step: Step) -> (String, Value) {
    let Step::Lost(Parsed {
        thread_id,
        seq: None,
        event: Event::Error {
            content,
            code,
            details,
        },
    }) = step
    else {
        panic!("lost: {step:?}")
    };
    assert_eq!(thread_id.as_deref(), Some("thread-1"));
    assert_eq!(code, "turn_lost");
    (content, Value::Object(details))
}

/// Feeds payloads to an open rejoin stream; returns the seqs shown (-1 for
/// an event without one).
fn feed(rejoin: &mut Rejoin, payloads: &[Value]) -> Vec<i64> {
    payloads
        .iter()
        .filter_map(|payload| rejoin.accept(&payload.to_string()))
        .map(|parsed| parsed.seq.map_or(-1, |seq| i64::try_from(seq).unwrap()))
        .collect()
}

fn response(seq: u64) -> Value {
    json!({"type": "response", "content": format!("part {seq}"), "seq": seq})
}

/// A rejoin that is attached (status matched), cursor at `from_seq`.
fn attached(from_seq: u64) -> Rejoin {
    let (mut rejoin, first) = begin(from_seq);
    assert_eq!(first, check(0));
    assert_eq!(rejoin.status(live()), attach(from_seq));
    rejoin
}

#[test]
fn rejoining_checks_the_status_at_once_and_attaches_from_the_last_seq_shown() {
    let (mut rejoin, first) = begin(5);
    assert_eq!(first, check(0));
    assert_eq!(rejoin.status(live()), attach(5));
}

#[test]
fn a_stream_lost_before_the_turn_was_named_is_never_rejoined() {
    // Deviation D67: Python adopts whatever turn is live on the thread.
    let (_, first) = Rejoin::begin("thread-1", None, 0, "http://host:8000", "reset");
    let (content, details) = lost(first);
    assert_eq!(content, TURN_UNCONFIRMED_MESSAGE);
    assert_eq!(
        details,
        json!({"api_url": "http://host:8000", "cause": "reset"})
    );
}

#[test]
fn a_status_that_cannot_be_read_waits_two_seconds_more_each_time_up_to_fifteen() {
    let (mut rejoin, _) = begin(5);
    let waits: Vec<Step> = (0..10).map(|_| rejoin.status(None)).collect();
    assert_eq!(
        waits,
        [2, 4, 6, 8, 10, 12, 14, 15, 15, 15].map(check),
        "2 s times the attempts so far, at most 15 s"
    );
}

#[test]
fn twenty_status_checks_without_the_turn_give_it_up_with_no_wait_after_the_last() {
    let (mut rejoin, first) = begin(5);
    let mut checks = u32::from(first == check(0));
    let mut waited = Duration::ZERO;
    let last = loop {
        match rejoin.status(None) {
            Step::CheckStatus { after } => {
                checks += 1;
                waited += after;
            }
            other => break other,
        }
    };
    assert_eq!(checks, REJOIN_ATTEMPTS);
    assert_eq!(REJOIN_ATTEMPTS, 20);
    // 2+4+...+14, then 15 for the other twelve waits: no wait after the
    // twentieth check (deviation D68).
    assert_eq!(waited, SECOND * (56 + 15 * 12));
    let (content, details) = lost(last);
    assert_eq!(content, TURN_LOST_MESSAGE);
    assert_eq!(
        details,
        json!({"api_url": "http://host:8000", "cause": "connection reset"}),
        "the cause is the first loss"
    );
}

#[test]
fn a_thread_running_nothing_gives_the_turn_up_after_one_check() {
    // EB29: a restarted backend has no turn and runs nothing.
    let (mut rejoin, _) = begin(5);
    assert_eq!(
        lost(rejoin.status(report(false, None))).0,
        TURN_LOST_MESSAGE
    );
    // Its last turn being another one changes nothing.
    let (mut rejoin, _) = begin(5);
    assert_eq!(
        lost(rejoin.status(report(false, Some("t2")))).0,
        TURN_LOST_MESSAGE
    );
}

#[test]
fn a_busy_thread_that_names_no_turn_is_waited_on() {
    let (mut rejoin, _) = begin(5);
    assert_eq!(
        rejoin.status(report(true, None)),
        check(2),
        "busy without a turn"
    );
    // A turn block without an id says nothing about whose turn it is.
    assert_eq!(rejoin.status(report(true, Some(""))), check(4));
    assert_eq!(rejoin.status(live()), attach(5), "this turn again");
}

#[test]
fn another_turn_holding_the_thread_ends_the_rejoin_at_once() {
    // Deviation D70: the server keeps one turn's events a thread, so once
    // another turn is named this one can no longer be read. Python waits
    // out all twenty checks first.
    let (mut rejoin, _) = begin(5);
    let (content, _) = lost(rejoin.status(report(true, Some("t2"))));
    assert_eq!(content, TURN_LOST_MESSAGE);
    // Also when the first checks could not be read.
    let (mut rejoin, _) = begin(5);
    assert_eq!(rejoin.status(None), check(2));
    let (content, _) = lost(rejoin.status(report(true, Some("t2"))));
    assert_eq!(content, TURN_LOST_MESSAGE);
}

#[test]
fn the_rejoin_streams_own_frames_are_not_events_and_not_progress() {
    let mut rejoin = attached(5);
    let frames = [
        json!({"type": "turn_attach", "turn_id": "t1", "state": "live", "last_seq": 9}),
        json!({"type": "turn_started", "turn_id": "t1", "seq": 1}),
    ];
    assert!(feed(&mut rejoin, &frames).is_empty());
    // Nothing flowed, so a drop now is a failed attempt that waits.
    assert_eq!(rejoin.attach_ended(AttachEnd::Failed), check(2));
}

#[test]
fn events_after_the_cursor_are_shown_once_and_advance_it() {
    let mut rejoin = attached(5);
    let shown = feed(
        &mut rejoin,
        &[
            response(3),
            response(5),
            response(6),
            json!({"type": "llm_call_started", "model": "m"}),
            response(7),
            response(7),
        ],
    );
    assert_eq!(shown, [6, -1, 7], "at or before the cursor: already shown");
    // Lost again after events flowed: at once, from the new cursor.
    assert_eq!(rejoin.attach_ended(AttachEnd::Failed), check(0));
    assert_eq!(rejoin.status(live()), attach(7));
}

#[test]
fn events_that_flow_start_the_attempt_count_again() {
    let (mut rejoin, _) = begin(5);
    // Nineteen failed checks: one more failure would be the last.
    for _ in 0..18 {
        assert!(matches!(rejoin.status(None), Step::CheckStatus { .. }));
    }
    assert_eq!(rejoin.status(live()), attach(5));
    assert_eq!(feed(&mut rejoin, &[response(6)]), [6]);
    assert_eq!(rejoin.attach_ended(AttachEnd::Failed), check(0));
    // A fresh budget: twenty checks again, the first already made.
    let more = (0..19)
        .take_while(|_| matches!(rejoin.status(None), Step::CheckStatus { .. }))
        .count();
    assert_eq!(more, 19);
    assert!(matches!(rejoin.status(None), Step::Lost(_)));
}

#[test]
fn a_rejoin_stream_that_fails_without_events_is_a_failed_attempt() {
    let mut rejoin = attached(5);
    assert_eq!(rejoin.attach_ended(AttachEnd::Failed), check(2));
    assert_eq!(rejoin.status(live()), attach(5));
    assert_eq!(rejoin.attach_ended(AttachEnd::Failed), check(4));
}

#[test]
fn a_turn_the_server_no_longer_holds_is_lost_at_once() {
    // 404 (no such turn, or another one) and 410 (payloads evicted).
    let mut rejoin = attached(5);
    assert_eq!(
        lost(rejoin.attach_ended(AttachEnd::Gone)).0,
        TURN_LOST_MESSAGE
    );
}

#[test]
fn a_clean_end_without_the_turns_end_is_lost() {
    // The turn's writer died: the buffer will never hold its end.
    let mut rejoin = attached(5);
    assert_eq!(feed(&mut rejoin, &[response(6)]), [6]);
    assert_eq!(
        lost(rejoin.attach_ended(AttachEnd::Clean)).0,
        TURN_LOST_MESSAGE
    );
}

#[test]
fn a_replay_gap_mid_rejoin_loses_the_turn_and_nothing_after_it_is_shown() {
    for end in [AttachEnd::Clean, AttachEnd::Failed] {
        let mut rejoin = attached(5);
        let shown = feed(
            &mut rejoin,
            &[
                response(6),
                json!({"type": "turn_replay_gap", "turn_id": "t1"}),
                response(9),
                json!({"type": "done", "seq": 10}),
            ],
        );
        assert_eq!(shown, [6], "{end:?}");
        assert_eq!(
            lost(rejoin.attach_ended(end)).0,
            TURN_LOST_MESSAGE,
            "{end:?}"
        );
    }
}

#[test]
fn the_turns_end_finishes_the_rejoin_however_its_stream_then_ends() {
    for terminal in [
        json!({"type": "done", "status": "complete", "seq": 8}),
        json!({"type": "error", "content": "Stopped.", "code": "cancelled", "seq": 8}),
    ] {
        for end in [AttachEnd::Clean, AttachEnd::Failed] {
            let mut rejoin = attached(5);
            let shown = feed(&mut rejoin, &[response(6), terminal.clone(), response(9)]);
            assert_eq!(shown, [6, 8, 9], "what follows the end is still shown");
            // Deviation D68: a drop after the end is not a new loss.
            assert_eq!(
                rejoin.attach_ended(end),
                Step::Finished,
                "{terminal} {end:?}"
            );
        }
    }
}

#[test]
fn payloads_are_read_only_while_a_rejoin_stream_is_open() {
    let (mut rejoin, _) = begin(5);
    assert!(
        feed(&mut rejoin, &[response(6)]).is_empty(),
        "not attached yet"
    );
    assert_eq!(rejoin.status(live()), attach(5), "the cursor did not move");
    assert_eq!(feed(&mut rejoin, &[response(6)]), [6]);
    assert_eq!(rejoin.attach_ended(AttachEnd::Failed), check(0));
    assert!(feed(&mut rejoin, &[response(7)]).is_empty(), "closed again");
}

// Following a turn this client did not start (plan-m5 W3, W9).

fn watching() -> (Rejoin, Step) {
    Rejoin::watch("thread-1", "t1", "http://host:8000")
}

#[test]
fn a_watched_turn_is_read_at_once_from_its_first_payload() {
    let (mut rejoin, first) = watching();
    assert_eq!(
        first,
        attach(0),
        "no status check first: the watcher just read it"
    );
    let shown = feed(
        &mut rejoin,
        &[
            json!({"type": "turn_attach", "turn_id": "t1", "state": "live", "last_seq": 3}),
            json!({"type": "turn_started", "turn_id": "t1", "seq": 1}),
            response(2),
            json!({"type": "done", "status": "complete", "seq": 3}),
        ],
    );
    assert_eq!(shown, [2, 3], "the stream's own frames are not events");
    assert_eq!(rejoin.attach_ended(AttachEnd::Clean), Step::Finished);
}

#[test]
fn a_watched_turn_dropped_mid_stream_is_joined_again_after_the_last_payload_shown() {
    let (mut rejoin, _) = watching();
    assert_eq!(feed(&mut rejoin, &[response(2), response(3)]), [2, 3]);
    assert_eq!(rejoin.attach_ended(AttachEnd::Failed), check(0));
    assert_eq!(rejoin.status(live()), attach(3));
    assert_eq!(
        feed(&mut rejoin, &[response(2), response(3), response(4)]),
        [4],
        "nothing shown twice"
    );
}

#[test]
fn a_watched_turn_the_server_no_longer_holds_ends_with_the_rejoin_line() {
    for end in [AttachEnd::Gone, AttachEnd::Clean] {
        let (mut rejoin, _) = watching();
        let (content, details) = lost(rejoin.attach_ended(end));
        assert_eq!(content, TURN_LOST_MESSAGE, "{end:?}");
        assert_eq!(
            details,
            json!({"api_url": "http://host:8000",
                "cause": "following a turn this client did not start"})
        );
    }
    // A stream that never opened is tried again, as a rejoin's is.
    let (mut rejoin, _) = watching();
    assert_eq!(rejoin.attach_ended(AttachEnd::Failed), check(0));
    assert_eq!(
        lost(rejoin.status(report(false, None))).0,
        TURN_LOST_MESSAGE
    );
}
