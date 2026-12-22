//! The watch machine (D06, D136 to D138) and the orderings that decide it:
//! status answers before and after the feed, stale answers, an own turn
//! overtaking a lookup, a switch in every state. An id in a test's name
//! (`w7_`) groups it with the session's tests of the same behavior
//! (`nym-cli` `chat/model/tests/watching.rs`).

use std::time::Duration;

use serde_json::{Value, json};

use super::*;

const THREAD: &str = "thread-1";

fn user(message_id: &str) -> Value {
    json!({"role": "user", "content": format!("asked {message_id}"), "message_id": message_id})
}

fn reply() -> Value {
    json!({"role": "assistant", "content": "answered"})
}

fn stub(message_id: &str) -> Value {
    json!({"role": "user", "hidden": true, "content": "", "message_id": message_id})
}

/// The anchors of a history of answered messages.
fn answered(ids: &[&str]) -> Anchors {
    let entries: Vec<Value> = ids.iter().flat_map(|id| [user(id), reply()]).collect();
    Anchors::of(&Value::Array(entries))
}

fn anchors(entries: &[Value]) -> Anchors {
    Anchors::of(&Value::Array(entries.to_vec()))
}

fn turn(turn_id: &str, anchor: Option<&str>) -> TurnView {
    TurnView {
        turn_id: turn_id.to_owned(),
        live: true,
        last_seq: 7,
        truncated: false,
        anchor: anchor.map(str::to_owned),
        autonomous: false,
        source_label: String::new(),
    }
}

fn autonomous(turn: TurnView, label: &str) -> TurnView {
    TurnView {
        autonomous: true,
        source_label: label.to_owned(),
        ..turn
    }
}

fn finished(turn: TurnView) -> TurnView {
    TurnView {
        live: false,
        ..turn
    }
}

fn status(turn: TurnView) -> Option<Status> {
    Some(Status { turn: Some(turn) })
}

fn no_turn() -> Option<Status> {
    Some(Status::default())
}

fn item(payload: &Value) -> FeedEvent {
    FeedEvent::read(&payload.to_string()).expect("a feed event")
}

fn on(thread: &str, mut payload: Value) -> FeedEvent {
    payload["thread_id"] = Value::from(thread);
    item(&payload)
}

fn started(task: &str) -> FeedEvent {
    item(
        &json!({"type": "task_started", "thread_id": THREAD, "task_id": task,
        "prompt": format!("Work on {task}"), "todo_id": task}),
    )
}

fn output(task: &str, text: &str) -> FeedEvent {
    item(&json!({"type": "response", "thread_id": THREAD, "task_id": task, "content": text}))
}

fn completed(task: &str) -> FeedEvent {
    item(
        &json!({"type": "task_completed", "thread_id": THREAD, "task_id": task,
        "content": "all done", "todo_id": task}),
    )
}

fn message(text: &str) -> FeedEvent {
    item(
        &json!({"type": "message_added", "thread_id": THREAD, "task_id": "",
        "role": "user", "content": text}),
    )
}

fn load_ticket(effects: &[Effect]) -> Ticket {
    match effects {
        [.., Effect::Load { ticket }] => *ticket,
        other => panic!("no load: {other:?}"),
    }
}

/// The lookup an answer asks for: its ticket and wait.
fn look(effects: &[Effect]) -> (Ticket, Duration) {
    match effects {
        [.., Effect::Look { ticket, after }] => (*ticket, *after),
        other => panic!("no lookup: {other:?}"),
    }
}

fn attach(effects: &[Effect]) -> (Ticket, String, StandIn) {
    match effects {
        [
            ..,
            Effect::Attach {
                ticket,
                turn_id,
                stand_in,
            },
        ] => (*ticket, turn_id.clone(), stand_in.clone()),
        other => panic!("no attach: {other:?}"),
    }
}

/// The events an effect list draws, in order.
fn drawn(effects: &[Effect]) -> Vec<Event> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Draw(parsed) => Some(parsed.event.clone()),
            _ => None,
        })
        .collect()
}

fn content(event: &Event) -> String {
    match event {
        Event::Response { content } => content.clone(),
        Event::TaskStarted { task_id, .. } => format!("start {task_id}"),
        Event::TaskCompleted { task_id, .. } => format!("end {task_id}"),
        Event::Error { code, details, .. } => format!("{code} {}", Value::Object(details.clone())),
        other => format!("{other:?}"),
    }
}

fn drawn_text(effects: &[Effect]) -> Vec<String> {
    drawn(effects).iter().map(content).collect()
}

/// A watcher whose thread opened with `history` and `status`, and the
/// effects of the opening's answer.
fn opened(history: &Anchors, answer: Option<Status>) -> (Watch, Vec<Effect>) {
    let mut watch = Watch::new();
    watch.feed_up();
    let ticket = load_ticket(&watch.open(THREAD));
    let effects = watch.loaded(ticket, answer, history);
    (watch, effects)
}

/// A watcher on an open thread, nothing running.
fn idle() -> Watch {
    let (watch, effects) = opened(&answered(&["m-1"]), no_turn());
    assert_eq!(effects, [Effect::Show { trim_at: None }]);
    assert_eq!(watch.showing(), Showing::Nothing);
    watch
}

/// Answers every lookup with `answer` until none is asked for; returns the
/// waits asked and the effects of the last answer.
fn answer_all(
    watch: &mut Watch,
    first: &[Effect],
    answer: &Option<Status>,
) -> (Vec<Duration>, Vec<Effect>) {
    let (mut ticket, after) = look(first);
    let mut waits = vec![after];
    loop {
        let effects = watch.looked(ticket, answer.clone());
        match effects.as_slice() {
            [
                Effect::Look {
                    ticket: next,
                    after,
                },
            ] => {
                ticket = *next;
                waits.push(*after);
            }
            _ => return (waits, effects),
        }
    }
}

fn marker_for(label: &str) -> StandIn {
    StandIn::Marker(marker(THREAD, label))
}

// W1, W2: turns started elsewhere are attached behind what stands in for
// their start.

#[test]
fn w1_a_scheduled_task_is_attached_from_its_start_behind_its_marker() {
    let mut watch = idle();
    let (ticket, after) = look(&watch.feed(&started("todo-1")));
    assert_eq!(after, Duration::ZERO, "looked for at once");
    assert_eq!(watch.showing(), Showing::Nothing, "nothing drawn yet");
    let effects = watch.looked(
        ticket,
        status(autonomous(
            turn("turn-a", Some("wake-1")),
            "Water the plants",
        )),
    );
    assert_eq!(effects.len(), 1, "{effects:?}");
    let (_, turn_id, stand_in) = attach(&effects);
    assert_eq!(turn_id, "turn-a");
    assert_eq!(stand_in, marker_for("Water the plants"));
    assert_eq!(
        watch.showing(),
        Showing::Watched,
        "the bar shows a turn running"
    );
}

#[test]
fn w2_another_devices_message_is_echoed_then_its_turn_attached() {
    let mut watch = idle();
    let first = watch.feed(&message("hello from the phone"));
    let (ticket, after) = look(&first);
    assert_eq!(after, Duration::ZERO);
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-2"))));
    let (_, turn_id, stand_in) = attach(&effects);
    assert_eq!(turn_id, "turn-b");
    assert_eq!(stand_in, StandIn::Echo("hello from the phone".to_owned()));
    assert_eq!(effects.len(), 1);
}

