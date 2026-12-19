//! What a scrollback renderer builds on (PLAN.md 4.3): which leading
//! entries no later event can change (`Session::settled_len`), what each
//! event changed (the `TranscriptChange` that `apply` returns), and that
//! nothing is left streaming behind a compaction or a finished turn.
//!
//! These read the whole transcript, including what the projection leaves
//! out (the entries before a compaction notice, D14, and the turn summaries).

mod common;

use std::time::Duration;

use nym_core::event::parse;
use nym_core::state::{
    Entry, MessageStatus, Outcome, Session, Step, ToolStatus, TranscriptChange, TurnStatus,
    TurnSummary,
};
use nym_core::turn::{Ending, StreamEnd, TurnStream};
use serde_json::{Value, json};

use common::{FIXTURE_BASE_URL, Fixture, fixtures, request_text};

fn session(message: &str) -> Session {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn(message, Vec::new(), Duration::ZERO);
    session
}

fn feed_at(session: &mut Session, payload: Value, now: Duration) -> TranscriptChange {
    let parsed = parse(&payload.to_string(), Some("thread-1")).expect("a payload");
    session.apply(&parsed, now)
}

fn feed(session: &mut Session, payload: Value) -> TranscriptChange {
    feed_at(session, payload, Duration::ZERO)
}

fn secs(n: u64) -> Duration {
    Duration::from_secs(n)
}

/// What could still move in an entry: a streaming reply, or a tool step
/// still running or pending.
fn live_part(entry: &Entry) -> Option<String> {
    let Entry::Assistant(message) = entry else {
        return None;
    };
    if message.status == MessageStatus::Streaming {
        return Some("a streaming reply".to_owned());
    }
    message.steps.iter().find_map(|step| match step {
        Step::Tool(tool) if matches!(tool.status, ToolStatus::Running | ToolStatus::Pending) => {
            Some(format!("tool {} {:?}", tool.id, tool.status))
        }
        _ => None,
    })
}

/// Replays a fixture as `corpus.rs` does, calling `check` after the start,
/// after every line and at the end.
fn replay(fixture: &Fixture, mut check: impl FnMut(&Session, &str)) -> Session {
    let thread_id = request_text(fixture, "thread_id");
    let mut session = Session::new(Some(thread_id.clone()));
    session.start_turn(
        &request_text(fixture, "message"),
        Vec::new(),
        Duration::ZERO,
    );
    check(&session, "start");
    let mut protocol = TurnStream::new(&thread_id);
    for (index, line) in fixture.lines.iter().enumerate() {
        if let Some(parsed) = protocol.accept(&line.payload) {
            session.apply(&parsed, Duration::ZERO);
        }
        check(&session, &format!("line {}", index + 1));
    }
    let ending = match protocol.finish(StreamEnd::Clean) {
        Ending::Finished => None,
        Ending::LocalDone(done) => Some(done),
        Ending::Recover { .. } => Some(protocol.turn_lost(
            FIXTURE_BASE_URL,
            "chat stream ended without a terminal event",
        )),
    };
    if let Some(parsed) = ending {
        session.apply(&parsed, Duration::ZERO);
    }
    check(&session, "end");
    session
}

fn summaries(session: &Session) -> Vec<&TurnSummary> {
    session
        .transcript
        .iter()
        .filter_map(|entry| match entry {
            Entry::TurnSummary(summary) => Some(summary),
            _ => None,
        })
        .collect()
}

fn reply(session: &Session, index: usize) -> &nym_core::state::AssistantMessage {
    match &session.transcript[index] {
        Entry::Assistant(message) => message,
        other => panic!("entry {index} is not a reply: {other:?}"),
    }
}

// Compaction (D14) closes what it interrupts.

#[test]
fn nothing_before_a_compaction_notice_stays_live_on_the_real_stream() {
    let fixture = fixtures()
        .into_iter()
        .find(|fixture| fixture.id == "compaction-auto-resume")
        .expect("the compaction fixture");
    let session = replay(&fixture, |session, at| {
        for (index, entry) in session.transcript[..session.segment_start]
            .iter()
            .enumerate()
        {
            assert_eq!(live_part(entry), None, "{at}: entry {index}");
        }
    });
    assert!(session.segment_start > 0, "the stream compacts");
    assert_eq!(session.turn.status, TurnStatus::Complete);
    for (index, entry) in session.transcript.iter().enumerate() {
        assert_eq!(
            live_part(entry),
            None,
            "entry {index} once the turn is over"
        );
    }
    assert_eq!(reply(&session, 1).status, MessageStatus::Complete);
    assert_eq!(session.settled_len(), session.transcript.len());
}

#[test]
fn no_fixture_leaves_a_reply_streaming_once_its_turn_is_over() {
    let mut ended = 0;
    for fixture in fixtures() {
        let session = replay(&fixture, |_, _| {});
        if !matches!(
            session.turn.status,
            TurnStatus::Complete | TurnStatus::Error
        ) {
            continue;
        }
        ended += 1;
        for (index, entry) in session.transcript.iter().enumerate() {
            if let Entry::Assistant(message) = entry {
                assert_ne!(
                    message.status,
                    MessageStatus::Streaming,
                    "{}: entry {index}",
                    fixture.id
                );
            }
        }
    }
    assert!(ended >= 10, "only {ended} fixtures end their turn");
}

#[test]
fn a_manual_compact_closes_the_reply_it_opened() {
    let mut session = session("/compact");
    feed(
        &mut session,
        json!({"type": "compacting", "message": "Compacting..."}),
    );
    feed(
        &mut session,
        json!({"type": "compacted", "summary": "s", "messages_removed": 4, "auto_resumed": false}),
    );
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    assert_eq!(reply(&session, 1).status, MessageStatus::Complete);
    assert_eq!(session.segment_start, 2);
    assert_eq!(reply(&session, 3).status, MessageStatus::Complete);
}

#[test]
fn a_tool_running_when_the_context_is_compacted_is_cancelled_there() {
    let mut session = session("go");
    feed_at(
        &mut session,
        json!({"type": "tool_call", "id": "a", "name": "bash"}),
        secs(1),
    );
    feed_at(
        &mut session,
        json!({"type": "compacted", "summary": "s", "auto_resumed": true}),
        secs(2),
    );
    feed_at(
        &mut session,
        json!({"type": "error", "content": "stop", "code": "cancelled"}),
        secs(3),
    );
    feed_at(
        &mut session,
        json!({"type": "done", "status": "cancelled"}),
        secs(4),
    );
    let Step::Tool(tool) = &reply(&session, 1).steps[0] else {
        panic!("the call")
    };
    assert_eq!(tool.status, ToolStatus::Cancelled);
    assert_eq!(tool.ended, Some(secs(2)), "ended by the compaction");
    assert_eq!(reply(&session, 1).status, MessageStatus::Complete);
}

// The settled prefix.

#[test]
fn the_settled_prefix_follows_a_turn_from_submit_to_summary() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    assert_eq!(session.settled_len(), 0);
    session.start_turn("hi", Vec::new(), Duration::ZERO);
    assert_eq!(
        session.settled_len(),
        0,
        "the message can still take attached context"
    );
    feed(&mut session, json!({"type": "response", "content": "Hel"}));
    assert_eq!(session.settled_len(), 0);
    feed(&mut session, json!({"type": "done", "model": "m"}));
    assert_eq!(session.transcript.len(), 3, "user, reply, summary");
    assert_eq!(session.settled_len(), 3);
    session.start_turn("again", Vec::new(), Duration::ZERO);
    assert_eq!(session.settled_len(), 3);
}