#[test]
fn a_message_of_the_assistant_or_a_fanout_copy_starts_no_lookup() {
    let mut watch = idle();
    let assistant = item(&json!({"type": "message_added", "thread_id": THREAD,
        "role": "assistant", "content": "x"}));
    assert_eq!(watch.feed(&assistant), []);
    let copy = item(&json!({"type": "task_started", "thread_id": THREAD,
        "task_id": "todo-1", "fanout": true}));
    assert_eq!(
        watch.feed(&copy),
        [],
        "a queued prompt's copy is not a start"
    );
    assert_eq!(
        watch.feed(&on(
            "thread-2",
            json!({"type": "task_started", "task_id": "x"})
        )),
        []
    );
}

// W3: a thread opened while a turn runs.

#[test]
fn w3_a_thread_opened_during_a_turn_is_drawn_to_its_anchor_then_the_turn_from_its_start() {
    let history = anchors(&[user("m-1"), reply(), user("m-2"), reply()]);
    let (watch, effects) = opened(&history, status(turn("turn-a", Some("m-2"))));
    assert_eq!(effects.len(), 2, "{effects:?}");
    assert_eq!(
        effects[0],
        Effect::Show {
            trim_at: Some("m-2".to_owned())
        },
        "the history is cut after the anchor first"
    );
    let (_, turn_id, stand_in) = attach(&effects);
    assert_eq!((turn_id.as_str(), stand_in), ("turn-a", StandIn::Nothing));
    assert_eq!(watch.showing(), Showing::Watched);
}

#[test]
fn w3_a_task_running_at_open_is_cut_at_its_hidden_anchor_and_given_its_marker() {
    let history = anchors(&[user("m-1"), reply(), stub("wake-1"), reply()]);
    let running = autonomous(turn("turn-a", Some("wake-1")), "Water the plants");
    let (_, effects) = opened(&history, status(running));
    assert_eq!(
        effects[0],
        Effect::Show {
            trim_at: Some("wake-1".to_owned())
        }
    );
    assert_eq!(attach(&effects).2, marker_for("Water the plants"));
}

#[test]
fn w3_an_anchor_missing_from_the_first_load_is_looked_for_in_one_more() {
    let running = turn("turn-a", Some("m-2"));
    let (mut watch, effects) = opened(&answered(&["m-1"]), status(running));
    let [Effect::Reload { ticket }] = effects[..] else {
        panic!("no reload: {effects:?}")
    };
    assert_eq!(watch.showing(), Showing::Nothing, "nothing drawn meanwhile");
    let stale = Ticket(ticket.0 - 1);
    assert_eq!(watch.reloaded(stale, &answered(&["m-1", "m-2"])), []);
    let effects = watch.reloaded(ticket, &answered(&["m-1", "m-2"]));
    assert_eq!(
        effects[0],
        Effect::Show {
            trim_at: Some("m-2".to_owned())
        }
    );
    assert_eq!(attach(&effects).1, "turn-a");
}

// W4: what is never attached.

#[test]
fn w4_a_finished_turn_at_open_is_never_attached() {
    let done = finished(turn("turn-a", Some("m-1")));
    let (watch, effects) = opened(&answered(&["m-1"]), status(done));
    assert_eq!(effects, [Effect::Show { trim_at: None }]);
    assert_eq!(watch.showing(), Showing::Nothing);
}

#[test]
fn w4_a_finished_turn_kept_by_the_status_is_never_attached_by_a_lookup() {
    // The status keeps a finished turn 300 s: a message's lookups see it.
    let mut watch = idle();
    let first = watch.feed(&message("hi"));
    let kept = status(finished(turn("turn-old", Some("m-1"))));
    let (waits, last) = answer_all(&mut watch, &first, &kept);
    assert_eq!(waits.len(), 4);
    assert_eq!(last, [], "its message is on screen: nothing to say");
    assert_eq!(watch.showing(), Showing::Nothing);
}

#[test]
fn w4_this_clients_own_turn_is_never_attached() {
    let mut watch = idle();
    watch.own_named("turn-own");
    let first = watch.feed(&message("hi"));
    let (_, last) = answer_all(&mut watch, &first, &status(turn("turn-own", Some("m-2"))));
    assert_eq!(last, []);
    // Nor at open, when it is the turn on screen: the thread opened again
    // in place under it, its stream over before the history came.
    let mut watch = Watch::new();
    watch.claimed(THREAD);
    watch.own_named("turn-own");
    let ticket = load_ticket(&watch.open(THREAD));
    assert_eq!(watch.own_ended(), []);
    let effects = watch.loaded(
        ticket,
        status(turn("turn-own", Some("m-1"))),
        &answered(&["m-1"]),
    );
    assert_eq!(effects, [Effect::Show { trim_at: None }]);
}

#[test]
fn a_turn_of_this_clients_a_switch_let_go_is_watched_when_its_thread_opens_again() {
    let mut watch = idle();
    watch.own_started();
    watch.own_named("turn-own");
    // Away to another thread while it runs, then back.
    watch.open("thread-2");
    let ticket = load_ticket(&watch.open(THREAD));
    let history = anchors(&[user("m-1"), reply(), user("m-2")]);
    let effects = watch.loaded(ticket, status(turn("turn-own", Some("m-2"))), &history);
    assert_eq!(attach(&effects).1, "turn-own", "{effects:?}");
    assert_eq!(watch.showing(), Showing::Watched);
}

#[test]
fn a_turn_that_ran_and_ended_between_lookups_is_said_once() {
    let mut watch = idle();
    let first = watch.feed(&message("quick one"));
    let gone = status(finished(turn("turn-q", Some("m-2"))));
    let (_, last) = answer_all(&mut watch, &first, &gone);
    assert_eq!(last, [Effect::Say(Note::RanUnseen)]);
    // The next lookup that sees it again says nothing.
    let first = watch.feed(&message("again"));
    let (_, last) = answer_all(&mut watch, &first, &gone);
    assert_eq!(last, []);
}

// W5: a message whose turn does not exist yet.

#[test]
fn w5_a_message_is_looked_for_again_until_its_turn_appears() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&message("hi")));
    let (ticket, after) = look(&watch.looked(ticket, None));
    assert_eq!(
        after,
        Duration::from_millis(400),
        "an unreadable status waits too"
    );
    let (ticket, after) = look(&watch.looked(ticket, no_turn()));
    assert_eq!(after, Duration::from_secs(1));
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-2"))));
    assert_eq!(attach(&effects).2, StandIn::Echo("hi".to_owned()));
}

#[test]
fn w5_a_message_whose_turn_never_appears_draws_and_says_nothing() {
    let mut watch = idle();
    let first = watch.feed(&message("hi"));
    let (waits, last) = answer_all(&mut watch, &first, &no_turn());
    assert_eq!(waits, LOOK_DELAYS, "at once, then 0.4 s, 1 s and 2 s");
    assert_eq!(last, []);
    assert_eq!(watch.showing(), Showing::Nothing);
}

// W6: turns said, not drawn.