#[test]
fn output_after_a_finished_turn_opens_a_new_reply_below_its_summary() {
    let mut session = session("hi");
    feed(&mut session, json!({"type": "response", "content": "a"}));
    feed(&mut session, json!({"type": "done", "model": "m"}));
    let finished = session.transcript[..3].to_vec();

    let change = feed(&mut session, json!({"type": "response", "content": "b"}));
    assert_eq!(&session.transcript[..3], finished.as_slice());
    assert_eq!(reply(&session, 3).response_text(), "b");
    assert_eq!(reply(&session, 3).status, MessageStatus::Streaming);
    assert_eq!(
        change,
        TranscriptChange {
            first: Some(3),
            removed: 0,
            appended: 1
        }
    );
    assert_eq!(session.settled_len(), 3);

    feed(&mut session, json!({"type": "done", "model": "m"}));
    assert_eq!(summaries(&session).len(), 2, "the late reply gets its own");
    assert_eq!(session.settled_len(), session.transcript.len());
}

#[test]
fn a_late_stop_or_done_leaves_a_finished_reply_alone() {
    let mut session = session("go");
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t", "name": "bash"}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "Done."}),
    );
    feed(&mut session, json!({"type": "done", "model": "m"}));
    let finished = session.transcript.clone();
    // A turn that ends without the result leaves the call running, as the
    // Python client does; a renderer draws it with no timer once settled.
    assert_eq!(live_part(&finished[1]).as_deref(), Some("tool t Running"));

    let change = feed(&mut session, json!({"type": "done", "status": "cancelled"}));
    assert_eq!(change, TranscriptChange::default());
    assert_eq!(session.transcript, finished);
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    assert_eq!(session.transcript, finished);
}

#[test]
fn context_attached_after_the_turn_rewrites_no_settled_message() {
    let mut session = session("hi");
    feed(&mut session, json!({"type": "response", "content": "a"}));
    feed(&mut session, json!({"type": "done", "model": "m"}));
    let finished = session.transcript.clone();
    let change = feed(
        &mut session,
        json!({"type": "context_attached", "summary": "late"}),
    );
    assert_eq!(change, TranscriptChange::default());
    assert_eq!(session.transcript, finished);
    assert_eq!(session.context_attached.as_deref(), Some("late"));
}

#[test]
fn a_tool_reload_after_the_turn_is_a_notice_of_its_own() {
    let mut session = session("hi");
    feed(&mut session, json!({"type": "response", "content": "a"}));
    feed(&mut session, json!({"type": "done", "model": "m"}));
    let finished = session.transcript.clone();
    feed(
        &mut session,
        json!({"type": "tool_reload", "tools": ["web"], "ttl": "1h"}),
    );
    assert_eq!(&session.transcript[..3], finished.as_slice());
    assert!(matches!(
        session.transcript.last(),
        Some(Entry::Notice(notice)) if notice.text == "Tools reloaded"
    ));
}

#[test]
fn a_task_completion_after_its_done_repeats_nothing() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    feed(
        &mut session,
        json!({"type": "task_started", "task_id": "k", "prompt": "tidy"}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "Hello"}),
    );
    feed(&mut session, json!({"type": "done", "model": "m"}));
    let finished = session.transcript.clone();

    // The server sends the whole reply again as the task's result.
    let change = feed(
        &mut session,
        json!({"type": "task_completed", "task_id": "k", "content": "Hello"}),
    );
    assert_eq!(change, TranscriptChange::default());
    assert_eq!(session.transcript, finished);

    // Only text it did not stream becomes a new reply.
    feed(
        &mut session,
        json!({"type": "task_completed", "task_id": "k", "content": "Hello world"}),
    );
    assert_eq!(&session.transcript[..finished.len()], finished.as_slice());
    let last = session.transcript.len() - 1;
    let late = (0..=last)
        .rev()
        .find(|index| matches!(session.transcript[*index], Entry::Assistant(_)))
        .expect("a reply");
    assert!(late >= finished.len());
    assert_eq!(reply(&session, late).response_text(), " world");
}

// What apply reports.

#[test]
fn every_change_is_reported_from_its_lowest_entry() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    assert_eq!(
        session.start_turn("one", Vec::new(), Duration::ZERO),
        TranscriptChange {
            first: Some(0),
            removed: 0,
            appended: 2
        }
    );
    assert_eq!(
        feed(&mut session, json!({"type": "response", "content": "a"})),
        TranscriptChange {
            first: Some(1),
            removed: 0,
            appended: 0
        }
    );
    assert_eq!(
        feed(
            &mut session,
            json!({"type": "context_usage", "total_tokens": 5})
        ),
        TranscriptChange::default()
    );
    assert_eq!(
        feed(
            &mut session,
            json!({"type": "context_attached", "summary": "s"})
        ),
        TranscriptChange {
            first: Some(0),
            removed: 0,
            appended: 0
        }
    );
    assert_eq!(
        feed(&mut session, json!({"type": "done", "model": "m"})),
        TranscriptChange {
            first: Some(1),
            removed: 0,
            appended: 1
        },
        "the reply closes and its summary is added"
    );
}

#[test]
fn a_rewind_is_the_one_event_that_removes_entries() {
    let mut session = session("one");
    feed(&mut session, json!({"type": "response", "content": "a"}));
    feed(&mut session, json!({"type": "done", "model": "m"}));
    session.start_turn("two", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "response", "content": "refused"}),
    );
    assert_eq!(session.transcript.len(), 5);
    let settled = session.settled_len();
    assert_eq!(settled, 3);

    let change = feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Rewound.", "removed": 2}),
    );
    assert_eq!(
        change,
        TranscriptChange {
            first: Some(3),
            removed: 2,
            appended: 1
        }
    );
    assert!(matches!(&session.transcript[3], Entry::Notice(notice) if notice.text == "Rewound."));
    assert_eq!(session.settled_len(), 4);
}

#[test]
fn a_reply_left_behind_a_rewind_stays_settled() {
    // The first turn ends with nothing to show, so it records no summary.
    let mut session = session("one");
    feed(&mut session, json!({"type": "done", "model": "m"}));
    session.start_turn("two", Vec::new(), Duration::ZERO);
    feed(&mut session, json!({"type": "response", "content": "b"}));
    assert_eq!(session.settled_len(), 2);
    let before = session.transcript[..2].to_vec();

    feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Rewound.", "removed": 2}),
    );
    assert_eq!(session.settled_len(), 3);
    // Output now opens a reply after the notice rather than reaching back
    // into the first turn's.
    feed(&mut session, json!({"type": "response", "content": "c"}));
    assert_eq!(&session.transcript[..2], before.as_slice());
    assert_eq!(reply(&session, 3).response_text(), "c");
}

// The turn summary.

#[test]
fn a_finished_turn_records_its_summary_once() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), secs(1));
    feed_at(
        &mut session,
        json!({"type": "response", "content": "Hello."}),
        secs(2),
    );
    feed_at(
        &mut session,
        json!({"type": "done", "model": "m1", "context_stats": {"input_tokens": 7, "tokens_per_second": 3.5}}),
        secs(4),
    );
    feed_at(
        &mut session,
        json!({"type": "done", "model": "m2"}),
        secs(5),
    );
    let found = summaries(&session);
    assert_eq!(found.len(), 1);
    assert_eq!(
        found[0],
        &TurnSummary {
            duration: Some(secs(3)),
            outcome: Outcome::Complete,
            model: "m1".to_owned(),
            context_stats: json!({"input_tokens": 7, "tokens_per_second": 3.5})
                .as_object()
                .cloned()
                .unwrap_or_default(),
        }
    );
    assert!(matches!(session.transcript[2], Entry::TurnSummary(_)));
}