#[test]
fn w6_a_live_turn_with_no_anchor_is_said_and_its_end_told_by_its_stream() {
    let running = autonomous(turn("turn-a", None), "Nightly digest");
    let (mut watch, effects) = opened(&answered(&["m-1"]), status(running));
    let [
        Effect::Show { trim_at: None },
        Effect::Say(Note::NotShown {
            why: Why::NoAnchor,
            ref source,
        }),
        Effect::Follow {
            ticket,
            ref turn_id,
            from_seq: 7,
        },
    ] = effects[..]
    else {
        panic!("{effects:?}")
    };
    assert_eq!(
        (source.as_str(), turn_id.as_str()),
        ("Nightly digest", "turn-a")
    );
    assert_eq!(watch.showing(), Showing::NotShown);
    assert_eq!(
        watch.followed(Ticket(ticket.0 + 1), FollowEnd::Done),
        [],
        "another stream's end"
    );
    assert_eq!(
        watch.followed(ticket, FollowEnd::Done),
        [Effect::Say(Note::Ended { error: None })]
    );
    assert_eq!(watch.showing(), Showing::Nothing);
}

#[test]
fn w6_a_truncated_turn_is_said_and_its_failure_told() {
    let running = TurnView {
        truncated: true,
        ..turn("turn-a", Some("m-1"))
    };
    let (mut watch, effects) = opened(&answered(&["m-1"]), status(running));
    assert!(
        matches!(
            &effects[..],
            [
                Effect::Show { trim_at: None },
                Effect::Say(Note::NotShown {
                    why: Why::Truncated,
                    ..
                }),
                Effect::Follow { .. }
            ]
        ),
        "{effects:?}"
    );
    let Some(Effect::Follow { ticket, .. }) = effects.last() else {
        unreachable!()
    };
    assert_eq!(
        watch.followed(*ticket, FollowEnd::Failed("rate limited".to_owned())),
        [Effect::Say(Note::Ended {
            error: Some("rate limited".to_owned())
        })]
    );
}

#[test]
fn w6_an_anchor_missing_twice_is_said_and_a_lost_stream_too() {
    let running = turn("turn-a", Some("m-9"));
    let (mut watch, effects) = opened(&answered(&["m-1"]), status(running));
    let [Effect::Reload { ticket }] = effects[..] else {
        panic!("{effects:?}")
    };
    let effects = watch.reloaded(ticket, &answered(&["m-1"]));
    assert!(
        matches!(
            &effects[..],
            [
                Effect::Show { trim_at: None },
                Effect::Say(Note::NotShown {
                    why: Why::AnchorMissing,
                    ..
                }),
                Effect::Follow { from_seq: 7, .. }
            ]
        ),
        "{effects:?}"
    );
    let Some(Effect::Follow { ticket, .. }) = effects.last() else {
        unreachable!()
    };
    assert_eq!(
        watch.followed(*ticket, FollowEnd::Lost),
        [Effect::Say(Note::LostTrack)]
    );
}

#[test]
fn w6_a_missed_start_with_no_copy_is_said_and_ended_by_its_task() {
    let mut watch = idle();
    let first = watch.feed(&output("todo-1", "half way"));
    let (waits, last) = answer_all(&mut watch, &first, &no_turn());
    assert_eq!(waits.len(), 4, "the turn may not exist yet");
    assert_eq!(
        last,
        [Effect::Say(Note::NotShown {
            why: Why::NoBuffer,
            source: String::new()
        })]
    );
    assert_eq!(watch.showing(), Showing::NotShown);
    assert_eq!(
        watch.feed(&output("todo-1", "more")),
        [],
        "nothing of it is drawn"
    );
    let failed = item(
        &json!({"type": "task_completed", "thread_id": THREAD, "task_id": "todo-1",
        "error": true, "content": "Task failed", "error_message": "tool crashed"}),
    );
    assert_eq!(
        watch.feed(&failed),
        [Effect::Say(Note::Ended {
            error: Some("tool crashed".to_owned())
        })]
    );
    assert_eq!(watch.showing(), Showing::Nothing);
}

#[test]
fn w6_the_notes_read_as_one_clean_line() {
    let note = Note::NotShown {
        why: Why::NoAnchor,
        source: "Water\nthe \x1b[31mplants".to_owned(),
    };
    assert_eq!(
        note.line(THREAD),
        "A turn (Water the plants) is running on this thread. It cannot be shown live (it \
         carries on an earlier turn); its reply will be in the thread."
    );
    // A reason only this client's insides explain is left out.
    let unexplained = Note::NotShown {
        why: Why::NoBuffer,
        source: String::new(),
    };
    assert_eq!(
        unexplained.line(THREAD),
        "A turn is running on this thread. It cannot be shown live; its reply will be in the \
         thread."
    );
    let failed = Note::Ended {
        error: Some(" \n".to_owned()),
    };
    assert_eq!(failed.line(THREAD), "The turn that was not shown failed.");
    let ended = Note::Ended { error: None };
    assert!(
        ended
            .line("f54a\ne823")
            .ends_with(" /thread switch f54a e823 opens the thread again and shows it."),
        "the command, on one line: {}",
        ended.line("f54a\ne823")
    );
}

// W7: drawn from the feed.

#[test]
fn w7_a_task_with_no_turn_to_attach_is_drawn_from_its_own_events_only() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    assert_eq!(watch.feed(&output("todo-1", "one")), []);
    assert_eq!(watch.feed(&output("todo-2", "other task")), []);
    let copy = item(
        &json!({"type": "response", "thread_id": THREAD, "task_id": "todo-1",
        "content": "copy", "fanout": true}),
    );
    assert_eq!(watch.feed(&copy), []);
    let effects = watch.looked(ticket, no_turn());
    assert_eq!(
        drawn_text(&effects),
        ["start todo-1", "one"],
        "kept events first"
    );
    assert_eq!(watch.showing(), Showing::Watched);
    assert_eq!(drawn_text(&watch.feed(&output("todo-1", "two"))), ["two"]);
    assert_eq!(watch.feed(&output("todo-2", "other task")), []);
    assert_eq!(watch.feed(&copy), []);
    assert_eq!(
        drawn_text(&watch.feed(&completed("todo-1"))),
        ["end todo-1"]
    );
    assert_eq!(watch.showing(), Showing::Nothing);
}

// W8: nothing twice.

#[test]
fn w8_a_turn_attached_takes_nothing_from_the_feed() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    assert_eq!(watch.feed(&output("todo-1", "kept while looking")), []);
    let effects = watch.looked(
        ticket,
        status(autonomous(turn("turn-a", Some("wake-1")), "x")),
    );
    assert_eq!(
        drawn(&effects),
        [],
        "what was kept is dropped: the stream has it"
    );
    let (attached, ..) = attach(&effects);
    for event in [
        started("todo-1"),
        output("todo-1", "again"),
        completed("todo-1"),
    ] {
        assert_eq!(watch.feed(&event), []);
    }
    assert_eq!(watch.feed(&message("typed elsewhere")), [], "it waits");
    assert_eq!(watch.attach_ended(Ticket(attached.0 + 1)), []);
    let after = watch.attach_ended(attached);
    assert!(
        matches!(after[..], [Effect::Look { .. }]),
        "then is looked for: {after:?}"
    );
    // The task's late output starts nothing either.
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    let (attached, ..) =
        attach(&watch.looked(ticket, status(autonomous(turn("turn-a", Some("w")), "x"))));
    assert_eq!(watch.attach_ended(attached), []);
    assert_eq!(watch.feed(&output("todo-1", "late")), []);
}