#[test]
fn a_stopped_turn_summary_says_so() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), secs(1));
    feed_at(
        &mut session,
        json!({"type": "response", "content": "Part"}),
        secs(2),
    );
    feed_at(
        &mut session,
        json!({"type": "error", "content": "Operation was cancelled.", "code": "cancelled"}),
        secs(3),
    );
    assert!(summaries(&session).is_empty(), "the done closes a stop");
    feed_at(
        &mut session,
        json!({"type": "done", "status": "complete"}),
        secs(6),
    );
    let found = summaries(&session);
    assert_eq!(found.len(), 1);
    assert_eq!(found[0].outcome, Outcome::Cancelled);
    assert_eq!(found[0].duration, Some(secs(5)));
    assert!(
        matches!(session.transcript.last(), Some(Entry::TurnSummary(_))),
        "after the Stopped. marker"
    );
}

#[test]
fn a_reply_with_nothing_to_show_records_no_summary() {
    let mut session = session("hi");
    feed(&mut session, json!({"type": "response", "content": "  \n"}));
    feed(&mut session, json!({"type": "done", "model": "m"}));
    assert!(summaries(&session).is_empty());
}

#[test]
fn a_turn_joined_mid_way_has_an_outcome_and_no_duration() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    feed_at(
        &mut session,
        json!({"type": "response", "content": "Mid-way."}),
        secs(5),
    );
    feed_at(&mut session, json!({"type": "done", "model": "m"}), secs(9));
    let found = summaries(&session);
    assert_eq!(found.len(), 1);
    assert_eq!(found[0].duration, None);
    assert_eq!(found[0].outcome, Outcome::Complete);

    // After a turn this session timed, a joined one still shows no length,
    // rather than the last turn's.
    session.start_turn("go", Vec::new(), secs(10));
    feed_at(
        &mut session,
        json!({"type": "response", "content": "Timed."}),
        secs(11),
    );
    feed_at(
        &mut session,
        json!({"type": "done", "model": "m"}),
        secs(13),
    );
    feed_at(
        &mut session,
        json!({"type": "response", "content": "Joined."}),
        secs(20),
    );
    feed_at(
        &mut session,
        json!({"type": "error", "content": "e", "code": "agent_runtime_error"}),
        secs(21),
    );
    let found = summaries(&session);
    assert_eq!(found.len(), 3);
    assert_eq!(found[1].duration, Some(secs(3)));
    assert_eq!(found[2].duration, None);
    assert_eq!(found[2].outcome, Outcome::Error);
}

#[test]
fn an_errored_turn_summary_takes_the_figures_of_its_done() {
    let fixture = fixtures()
        .into_iter()
        .find(|fixture| fixture.id == "error-mid-turn")
        .expect("the error fixture");
    let mut open_after_error = false;
    let session = replay(&fixture, |session, _| {
        if let Some(index) = session
            .transcript
            .iter()
            .position(|entry| matches!(entry, Entry::TurnSummary(_)))
            && session.turn.status == TurnStatus::Error
            && session.settled_len() <= index
        {
            open_after_error = true;
        }
    });
    assert!(open_after_error, "the summary waits for the done");
    let found = summaries(&session);
    assert_eq!(found.len(), 1);
    assert_eq!(found[0].outcome, Outcome::Error);
    assert!(!session.model.is_empty());
    assert_eq!(found[0].model, session.model);
    assert!(session.context_stats.contains_key("input_tokens"));
    assert_eq!(found[0].context_stats, session.context_stats);
    assert_eq!(session.settled_len(), session.transcript.len());
}

#[test]
fn an_errored_turn_without_a_done_keeps_its_summary_open_until_the_next_turn() {
    let mut session = session("go");
    feed(&mut session, json!({"type": "response", "content": "a"}));
    feed(
        &mut session,
        json!({"type": "error", "content": "lost", "code": "turn_lost"}),
    );
    assert_eq!(
        session.settled_len(),
        0,
        "the turn stays live until a done refreshes its summary"
    );
    session.start_turn("again", Vec::new(), Duration::ZERO);
    assert_eq!(session.settled_len(), 3);
}