#[test]
fn w8_an_own_turn_on_screen_takes_nothing_from_the_feed() {
    let mut watch = idle();
    assert_eq!(watch.own_started(), []);
    assert_eq!(watch.showing(), Showing::Own);
    for event in [
        started("todo-1"),
        output("todo-1", "x"),
        completed("todo-1"),
        message("m"),
    ] {
        assert_eq!(watch.feed(&event), []);
    }
    let after = watch.own_ended();
    let (ticket, _) = look(&after);
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-3"))));
    assert_eq!(
        attach(&effects).2,
        StandIn::Echo("m".to_owned()),
        "the message waited"
    );
}

// Orderings.

#[test]
fn the_status_answering_before_task_started_attaches_and_the_late_start_changes_nothing() {
    let history = anchors(&[user("m-1"), reply(), stub("wake-1")]);
    let running = autonomous(turn("turn-a", Some("wake-1")), "Water the plants");
    let (mut watch, effects) = opened(&history, status(running));
    attach(&effects);
    assert_eq!(watch.feed(&started("todo-1")), []);
    assert_eq!(watch.feed(&output("todo-1", "x")), []);
}

#[test]
fn an_answer_with_a_stale_ticket_changes_nothing() {
    let mut watch = idle();
    let (first, _) = look(&watch.feed(&message("hi")));
    let (second, _) = look(&watch.looked(first, no_turn()));
    assert_eq!(watch.looked(first, status(turn("turn-b", Some("m-2")))), []);
    assert_eq!(watch.showing(), Showing::Nothing);
    attach(&watch.looked(second, status(turn("turn-b", Some("m-2")))));
}

#[test]
fn an_own_turn_starting_while_a_lookup_is_out_wins_and_the_message_waits() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&message("from the phone")));
    assert_eq!(watch.own_started(), []);
    assert_eq!(watch.showing(), Showing::Own);
    assert_eq!(
        watch.looked(ticket, status(turn("turn-b", Some("m-2")))),
        []
    );
    let (ticket, after) = look(&watch.own_ended());
    assert_eq!(after, Duration::ZERO);
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-2"))));
    assert_eq!(
        attach(&effects).2,
        StandIn::Echo("from the phone".to_owned())
    );
}

#[test]
fn task_completed_before_the_lookup_answers_draws_the_whole_task_once() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.feed(&output("todo-1", "one"));
    assert_eq!(watch.feed(&completed("todo-1")), []);
    // The status already shows the task's turn finished.
    let gone = status(finished(autonomous(turn("turn-a", Some("wake-1")), "x")));
    let effects = watch.looked(ticket, gone.clone());
    assert_eq!(drawn_text(&effects), ["start todo-1", "one", "end todo-1"]);
    assert_eq!(watch.showing(), Showing::Nothing);
    // A later lookup that sees that turn neither attaches nor says it.
    let first = watch.feed(&message("next"));
    let (_, last) = answer_all(&mut watch, &first, &gone);
    assert_eq!(last, []);
}

#[test]
fn a_second_task_started_while_one_is_drawn_ends_the_first_with_a_line() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.looked(ticket, no_turn());
    assert_eq!(watch.showing(), Showing::Watched);
    let effects = watch.feed(&started("todo-2"));
    assert_eq!(
        drawn_text(&effects),
        [r#"turn_lost {"cause":"superseded"}"#],
        "{effects:?}"
    );
    let (ticket, _) = look(&effects);
    assert_eq!(
        watch.feed(&output("todo-1", "late")),
        [],
        "the first is over"
    );
    let effects = watch.looked(ticket, no_turn());
    assert_eq!(drawn_text(&effects), ["start todo-2"]);
}

#[test]
fn the_feed_lost_during_a_feed_drawn_turn_ends_it_with_a_line_and_nothing_more_of_it() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.looked(ticket, no_turn());
    let effects = watch.feed_down();
    assert_eq!(drawn_text(&effects), [r#"turn_lost {"cause":"feed_lost"}"#]);
    assert_eq!(watch.showing(), Showing::Nothing);
    // Back, with nothing on screen: one lookup, which finds nothing.
    let (ticket, _) = look(&watch.feed_up());
    assert_eq!(watch.looked(ticket, no_turn()), []);
    // Its later output is no missed start: it is not looked for again.
    assert_eq!(watch.feed(&output("todo-1", "rest")), []);
    assert_eq!(watch.feed(&started("todo-1")), []);
}

#[test]
fn the_feed_lost_while_a_task_is_kept_draws_what_came_then_the_line() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.feed(&output("todo-1", "one"));
    assert_eq!(watch.feed_down(), []);
    let effects = watch.looked(ticket, no_turn());
    assert_eq!(
        drawn_text(&effects),
        ["start todo-1", "one", r#"turn_lost {"cause":"feed_lost"}"#]
    );
    assert_eq!(watch.showing(), Showing::Nothing);
}

#[test]
fn more_kept_than_the_bound_is_said_not_drawn() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.feed(&output("todo-1", &"x".repeat(KEEP_BYTES)));
    let effects = watch.looked(ticket, no_turn());
    assert_eq!(
        effects,
        [Effect::Say(Note::NotShown {
            why: Why::TooLong,
            source: String::new()
        })]
    );
    assert_eq!(drawn(&watch.feed(&output("todo-1", "more"))), []);
    assert_eq!(
        watch.feed(&completed("todo-1")),
        [Effect::Say(Note::Ended { error: None })]
    );
}

#[test]
fn a_task_with_no_anchor_whose_start_was_seen_is_drawn_from_the_feed() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    let effects = watch.looked(ticket, status(turn("turn-a", None)));
    assert_eq!(
        drawn_text(&effects),
        ["start todo-1"],
        "the feed has all of it"
    );
    assert_eq!(watch.showing(), Showing::Watched);
}

// The feed coming back (W13) and the screen being out of date.

#[test]
fn w13_the_feed_back_with_nothing_on_screen_looks_once() {
    let mut watch = idle();
    assert_eq!(watch.feed_up(), [], "already up");
    assert_eq!(watch.feed_down(), []);
    let first = watch.feed_up();
    let (waits, last) = answer_all(&mut watch, &first, &no_turn());
    assert_eq!(waits, [Duration::ZERO], "one lookup");
    assert_eq!(last, []);
    // The first connection looks once too, as a return does: the status
    // was read before the feed listened. Up again later, it does not.
    let mut watch = Watch::new();
    let ticket = load_ticket(&watch.open(THREAD));
    watch.loaded(ticket, no_turn(), &answered(&["m-1"]));
    let first = watch.feed_up();
    let (waits, last) = answer_all(&mut watch, &first, &no_turn());
    assert_eq!(waits, [Duration::ZERO], "one lookup");
    assert_eq!(last, []);
    assert_eq!(watch.feed_up(), [], "already up");
}

#[test]
fn w13_the_feed_back_during_an_own_turn_looks_for_nothing() {
    let mut watch = idle();
    watch.own_started();
    watch.feed_down();
    assert_eq!(watch.feed_up(), []);
    assert_eq!(watch.own_ended(), [], "not after it either");
}

#[test]
fn a_turn_found_after_the_feed_was_back_whose_message_was_missed_reopens_the_thread() {
    let mut watch = idle();
    watch.feed_down();
    let (ticket, _) = look(&watch.feed_up());
    // Its message came while the feed was away: the screen lacks it.
    let effects = watch.looked(ticket, status(turn("turn-a", Some("m-2"))));
    assert_eq!(effects, [Effect::Reopen]);
    assert_eq!(watch.showing(), Showing::Nothing);
    let history = anchors(&[user("m-1"), reply(), user("m-2"), reply()]);
    let ticket = load_ticket(&watch.open(THREAD));
    let effects = watch.loaded(ticket, status(turn("turn-a", Some("m-2"))), &history);
    assert_eq!(attach(&effects).1, "turn-a");
}

#[test]
fn a_tasks_turn_found_after_the_feed_was_back_reopens_rather_than_attaching_behind_a_marker() {
    // Turns may have run start to end while the feed was away: the screen
    // is read again rather than the task's turn added under a stale one.
    let mut watch = idle();
    watch.feed_down();
    let (ticket, _) = look(&watch.feed_up());
    let running = autonomous(turn("turn-a", Some("wake-9")), "Nightly digest");
    assert_eq!(watch.looked(ticket, status(running)), [Effect::Reopen]);
}

#[test]
fn a_turn_found_after_the_feed_was_back_whose_message_ends_the_screen_is_attached() {
    let history = anchors(&[user("m-1"), reply(), user("m-2")]);
    let (mut watch, effects) = opened(&history, no_turn());
    // Its message unanswered at open: looked for again, in vain.
    let (waits, last) = answer_all(&mut watch, &effects, &no_turn());
    assert_eq!(waits.len(), 3);
    assert_eq!(last, []);
    watch.feed_down();
    let (ticket, _) = look(&watch.feed_up());
    let effects = watch.looked(ticket, status(turn("turn-a", Some("m-2"))));
    assert_eq!(
        attach(&effects).2,
        StandIn::Nothing,
        "the screen ends at its message"
    );
}

#[test]
fn a_live_turn_with_nothing_to_stand_in_for_its_message_reopens_the_thread() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&output("", "an interactive turn's output")));
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-7"))));
    assert_eq!(effects, [Effect::Reopen]);
}

// W12: a switch in every state.

/// A watcher in each state, named, with the stream it holds if any.
fn every_state() -> Vec<(&'static str, Watch, Option<Ticket>)> {
    let mut states = Vec::new();

    let mut loading = Watch::new();
    loading.open(THREAD);
    states.push(("opening", loading, None));

    let (reloading, _) = opened(&answered(&["m-1"]), status(turn("turn-a", Some("m-9"))));
    states.push(("reloading", reloading, None));

    states.push(("idle", idle(), None));

    let mut looking = idle();
    looking.feed(&message("hi"));
    states.push(("looking", looking, None));

    let mut own = idle();
    own.own_started();
    states.push(("own", own, None));

    let (attached, effects) = opened(&answered(&["m-1"]), status(turn("turn-a", Some("m-1"))));
    let held = attach(&effects).0;
    states.push(("attached", attached, Some(held)));

    let mut drawn = idle();
    let (ticket, _) = look(&drawn.feed(&started("todo-1")));
    drawn.looked(ticket, no_turn());
    states.push(("feed-drawn", drawn, None));

    let (said, effects) = opened(&answered(&["m-1"]), status(turn("turn-a", None)));
    let Some(Effect::Follow { ticket, .. }) = effects.last() else {
        unreachable!()
    };
    states.push(("not shown, followed", said, Some(*ticket)));

    let mut missed = idle();
    let first = missed.feed(&output("todo-1", "x"));
    answer_all(&mut missed, &first, &no_turn());
    states.push(("not shown, no copy", missed, None));

    states
}

#[test]
fn w12_a_switch_in_any_state_lets_its_stream_go_and_opens_the_new_thread() {
    for (name, mut watch, held) in every_state() {
        let old_tickets: Vec<Ticket> = (1..=watch.next_ticket).map(Ticket).collect();
        let effects = watch.open("thread-2");
        let release = held.map(|ticket| Effect::Release { ticket });
        let ticket = load_ticket(&effects);
        assert_eq!(
            effects,
            release
                .into_iter()
                .chain([Effect::Load { ticket }])
                .collect::<Vec<_>>(),
            "{name}"
        );
        assert_eq!(watch.showing(), Showing::Nothing, "{name}");
        // Nothing of the old thread reaches the new one.
        for old in old_tickets {
            assert_eq!(
                watch.looked(old, status(turn("turn-z", Some("m-1")))),
                [],
                "{name}"
            );
            assert_eq!(watch.attach_ended(old), [], "{name}");
            assert_eq!(watch.followed(old, FollowEnd::Done), [], "{name}");
            assert_eq!(watch.reloaded(old, &answered(&["m-9"])), [], "{name}");
            assert_eq!(
                watch.loaded(old, no_turn(), &answered(&["m-1"])),
                [],
                "{name}"
            );
        }
        for event in [started("todo-9"), output("todo-1", "x"), message("hi")] {
            assert_eq!(watch.feed(&event), [], "{name}: the old thread's feed");
        }
        // The new thread's own lookup runs.
        let history = anchors(&[user("n-1"), reply(), user("n-2")]);
        let effects = watch.loaded(ticket, status(turn("turn-n", Some("n-2"))), &history);
        assert_eq!(attach(&effects).1, "turn-n", "{name}");
    }
}

#[test]
fn leaving_lets_the_stream_go_and_answers_after_it_change_nothing() {
    for (name, mut watch, held) in every_state() {
        let old_max = watch.next_ticket;
        let old_tickets: Vec<Ticket> = (1..=old_max).map(Ticket).collect();
        let effects = watch.left();
        let release: Vec<Effect> = held
            .map(|ticket| Effect::Release { ticket })
            .into_iter()
            .collect();
        assert_eq!(effects, release, "{name}");
        for old in old_tickets {
            assert_eq!(
                watch.looked(old, status(turn("turn-z", Some("m-1")))),
                [],
                "{name}"
            );
            assert_eq!(watch.attach_ended(old), [], "{name}");
        }
        assert_eq!(watch.feed(&message("hi")), [], "{name}: no thread open");
        let ticket = load_ticket(&watch.open(THREAD));
        assert!(
            ticket.0 > old_max,
            "{name}: tickets are never reused, so a late answer cannot pass for a new one"
        );
    }
}

#[test]
fn an_own_turn_overtaking_a_watched_one_releases_it_with_a_line() {
    let (mut watch, effects) = opened(&answered(&["m-1"]), status(turn("turn-a", Some("m-1"))));
    let (held, ..) = attach(&effects);
    let effects = watch.own_started();
    assert_eq!(effects[0], Effect::Release { ticket: held });
    assert_eq!(
        drawn_text(&effects),
        [r#"turn_lost {"cause":"superseded"}"#]
    );
    assert_eq!(watch.showing(), Showing::Own);
    assert_eq!(watch.attach_ended(held), []);
}

#[test]
fn an_own_turn_begun_while_the_history_is_loaded_again_holds_it() {
    let running = turn("turn-a", Some("m-2"));
    let (mut watch, effects) = opened(&answered(&["m-1"]), status(running));
    let [Effect::Reload { ticket }] = effects[..] else {
        panic!("{effects:?}")
    };
    assert_eq!(watch.own_started(), []);
    let effects = watch.reloaded(ticket, &answered(&["m-1", "m-2"]));
    assert_eq!(
        effects,
        [Effect::Show { trim_at: None }],
        "no attach under an own turn"
    );
    assert_eq!(watch.showing(), Showing::Own);
    let after = watch.own_ended();
    assert_eq!(after, []);
    assert_eq!(watch.showing(), Showing::Nothing);
}

#[test]
fn an_own_turn_stays_on_screen_when_its_thread_is_opened_again_in_place() {
    let mut watch = idle();
    watch.own_started();
    let ticket = load_ticket(&watch.open(THREAD));
    assert_eq!(watch.showing(), Showing::Own);
    let effects = watch.loaded(
        ticket,
        status(turn("turn-a", Some("m-1"))),
        &answered(&["m-1"]),
    );
    assert_eq!(effects, [Effect::Show { trim_at: None }]);
    assert_eq!(watch.showing(), Showing::Own);
    // Another thread is not under it.
    let mut watch = idle();
    watch.own_started();
    let ticket = load_ticket(&watch.open("thread-2"));
    assert_eq!(watch.showing(), Showing::Nothing);
    let history = anchors(&[user("n-1"), reply(), user("n-2")]);
    let effects = watch.loaded(ticket, status(turn("turn-n", Some("n-2"))), &history);
    assert_eq!(attach(&effects).1, "turn-n");
}

#[test]
fn an_own_turn_begun_while_the_thread_loads_holds_it() {
    let mut watch = Watch::new();
    let ticket = load_ticket(&watch.open(THREAD));
    assert_eq!(watch.own_started(), []);
    assert_eq!(watch.showing(), Showing::Own);
    let effects = watch.loaded(
        ticket,
        status(turn("turn-a", Some("m-1"))),
        &answered(&["m-1"]),
    );
    assert_eq!(
        effects,
        [Effect::Show { trim_at: None }],
        "no attach under an own turn"
    );
    assert_eq!(watch.showing(), Showing::Own);
}

#[test]
fn a_feed_event_reads_its_fanout_mark_and_task_with_pythons_truth() {
    let payload = r#"{"type": "response", "thread_id": "t", "task_id": "todo-1", "content": "x", "fanout": "yes"}"#;
    let event = FeedEvent::read(payload).expect("read");
    assert!(event.fanout);
    assert_eq!(event.task_id, "todo-1");
    assert_eq!(event.size, payload.len());
    let plain =
        FeedEvent::read(r#"{"type": "response", "thread_id": "t", "fanout": 0}"#).expect("read");
    assert!(!plain.fanout);
    assert_eq!(plain.task_id, "");
    assert_eq!(FeedEvent::read("not json"), None);
    // Python writes a figure that is no number as a bare `NaN`; the marks
    // beside it still count, and so does what the event holds.
    let odd = r#"{"type": "response", "thread_id": "t", "task_id": "todo-1", "content": "x",
        "fanout": true, "cost": NaN, "rate": [-Infinity]}"#;
    let event = FeedEvent::read(odd).expect("read");
    assert!(event.fanout, "still a copy of another turn's event");
    assert_eq!(event.task_id, "todo-1");
    assert_eq!(event.size, odd.len());
    assert_eq!(event.parsed.thread_id.as_deref(), Some("t"));
    assert!(
        matches!(&event.parsed.event, Event::Response { content } if content == "x"),
        "{:?}",
        event.parsed.event
    );
    // What is no object has no marks.
    let list = FeedEvent::read(r#"["fanout", "task_id"]"#).expect("a diagnostic");
    assert!(!list.fanout && list.task_id.is_empty());
}

// The session's three extra inputs: a thread made by this client's first
// message, a reopen whose load failed, and the task drawn from the feed.

#[test]
fn a_thread_made_by_this_clients_first_message_is_watched_once_its_turn_ends() {
    let mut watch = Watch::new();
    watch.feed_up();
    assert_eq!(watch.own_started(), []);
    watch.claimed(THREAD);
    assert_eq!(watch.showing(), Showing::Own, "its own turn is on screen");
    assert_eq!(watch.feed(&started("todo-1")), [], "W8: nothing under it");
    assert_eq!(watch.own_ended(), []);
    assert_eq!(watch.showing(), Showing::Nothing);
    let (_, after) = look(&watch.feed(&started("todo-2")));
    assert_eq!(after, Duration::ZERO, "W1 on the new thread");
    // A thread already open is not taken over.
    let mut watch = idle();
    watch.claimed("thread-2");
    assert_eq!(watch.showing(), Showing::Nothing);
    assert_eq!(
        watch.feed(&on(
            "thread-2",
            json!({"type": "task_started", "task_id": "x"})
        )),
        []
    );
}

#[test]
fn a_reopen_whose_load_failed_leaves_the_screen_watched_as_it_was() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&output("", "an interactive turn's output")));
    assert_eq!(
        watch.looked(ticket, status(turn("turn-b", Some("m-7")))),
        [Effect::Reopen]
    );
    // A message waiting meanwhile is looked for once the reopen is given up.
    assert_eq!(watch.feed(&message("from the phone")), []);
    let (ticket, after) = look(&watch.reopen_failed());
    assert_eq!(after, Duration::ZERO);
    let effects = watch.looked(ticket, status(turn("turn-c", Some("m-2"))));
    assert_eq!(
        attach(&effects).2,
        StandIn::Echo("from the phone".to_owned())
    );
    // Outside a reopen it changes nothing.
    let mut watch = idle();
    assert_eq!(watch.reopen_failed(), []);
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    assert_eq!(watch.reopen_failed(), []);
    assert_eq!(
        watch.looked(ticket, no_turn()).len(),
        1,
        "its lookup still stands: the task is drawn from the feed"
    );
}

#[test]
fn the_task_drawn_from_the_feed_is_named_and_no_other() {
    let mut watch = idle();
    assert_eq!(watch.feed_task(), None);
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    assert_eq!(watch.feed_task(), None, "looking, not drawing");
    watch.looked(ticket, no_turn());
    assert_eq!(watch.feed_task(), Some("todo-1"));
    watch.feed(&completed("todo-1"));
    assert_eq!(watch.feed_task(), None);
}

// The review's cases: the feed's late tail of a turn shown, the first feed
// connection, a message a watched turn took in.

/// A task's turn attached at thread open (its start never seen on the feed),
/// over and done on screen; then the feed, slower than the attach stream,
/// delivers the turn's last chunk and its completion.
#[test]
fn the_feeds_late_tail_of_a_turn_attached_at_open_changes_nothing() {
    let history = anchors(&[user("m-1"), reply(), stub("wake-1")]);
    let running = autonomous(turn("turn-a", Some("wake-1")), "Water the plants");
    let (mut watch, effects) = opened(&history, status(running.clone()));
    let (ticket, _, _) = attach(&effects);
    // Mirrored output while attached: ignored, as W8 says.
    assert_eq!(watch.feed(&output("todo-1", "words")), []);
    assert_eq!(watch.attach_ended(ticket), []);
    // The attach stream's done and end were read before the feed's tail.
    let late = watch.feed(&output("todo-1", "last words"));
    assert_eq!(
        late,
        [],
        "a late chunk of the turn just shown is no missed start"
    );
}

#[test]
fn the_feeds_late_tail_says_nothing_of_a_turn_shown_whole() {
    let history = anchors(&[user("m-1"), reply(), stub("wake-1")]);
    let running = autonomous(turn("turn-a", Some("wake-1")), "Water the plants");
    let (mut watch, effects) = opened(&history, status(running.clone()));
    let (ticket, _, _) = attach(&effects);
    watch.attach_ended(ticket);
    let first = watch.feed(&output("todo-1", "last words"));
    // Its completion arrives while the needless lookups are out.
    assert_eq!(watch.feed(&completed("todo-1")), []);
    let (_, last) = answer_all(&mut watch, &first, &status(finished(running)));
    assert!(
        !last.iter().any(|effect| matches!(effect, Effect::Say(_))),
        "nothing is said about a turn that was shown whole: {last:?}"
    );
}

/// The first feed connection comes up after the thread's status was read
/// at launch: a message another device sent in between is lost.
#[test]
fn the_first_feed_up_after_the_launch_read_looks_once() {
    let mut watch = Watch::new();
    let ticket = load_ticket(&watch.open(THREAD));
    assert_eq!(
        watch.loaded(ticket, no_turn(), &answered(&["m-1"])),
        [Effect::Show { trim_at: None }]
    );
    let up = watch.feed_up();
    assert!(
        matches!(up.as_slice(), [Effect::Look { .. }]),
        "the gap between the status read and the feed is looked into: {up:?}"
    );
}

/// Another device's message that a watched turn took in mid-turn is still
/// waiting here when that turn ends (nothing told the machine it was taken
/// in); the device's next message starts a turn while the leftover is
/// looked for. Either message may be the one that turn answers: the thread
/// is read again rather than either echoed.
#[test]
fn a_message_absorbed_by_a_watched_turn_is_not_echoed_for_the_next_one() {
    let mut watch = idle();
    let first = watch.feed(&message("first from the phone"));
    let (ticket, _) = look(&first);
    let (a, _, _) = attach(&watch.looked(ticket, status(turn("turn-a", Some("m-a")))));
    // Sent while turn-a runs: it goes into turn-a (its stream draws it).
    assert_eq!(watch.feed(&message("second, steered into turn-a")), []);
    let (ticket, _) = look(&watch.attach_ended(a));
    let again = watch.looked(ticket, status(finished(turn("turn-a", Some("m-a")))));
    let (ticket, _) = look(&again);
    // The phone sends a third message: it becomes turn-b.
    assert_eq!(watch.feed(&message("third from the phone")), []);
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-b"))));
    assert_eq!(effects, [Effect::Reopen], "no guess is echoed");
    // Read again, the history holds both messages and turn-b's: drawn to
    // it, then attached.
    let history = anchors(&[user("m-a"), reply(), user("m-b")]);
    let ticket = load_ticket(&watch.open(THREAD));
    let effects = watch.loaded(ticket, status(turn("turn-b", Some("m-b"))), &history);
    assert_eq!(attach(&effects).2, StandIn::Nothing);
}

/// The same, with the turn's stream showing it took the second message in:
/// nothing is left to guess, and the next turn is the third message's.
#[test]
fn a_message_the_turn_on_screen_took_in_is_not_looked_for() {
    let mut watch = idle();
    let first = watch.feed(&message("first from the phone"));
    let (ticket, _) = look(&first);
    let (a, _, _) = attach(&watch.looked(ticket, status(turn("turn-a", Some("m-a")))));
    assert_eq!(watch.feed(&message("second, steered into turn-a")), []);
    watch.taken_in("second, steered into turn-a");
    assert_eq!(watch.attach_ended(a), [], "nothing left to look for");
    let (ticket, _) = look(&watch.feed(&message("third from the phone")));
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-b"))));
    assert_eq!(
        attach(&effects).2,
        StandIn::Echo("third from the phone".to_owned()),
        "turn-b answers the third message"
    );
}

/// One message waiting with nothing else behind it is the turn's to echo,
/// even if it waited behind another turn: nothing else could be answered.
#[test]
fn a_lone_message_that_waited_behind_a_turn_is_echoed_for_the_turn_found() {
    let mut watch = idle();
    watch.own_started();
    assert_eq!(watch.feed(&message("sent while the own turn ran")), []);
    let (ticket, _) = look(&watch.own_ended());
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-b"))));
    assert_eq!(
        attach(&effects).2,
        StandIn::Echo("sent while the own turn ran".to_owned())
    );
}

// A history that ends at a message nothing answered yet (W5 at open).

#[test]
fn a_history_ending_unanswered_at_open_is_looked_at_again_until_its_turn_appears() {
    let history = anchors(&[user("m-1"), reply(), user("m-2")]);
    let (mut watch, effects) = opened(&history, no_turn());
    assert_eq!(effects[0], Effect::Show { trim_at: None });
    let (ticket, after) = look(&effects);
    assert_eq!(after, LOOK_DELAYS[1], "the open's read was the first");
    let (ticket, after) = look(&watch.looked(ticket, no_turn()));
    assert_eq!(after, LOOK_DELAYS[2]);
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-2"))));
    assert_eq!(
        attach(&effects).2,
        StandIn::Nothing,
        "the screen ends at its message"
    );
}

#[test]
fn a_history_ending_at_a_message_the_status_says_was_answered_is_not_looked_at_again() {
    let history = anchors(&[user("m-1"), reply(), user("m-2")]);
    // The turn that answered it failed: nothing was added after it.
    let (_, effects) = opened(&history, status(finished(turn("turn-b", Some("m-2")))));
    assert_eq!(effects, [Effect::Show { trim_at: None }]);
}

// A trigger that joins a lookup already out is looked for once after it.

#[test]
fn a_task_started_while_the_first_feeds_lookup_is_out_is_attached_from_a_later_answer() {
    let mut watch = Watch::new();
    let ticket = load_ticket(&watch.open(THREAD));
    watch.loaded(ticket, no_turn(), &answered(&["m-1"]));
    let (ticket, _) = look(&watch.feed_up());
    assert_eq!(watch.feed(&started("todo-1")), [], "it joins");
    // The answer out was read before the task began.
    let (ticket, after) = look(&watch.looked(ticket, no_turn()));
    assert_eq!(after, LOOK_DELAYS[1]);
    let running = autonomous(turn("turn-a", Some("wake-1")), "Water the plants");
    let effects = watch.looked(ticket, status(running));
    assert_eq!(attach(&effects).2, marker_for("Water the plants"));
}

// N1: a notice of a task looked for is kept and drawn once, as its turn is.

fn notice(task: &str) -> FeedEvent {
    item(
        &json!({"type": "auth_prompt", "thread_id": THREAD, "task_id": task,
        "provider": "GitHub", "request_code": "gh-7", "prompt_id": "p-1", "event_id": "e-1"}),
    )
}

fn notices_drawn(effects: &[Effect]) -> usize {
    drawn(effects)
        .iter()
        .filter(|event| matches!(event, Event::Notice { .. }))
        .count()
}

#[test]
fn a_notice_while_a_task_is_looked_for_is_drawn_with_its_turn_drawn_from_the_feed() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    assert_eq!(watch.feed(&notice("todo-1")), []);
    watch.feed(&output("todo-1", "after the notice"));
    let effects = watch.looked(ticket, no_turn());
    assert_eq!(notices_drawn(&effects), 1, "{effects:?}");
    let order = drawn_text(&effects);
    let at = |needle: &str| order.iter().position(|text| text.contains(needle));
    assert!(at("Notice") < at("after the notice"), "in order: {order:?}");
}

#[test]
fn a_notice_while_a_task_is_looked_for_is_drawn_under_the_line_that_says_its_turn() {
    // Its start missed and no copy of its turn: said, its notice drawn.
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&output("todo-1", "words")));
    watch.feed(&notice("todo-1"));
    let (_, last) = answer_all(
        &mut watch,
        &[Effect::Look {
            ticket,
            after: Duration::ZERO,
        }],
        &no_turn(),
    );
    assert!(
        matches!(
            &last[0],
            Effect::Say(Note::NotShown {
                why: Why::NoBuffer,
                ..
            })
        ),
        "{last:?}"
    );
    assert_eq!(notices_drawn(&last), 1, "{last:?}");
    // Ran start to end unseen: said, its notice drawn.
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&output("todo-2", "words")));
    watch.feed(&notice("todo-2"));
    watch.feed(&completed("todo-2"));
    let (_, last) = answer_all(
        &mut watch,
        &[Effect::Look {
            ticket,
            after: Duration::ZERO,
        }],
        &no_turn(),
    );
    assert_eq!(last[0], Effect::Say(Note::RanUnseen));
    assert_eq!(notices_drawn(&last), 1, "{last:?}");
}

#[test]
fn a_notice_while_a_task_is_looked_for_is_not_drawn_when_its_stream_is_attached() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.feed(&notice("todo-1"));
    let running = autonomous(turn("turn-a", Some("wake-1")), "Water the plants");
    let effects = watch.looked(ticket, status(running));
    attach(&effects);
    assert_eq!(notices_drawn(&effects), 0, "the stream carries its own");
}

// Low 5: a task that starts while another turn is attached is not its tail.

#[test]
fn a_notice_with_no_task_is_never_kept_with_a_missed_start_with_no_task() {
    let mut watch = idle();
    let first = watch.feed(&output("", "no task named"));
    assert_eq!(watch.feed(&notice("")), []);
    let (_, last) = answer_all(&mut watch, &first, &no_turn());
    assert!(
        matches!(last.as_slice(), [Effect::Say(Note::NotShown { .. }), ..]),
        "{last:?}"
    );
    assert_eq!(
        notices_drawn(&last),
        0,
        "a notice of no task is the session's"
    );
}

#[test]
fn a_task_started_while_a_turn_is_attached_is_looked_for_once_its_output_comes() {
    let history = anchors(&[user("m-1"), reply(), stub("wake-1")]);
    let running = autonomous(turn("turn-a", Some("wake-1")), "Water the plants");
    let (mut watch, effects) = opened(&history, status(running));
    let (ticket, _, _) = attach(&effects);
    watch.feed(&output("todo-1", "turn-a's copy"));
    assert_eq!(watch.feed(&started("todo-2")), []);
    assert_eq!(watch.feed(&output("todo-2", "the next turn's words")), []);
    assert_eq!(watch.attach_ended(ticket), []);
    assert_eq!(watch.feed(&output("todo-1", "turn-a's late tail")), []);
    let more = watch.feed(&output("todo-2", "more of the next turn"));
    assert!(
        matches!(more.as_slice(), [Effect::Look { .. }]),
        "a missed start: {more:?}"
    );
}

#[test]
fn a_missed_start_whose_lookups_find_only_a_finished_turn_never_shown_ran_unseen() {
    let mut watch = idle();
    let first = watch.feed(&output("todo-9", "words"));
    let ended = status(finished(turn("turn-z", Some("m-z"))));
    let (_, last) = answer_all(&mut watch, &first, &ended);
    assert_eq!(last, [Effect::Say(Note::RanUnseen)]);
}

#[test]
fn a_text_taken_in_takes_one_waiting_copy_of_it() {
    let mut watch = idle();
    watch.own_started();
    watch.feed(&message("yes"));
    watch.feed(&message("yes"));
    watch.taken_in("yes");
    // One "yes" still waits for its turn.
    let (ticket, _) = look(&watch.own_ended());
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-b"))));
    assert_eq!(attach(&effects).2, StandIn::Echo("yes".to_owned()));
    assert_eq!(watch.attach_ended(attach(&effects).0), [], "none left");
}

// Cases the review's mutations showed no test reached.

#[test]
fn a_live_turn_whose_message_is_on_screen_with_more_after_it_reopens_the_thread() {
    // m-1 is answered on screen, yet a turn on it runs: the screen is out
    // of date with the thread.
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&message("hello")));
    let effects = watch.looked(ticket, status(turn("turn-r", Some("m-1"))));
    assert_eq!(effects, [Effect::Reopen]);
}

#[test]
fn w6_a_missed_start_that_ends_while_it_is_looked_for_is_said_to_have_run_unseen() {
    let mut watch = idle();
    let first = watch.feed(&output("todo-1", "words"));
    assert_eq!(watch.feed(&completed("todo-1")), []);
    let (waits, last) = answer_all(&mut watch, &first, &no_turn());
    assert_eq!(waits.len(), LOOK_DELAYS.len());
    assert_eq!(last, [Effect::Say(Note::RanUnseen)]);
    assert_eq!(
        watch.showing(),
        Showing::Nothing,
        "not left waiting for an end"
    );
}

#[test]
fn w7_another_tasks_completion_does_not_end_the_turn_drawn_from_the_feed() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.looked(ticket, no_turn());
    assert_eq!(watch.feed_task(), Some("todo-1"));
    assert_eq!(watch.feed(&completed("todo-2")), []);
    assert_eq!(watch.feed_task(), Some("todo-1"), "still drawn");
    assert_eq!(drawn_text(&watch.feed(&output("todo-1", "more"))), ["more"]);
}

#[test]
fn nothing_of_a_task_is_kept_after_the_feed_dropped_while_it_was_looked_for() {
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.feed(&output("todo-1", "before the drop"));
    watch.feed_down();
    watch.feed_up();
    watch.feed(&output("todo-1", "after the drop"));
    let effects = watch.looked(ticket, no_turn());
    let text = drawn_text(&effects);
    assert!(
        text.iter().any(|line| line == "before the drop"),
        "{text:?}"
    );
    assert!(
        !text.iter().any(|line| line == "after the drop"),
        "{text:?}"
    );
}

#[test]
fn a_turn_on_a_message_already_attached_is_never_echoed_as_another_ones() {
    // turn-b answered "hello" (echoed, its anchor learned when attached);
    // a turn found later on that same message carries it on: the screen
    // is read again rather than "again" echoed for it.
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&message("hello")));
    let (b, _, _) = attach(&watch.looked(ticket, status(turn("turn-b", Some("m-2")))));
    watch.attach_ended(b);
    let (ticket, _) = look(&watch.feed(&message("again")));
    let effects = watch.looked(ticket, status(turn("turn-c", Some("m-2"))));
    assert_eq!(effects, [Effect::Reopen]);
}

#[test]
fn a_message_that_joined_a_lookup_while_others_wait_is_not_guessed() {
    // A task's lookup is out; the phone's message joins it, another waits.
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&started("todo-1")));
    watch.feed(&message("first"));
    watch.feed(&message("second"));
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-b"))));
    assert_eq!(effects, [Effect::Reopen]);
}

#[test]
fn a_message_sent_at_rest_is_echoed_for_the_turn_found_with_another_waiting() {
    // Nothing ran when it came, so nothing took it in: the turn found is
    // its own, whatever came after it.
    let mut watch = idle();
    let (ticket, _) = look(&watch.feed(&message("first")));
    watch.feed(&message("second"));
    let effects = watch.looked(ticket, status(turn("turn-b", Some("m-b"))));
    assert_eq!(attach(&effects).2, StandIn::Echo("first".to_owned()));
}
