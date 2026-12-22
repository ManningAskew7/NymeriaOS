//! Turns this client did not start, in the session (plan-m5 behaviors W1 to
//! W13, N1, U1 and decision 7): what is looked for, what is drawn and only
//! once, what steering, stopping and leaving do while one is on screen. The
//! server's answers (status reads, streams) are given by hand.

use nym_core::state::OnServer;
use nym_core::watch::{Status, Ticket, TurnView};
use serde_json::Value;

use super::commands::{answer, form_fixture, opened_thread, run};
use super::*;

/// The lookups among `effects`.
pub(super) fn looks(effects: &[Effect]) -> Vec<(Ticket, Duration)> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Watch(WatchEffect::Look { ticket, after, .. }) => Some((*ticket, *after)),
            _ => None,
        })
        .collect()
}

/// The streams of turns this client did not start that `effects` open:
/// ticket, turn, and where they are read from (`None`: drawn from the
/// start).
pub(super) fn streams(effects: &[Effect]) -> Vec<(Ticket, String, Option<u64>)> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Watch(WatchEffect::Read {
                ticket,
                turn_id,
                from_seq,
                ..
            }) => Some((*ticket, turn_id.clone(), *from_seq)),
            _ => None,
        })
        .collect()
}

fn let_go(effects: &[Effect]) -> Vec<Ticket> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Watch(WatchEffect::Unread(ticket)) => Some(*ticket),
            _ => None,
        })
        .collect()
}

pub(super) fn live(turn_id: &str, anchor: Option<&str>) -> TurnView {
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

pub(super) fn scheduled(turn_id: &str, anchor: &str, label: &str) -> TurnView {
    TurnView {
        autonomous: true,
        source_label: label.to_owned(),
        ..live(turn_id, Some(anchor))
    }
}

pub(super) fn status(turn: TurnView) -> Option<Status> {
    Some(Status { turn: Some(turn) })
}

/// How many times `text` is in the session's transcript.
fn count(chat: &Chat, text: &str) -> usize {
    format!("{:?}", chat.session.transcript)
        .matches(text)
        .count()
}

/// The one lookup among `effects`, answered with `answer`.
pub(super) fn answer_look(
    chat: &mut Chat,
    effects: &[Effect],
    answer: Option<Status>,
    now: Duration,
) -> Vec<Effect> {
    let found = looks(effects);
    assert_eq!(found.len(), 1, "one lookup: {effects:?}");
    chat.heard(
        Heard::Looked {
            ticket: found[0].0,
            status: answer,
        },
        now,
    )
}

/// The one stream `effects` open to draw a turn.
pub(super) fn drawn_stream(effects: &[Effect], turn_id: &str) -> Ticket {
    let opened = streams(effects);
    assert_eq!(opened.len(), 1, "{effects:?}");
    assert_eq!((opened[0].1.as_str(), opened[0].2), (turn_id, None));
    opened[0].0
}

pub(super) fn task_started(task: &str) -> Value {
    json!({"type": "task_started", "thread_id": THREAD, "task_id": task,
        "prompt": format!("Work on TODO {task}: Water the plants"), "todo_id": task})
}

/// A session with a scheduled task's turn on screen, read from `stream`.
pub(super) fn watching() -> (Chat, Ticket) {
    let mut chat = ready();
    let effects = feed(&mut chat, feed_event(task_started("todo-1"))).expect("a lookup");
    let effects = answer_look(
        &mut chat,
        &effects,
        status(scheduled("turn-a", "wake-1", "Water the plants")),
        at(5),
    );
    let stream = drawn_stream(&effects, "turn-a");
    (chat, stream)
}

/// The turn's `done`, with what it used.
fn done_with_usage() -> TurnUpdate {
    wire(
        json!({"type": "done", "thread_id": THREAD, "model": "model-x", "seq": 9,
        "context_stats": {"total_tokens": 48321, "context_limit": 200_000,
            "input_tokens": 1200, "output_tokens": 300}}),
    )
}

// ----- W1, W2, W3: drawn once --------------------------------------------------

#[test]
fn w1_a_scheduled_task_is_drawn_once_from_its_stream_behind_its_marker() {
    let mut chat = ready();
    let effects = feed(&mut chat, feed_event(task_started("todo-1"))).expect("a lookup");
    assert!(looks(&effects)[0].1.is_zero(), "looked for at once");
    assert!(!chat.running(), "nothing drawn yet");
    let effects = answer_look(
        &mut chat,
        &effects,
        status(scheduled("turn-a", "wake-1", "Water the plants")),
        at(5),
    );
    let stream = drawn_stream(&effects, "turn-a");
    assert!(chat.running(), "the bar shows a turn running");
    assert_ne!(chat.activity(at(6)), Activity::Ready);
    assert!(
        notices(&chat)
            .iter()
            .any(|line| line.contains("Water the plants")),
        "the autonomous marker with its source: {:?}",
        notices(&chat)
    );
    // The feed mirrors the turn's output: nothing of it is drawn from there.
    let mirrored = json!({"type": "response", "thread_id": THREAD, "task_id": "todo-1",
        "content": "Watered the plants."});
    feed(&mut chat, feed_event(mirrored.clone()));
    assert_eq!(count(&chat, "Watered the plants."), 0);
    chat.watched_update(stream, reply("Watered the plants."), at(7));
    feed(&mut chat, feed_event(mirrored));
    assert_eq!(count(&chat, "Watered the plants."), 1);
    // W10: its `done` moves the context bar and the session's usage, and
    // the turn's time is kept as for an own turn.
    chat.watched_update(stream, done_with_usage(), at(9));
    assert_eq!(chat.session.context_stats["total_tokens"], json!(48321));
    assert_eq!(
        (chat.session.usage.input, chat.session.usage.output),
        (1200, 300)
    );
    assert_eq!(chat.session.turn.last_duration, Some(at(4)));
    chat.watched_update(stream, ended(Delivery::Answered), at(10));
    assert!(!chat.running());
    assert!(!chat.steering.busy());
    assert_eq!(count(&chat, "Watered the plants."), 1);
    // Its `task_completed` on the feed draws nothing more.
    let completed = json!({"type": "task_completed", "thread_id": THREAD, "task_id": "todo-1",
        "content": "Watered the plants.", "todo_id": "todo-1"});
    feed(&mut chat, feed_event(completed));
    assert_eq!(count(&chat, "Watered the plants."), 1);
}

#[test]
fn w2_another_devices_message_is_shown_as_a_user_entry_then_its_turn_drawn() {
    let mut chat = ready();
    let added = json!({"type": "message_added", "thread_id": THREAD, "task_id": "",
        "role": "user", "content": "hello from the phone"});
    let effects = feed(&mut chat, feed_event(added)).expect("a lookup");
    let effects = answer_look(
        &mut chat,
        &effects,
        status(live("turn-b", Some("m-2"))),
        at(5),
    );
    let stream = drawn_stream(&effects, "turn-b");
    assert_eq!(user_messages(&chat), ["hello from the phone"]);
    let Some(Entry::User(echo)) = chat
        .session
        .transcript
        .iter()
        .rev()
        .find(|entry| matches!(entry, Entry::User(_)))
    else {
        panic!("no user entry")
    };
    assert_eq!(echo.on_server, OnServer::Yes, "the server holds it");
    chat.watched_update(stream, reply("Hello back."), at(6));
    chat.watched_update(stream, done(), at(7));
    chat.watched_update(stream, ended(Delivery::Answered), at(8));
    assert_eq!(count(&chat, "Hello back."), 1);
    assert_eq!(count(&chat, "hello from the phone"), 1);
}

#[test]
fn w3_a_thread_opened_mid_turn_draws_its_history_to_the_turns_message_then_the_turn() {
    let history = json!([
        {"role": "user", "content": "first question", "message_id": "m-1"},
        {"role": "assistant", "content": "first answer"},
        {"role": "user", "content": "second question", "message_id": "m-2"},
        {"role": "assistant", "content": "the reply so far"},
    ]);
    let mut opened = opened("A title");
    opened.history = history;
    opened.status = status(live("turn-c", Some("m-2")));
    let mut chat = chat();
    let effects = chat.connected(connection(Some(opened)), at(0));
    let stream = drawn_stream(&effects, "turn-c");
    assert_eq!(user_messages(&chat), ["first question", "second question"]);
    assert_eq!(
        count(&chat, "first answer"),
        1,
        "nothing before it is missing"
    );
    assert_eq!(
        count(&chat, "the reply so far"),
        0,
        "the turn is not drawn twice"
    );
    chat.watched_update(stream, reply("the reply so far"), at(1));
    assert_eq!(count(&chat, "the reply so far"), 1);
    assert!(chat.running());
}

fn message_added(content: &str) -> Value {
    json!({"type": "message_added", "thread_id": THREAD, "task_id": "", "role": "user",
        "content": content})
}

/// No turn on the thread, or none yet.
fn nothing_running() -> Option<Status> {
    Some(Status { turn: None })
}

/// Answers every lookup with `answer` until none is asked: the effects of
/// the last answer, and how many were asked.
fn answer_every_look(
    chat: &mut Chat,
    mut effects: Vec<Effect>,
    answer: &Option<Status>,
) -> (Vec<Effect>, usize) {
    let mut asked = 0;
    while !looks(&effects).is_empty() {
        asked += 1;
        effects = answer_look(chat, &effects, answer.clone(), at(100 * asked as u64));
    }
    (effects, asked)
}

/// The history reads among `effects`.
fn reloads(effects: &[Effect]) -> Vec<Ticket> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Watch(WatchEffect::Reload { ticket, .. }) => Some(*ticket),
            _ => None,
        })
        .collect()
}

fn reopens(effects: &[Effect]) -> usize {
    effects
        .iter()
        .filter(|effect| matches!(effect, Effect::Watch(WatchEffect::Reopen { .. })))
        .count()
}

/// The thread opened with `history` while the turn `turn` runs on it.
fn opened_mid_turn(history: Value, turn: TurnView) -> (Chat, Vec<Effect>) {
    let mut opened = opened("A title");
    opened.history = history;
    opened.status = status(turn);
    let mut chat = chat();
    let effects = chat.connected(connection(Some(opened)), at(0));
    (chat, effects)
}

#[test]
fn w3_a_turn_whose_message_the_first_read_missed_is_drawn_after_reading_once_more() {
    let first = json!([{"role": "user", "content": "earlier", "message_id": "m-1"},
        {"role": "assistant", "content": "ok"}]);
    let (mut chat, effects) = opened_mid_turn(first, live("turn-c", Some("m-2")));
    let reload = reloads(&effects);
    assert_eq!(reload.len(), 1, "{effects:?}");
    assert!(streams(&effects).is_empty());
    // Typed while the history is read again: it waits, and is not lost.
    assert!(sends(&submit(&mut chat, "typed meanwhile", at(1))).is_empty());
    let again = json!([{"role": "user", "content": "earlier", "message_id": "m-1"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "second question", "message_id": "m-2"},
        {"role": "assistant", "content": "the reply so far"}]);
    let effects = chat.heard(
        Heard::Reloaded {
            ticket: reload[0],
            history: Ok(again),
        },
        at(2),
    );
    drawn_stream(&effects, "turn-c");
    assert!(
        effects.contains(&Effect::NewThread),
        "drawn again: {effects:?}"
    );
    assert_eq!(user_messages(&chat), ["earlier", "second question"]);
    assert_eq!(count(&chat, "the reply so far"), 0);
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert!(sent[0].steered, "into the turn on screen");
    assert_eq!(sent[0].message, "typed meanwhile");
}

#[test]
fn w6_a_turn_whose_message_is_missing_after_one_more_read_is_said() {
    let first = json!([{"role": "user", "content": "earlier", "message_id": "m-1"},
        {"role": "assistant", "content": "ok"}]);
    let (mut chat, effects) = opened_mid_turn(first.clone(), live("turn-c", Some("m-2")));
    let reload = reloads(&effects);
    let effects = chat.heard(
        Heard::Reloaded {
            ticket: reload[0],
            history: Ok(first),
        },
        at(2),
    );
    assert_eq!(streams(&effects)[0].2, Some(7), "read only for its end");
    assert!(!chat.running());
    assert!(
        notices(&chat)
            .iter()
            .any(|line| line.contains("its message is not in the thread's history")),
        "{:?}",
        notices(&chat)
    );
}

#[test]
fn a_thread_this_clients_first_message_made_is_watched_once_that_turn_ends() {
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    submit(&mut chat, "first", at(10));
    chat.turn(TurnUpdate::Claimed, at(20));
    let added = json!({"type": "message_added", "thread_id": "0000abcd", "task_id": "",
        "role": "user", "content": "from the phone"});
    // During the turn of its own it waits...
    assert_eq!(feed(&mut chat, feed_event(added)), None);
    // ...and is looked for when that turn ends.
    let effects = complete_turn(&mut chat, at(30));
    assert_eq!(looks(&effects).len(), 1, "{effects:?}");
}

// ----- W4, W5: what is looked for ----------------------------------------------

#[test]
fn w4_a_finished_turn_or_this_clients_own_is_never_attached() {
    // Opened while the status still shows a finished turn.
    let mut finished = live("turn-old", Some("m-1"));
    finished.live = false;
    let mut opened = opened("A title");
    opened.history = json!([{"role": "user", "content": "earlier", "message_id": "m-1"},
        {"role": "assistant", "content": "ok"}]);
    opened.status = status(finished);
    let mut chat = chat();
    let effects = chat.connected(connection(Some(opened)), at(0));
    assert!(streams(&effects).is_empty(), "{effects:?}");
    assert!(!chat.running());

    // Another device's message during this client's own turn: looked for
    // when it ends, and the turn found is this client's own.
    let mut chat = ready();
    submit(&mut chat, "mine", at(1));
    let started = json!({"type": "turn_started", "turn_id": "turn-own", "thread_id": THREAD,
        "seq": 1});
    chat.turn(
        TurnUpdate::Started(event::parse(&started.to_string(), Some(THREAD)).expect("an event")),
        at(2),
    );
    assert_eq!(
        feed(&mut chat, feed_event(message_added("from the phone"))),
        None
    );
    chat.turn(reply("ok"), at(3));
    chat.turn(done(), at(4));
    let effects = chat.turn(ended(Delivery::Answered), at(5));
    assert_eq!(
        looks(&effects).len(),
        1,
        "looked for once the own turn ended"
    );
    let (effects, _) =
        answer_every_look(&mut chat, effects, &status(live("turn-own", Some("m-9"))));
    assert!(streams(&effects).is_empty(), "{effects:?}");
    assert_eq!(user_messages(&chat), ["mine"], "nothing drawn");
    assert!(!chat.running());
}

#[test]
fn w5_a_message_whose_turn_is_not_there_yet_is_looked_for_again_and_drawn_or_let_be() {
    let mut chat = ready();
    let effects = feed(&mut chat, feed_event(message_added("hello"))).expect("a lookup");
    let effects = answer_look(&mut chat, &effects, nothing_running(), at(1));
    let again = looks(&effects);
    assert_eq!(again.len(), 1, "{effects:?}");
    assert!(!again[0].1.is_zero(), "after a wait");
    let effects = answer_look(
        &mut chat,
        &effects,
        status(live("turn-b", Some("m-2"))),
        at(500),
    );
    drawn_stream(&effects, "turn-b");
    assert_eq!(user_messages(&chat), ["hello"]);

    // None appears by the last try: nothing drawn, nothing said.
    let mut chat = ready();
    let said = notices(&chat).len();
    let effects = feed(&mut chat, feed_event(message_added("hello"))).expect("a lookup");
    let (effects, asked) = answer_every_look(&mut chat, effects, &nothing_running());
    assert_eq!(asked, nym_core::watch::LOOK_DELAYS.len());
    assert!(streams(&effects).is_empty(), "{effects:?}");
    assert!(user_messages(&chat).is_empty());
    assert_eq!(notices(&chat).len(), said);
    assert!(!chat.running());
}

// ----- W7: drawn from the feed ---------------------------------------------------

fn mirrored(task: &str, text: &str, seq: u64) -> Value {
    json!({"type": "response", "thread_id": THREAD, "task_id": task, "content": text,
        "seq": seq})
}

#[test]
fn w7_a_task_with_no_turn_to_attach_is_drawn_from_the_feed_until_its_completion() {
    let mut chat = ready();
    let effects = feed(&mut chat, feed_event(task_started("todo-1"))).expect("a lookup");
    // What arrives while the lookup is out is kept; another task's is not.
    feed(
        &mut chat,
        feed_event(mirrored("todo-1", "First words. ", 3)),
    );
    feed(
        &mut chat,
        feed_event(mirrored("todo-2", "Not this task's.", 4)),
    );
    let effects = answer_look(&mut chat, &effects, nothing_running(), at(5));
    assert!(
        streams(&effects).is_empty(),
        "nothing to attach: {effects:?}"
    );
    assert!(chat.running());
    assert!(
        notices(&chat)
            .iter()
            .any(|line| line.contains("Water the plants")),
        "{:?}",
        notices(&chat)
    );
    assert_eq!(count(&chat, "First words."), 1);
    feed(&mut chat, feed_event(mirrored("todo-1", "More words.", 5)));
    let mut copy = mirrored("todo-1", "A copy.", 6);
    copy["fanout"] = json!(true);
    feed(&mut chat, feed_event(copy));
    feed(
        &mut chat,
        feed_event(mirrored("todo-2", "Not this task's.", 7)),
    );
    assert_eq!(count(&chat, "More words."), 1);
    assert_eq!(count(&chat, "A copy."), 0);
    assert_eq!(count(&chat, "Not this task's."), 0);
    // Its notices come from the feed too, and only its own.
    let mut asked = auth_prompt(THREAD);
    asked["task_id"] = json!("todo-1");
    feed(&mut chat, feed_event(asked.clone()));
    asked["task_id"] = json!("todo-2");
    asked["prompt_id"] = json!("p-2");
    feed(&mut chat, feed_event(asked));
    assert_eq!(count(&chat, "GitHub"), 1);
    let completed = json!({"type": "task_completed", "thread_id": THREAD, "task_id": "todo-1",
        "content": "First words. More words.", "todo_id": "todo-1"});
    feed(&mut chat, feed_event(completed));
    assert!(!chat.running());
    assert!(!chat.steering.busy());
    assert_eq!(
        count(&chat, "More words."),
        1,
        "its end draws nothing twice"
    );
}

// ----- W9: a lost stream ----------------------------------------------------------

/// The last assistant entry's status and steps.
fn last_reply(chat: &Chat) -> String {
    let reply = chat
        .session
        .transcript
        .iter()
        .rev()
        .find_map(|entry| match entry {
            Entry::Assistant(message) => Some(message),
            _ => None,
        })
        .expect("a reply");
    format!("{:?} {:?}", reply.status, reply.steps)
}

#[test]
fn w9_a_watched_stream_lost_is_rejoined_and_ends_as_an_own_turns_would() {
    let lost = || {
        wire(
            json!({"type": "error", "code": "turn_lost", "thread_id": THREAD,
            "content": "The turn's stream was lost and the backend no longer has it."}),
        )
    };
    let (mut chat, stream) = watching();
    chat.watched_update(stream, reply("Half of it, "), at(6));
    chat.watched_update(
        stream,
        TurnUpdate::Rejoining {
            cause: "reset".to_owned(),
        },
        at(7),
    );
    assert_eq!(
        notice_text(&chat, at(60_000)),
        "Connection lost, rejoining the turn..."
    );
    chat.watched_update(stream, lost(), at(8));
    chat.watched_update(stream, ended(Delivery::Answered), at(9));
    assert!(!chat.running());
    assert_eq!(
        notice_text(&chat, at(10)),
        "The turn's stream was lost and the backend no longer has it."
    );
    assert_eq!(
        notice_text(&chat, at(8) + NOTICE_TTL),
        "",
        "the sticky notice went with it"
    );
    let watched = last_reply(&chat);

    // The same stream for a turn of this client's own.
    let mut chat = ready();
    submit(&mut chat, "one", at(1));
    chat.turn(reply("Half of it, "), at(6));
    chat.turn(
        TurnUpdate::Rejoining {
            cause: "reset".to_owned(),
        },
        at(7),
    );
    chat.turn(lost(), at(8));
    chat.turn(ended(Delivery::Answered), at(9));
    assert_eq!(watched, last_reply(&chat));
}

// ----- W6: said, not drawn ------------------------------------------------------

#[test]
fn w6_a_turn_with_no_message_to_place_is_said_and_its_end_told_without_a_partial_copy() {
    let mut opened = opened("A title");
    opened.history = json!([{"role": "user", "content": "earlier", "message_id": "m-1"},
        {"role": "assistant", "content": "ok"}]);
    opened.status = status(live("turn-d", None));
    let mut chat = chat();
    let effects = chat.connected(connection(Some(opened)), at(0));
    let followed = streams(&effects);
    assert_eq!(followed.len(), 1, "{effects:?}");
    let (ticket, turn, from_seq) = followed[0].clone();
    assert_eq!(
        (turn.as_str(), from_seq),
        ("turn-d", Some(7)),
        "read from where it stands"
    );
    let said = notices(&chat);
    assert_eq!(said.len(), 1, "{said:?}");
    assert!(!chat.running(), "nothing of it is on screen");
    // Its stream is read only for its end.
    chat.watched_update(ticket, reply("words nobody sees"), at(1));
    chat.watched_update(ticket, done(), at(2));
    chat.watched_update(ticket, ended(Delivery::Answered), at(3));
    assert_eq!(count(&chat, "words nobody sees"), 0);
    let said = notices(&chat);
    assert_eq!(said.len(), 2, "{said:?}");
    assert_ne!(said[0], said[1]);
}

// ----- W11: steering, stopping and leaving ----------------------------------------

#[test]
fn w11_a_plain_message_typed_during_a_watched_turn_is_sent_into_it_and_listed() {
    let (mut chat, _) = watching();
    let effects = submit(&mut chat, "and water the ferns", at(10));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert!(sent[0].steered, "into the running turn");
    assert_eq!(sent[0].message, "and water the ferns");
    assert_eq!(queued(&chat), ["and water the ferns"]);
    assert_eq!(
        user_messages(&chat),
        Vec::<String>::new(),
        "not a turn of its own"
    );
}

#[test]
fn w11_a_message_with_a_leading_at_waits_until_the_watched_turn_ends() {
    let (mut chat, stream) = watching();
    submit(&mut chat, "@helper summarize", at(10));
    // The disk finds no file by that name: a message with a leading `@`.
    let effects = chat.checked(
        chat.check_ticket,
        Ok(Checked {
            message: "@helper summarize".to_owned(),
            ..Checked::default()
        }),
        at(10),
    );
    assert!(sends(&effects).is_empty(), "{effects:?}");
    assert_eq!(queued(&chat), ["@helper summarize"]);
    chat.watched_update(stream, done(), at(11));
    let effects = chat.watched_update(stream, ended(Delivery::Answered), at(12));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert!(!sent[0].steered, "a turn of its own");
}

#[test]
fn w11_ctrl_c_during_a_watched_turn_asks_one_stop_and_leaving_never_asks() {
    let (mut chat, _) = watching();
    let effects = chat.key(Key::ctrl('c'), at(10));
    assert_eq!(stop_threads(&effects), [THREAD]);
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(11))), 0, "once");
    // Leaving: no question, and the way out says it runs on.
    let (mut chat, _) = watching();
    let effects = chat.key(Key::ctrl('d'), at(12));
    assert_eq!(effects, [Effect::Quit]);
    assert!(chat.form().is_none());
    let lines = chat.farewell();
    assert_eq!(
        lines,
        [
            "The turn started elsewhere is still running on the server; its reply will be in the \
          thread."
        ]
    );
}

#[test]
fn w11_retry_undo_and_login_wait_for_a_watched_turn_as_for_an_own_one() {
    for line in ["/retry", "/undo --yes", "/login http://127.0.0.1:8010"] {
        let (mut chat, _) = watching();
        chat.composer.load("");
        run(&mut chat, line, at(10));
        let name = line.split_whitespace().next().unwrap_or_default();
        let why = if name == "/login" {
            "a reply is streaming"
        } else {
            "a turn is running"
        };
        assert_eq!(
            notice_text(&chat, at(11)),
            format!("{name} has to wait: {why}.")
        );
        assert_eq!(chat.composer.text(), line, "the line is kept");
    }
}

// ----- W12: a switch lets the turn go ------------------------------------------

#[test]
fn w12_a_switch_lets_the_watched_stream_go_and_nothing_more_of_it_is_drawn() {
    let (mut chat, stream) = watching();
    run(&mut chat, "/thread switch thread-2", at(10));
    let mut effects = answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(11),
    );
    effects.extend(chat.thread_opened(Ok(opened_thread("thread-2", "Other")), at(11)));
    assert_eq!(let_go(&effects), [stream]);
    assert!(!chat.running());
    chat.watched_update(stream, reply("late words"), at(12));
    assert_eq!(count(&chat, "late words"), 0);
    // A message goes to the new thread as its own turn.
    let sent = sends(&submit(&mut chat, "hi", at(13))).len();
    assert_eq!(sent, 1);
}

// ----- W13: the feed lost and back -------------------------------------------------

#[test]
fn w13_the_feed_back_looks_once_at_rest_and_not_with_an_own_turn_on_screen() {
    let mut chat = ready();
    feed(&mut chat, FeedItem::Down(None));
    let back = feed(&mut chat, FeedItem::Up).expect("a change");
    assert_eq!(looks(&back).len(), 1, "{back:?}");
    // Already looking: a second loss and return asks nothing more.
    feed(&mut chat, FeedItem::Down(None));
    let again = feed(&mut chat, FeedItem::Up).expect("a change");
    assert!(looks(&again).is_empty(), "{again:?}");

    let mut chat = ready();
    submit(&mut chat, "mine", at(1));
    feed(&mut chat, FeedItem::Down(None));
    let back = feed(&mut chat, FeedItem::Up).expect("a change");
    assert!(looks(&back).is_empty(), "{back:?}");
}

/// A session whose feed came back while a turn ran on its thread: the
/// thread is being read again.
fn reopening(chat: &mut Chat) {
    feed(chat, FeedItem::Down(None));
    let back = feed(chat, FeedItem::Up).expect("a change");
    let effects = answer_look(chat, &back, status(live("turn-r", Some("m-5"))), at(1));
    assert_eq!(reopens(&effects), 1, "{effects:?}");
}

#[test]
fn w13_a_turn_found_when_the_feed_came_back_is_drawn_after_reading_the_thread_again() {
    let mut chat = ready();
    submit(&mut chat, "earlier", at(0));
    complete_turn(&mut chat, at(0));
    reopening(&mut chat);
    // Typed meanwhile: it waits for the thread.
    assert!(sends(&submit(&mut chat, "typed meanwhile", at(2))).is_empty());
    let mut opened = opened("A title");
    opened.history = json!([
        {"role": "user", "content": "earlier", "message_id": "m-4"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "asked from the phone", "message_id": "m-5"},
    ]);
    opened.status = status(live("turn-r", Some("m-5")));
    let effects = chat.heard(Heard::Reopened(Box::new(Ok(opened))), at(3));
    let stream = drawn_stream(&effects, "turn-r");
    assert!(effects.contains(&Effect::NewThread), "{effects:?}");
    // The history takes the place of what the screen showed.
    assert_eq!(user_messages(&chat), ["earlier", "asked from the phone"]);
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert!(sent[0].steered);
    // Its time is kept from when it was drawn, as an own turn's.
    chat.watched_update(stream, reply("Answered."), at(5));
    chat.watched_update(stream, done(), at(10));
    assert_eq!(chat.session.turn.last_duration, Some(at(7)));

    // Read again in vain: the screen stays, and what waited goes as a turn
    // of its own.
    let mut chat = ready();
    reopening(&mut chat);
    assert!(sends(&submit(&mut chat, "typed meanwhile", at(2))).is_empty());
    let effects = chat.heard(Heard::Reopened(Box::new(Err("offline".to_owned()))), at(3));
    assert!(streams(&effects).is_empty());
    assert!(!effects.contains(&Effect::NewThread));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert!(!sent[0].steered);
    // The thread is still watched.
    complete_turn(&mut chat, at(4));
    let effects = feed(&mut chat, feed_event(message_added("later"))).expect("a lookup");
    assert_eq!(looks(&effects).len(), 1, "{effects:?}");
}

// ----- N1: notices on the feed ---------------------------------------------------

fn auth_prompt(thread: &str) -> Value {
    json!({"type": "auth_prompt", "thread_id": thread, "task_id": "", "prompt_id": "p-1",
        "event_id": "e-1", "display_name": "GitHub", "request_code": "gh-7",
        "connect_url": "https://example.test/connect"})
}

#[test]
fn n1_a_credential_request_on_the_feed_is_said_once_also_beside_its_turns_copy() {
    // The feed's copy first, then the turn's own stream's.
    let mut chat = ready();
    submit(&mut chat, "use my github", at(1));
    feed(&mut chat, feed_event(auth_prompt(THREAD)));
    assert_eq!(count(&chat, "GitHub"), 1);
    chat.turn(wire(auth_prompt(THREAD)), at(2));
    assert_eq!(count(&chat, "GitHub"), 1);
    // The other way round.
    let mut chat = ready();
    submit(&mut chat, "use my github", at(1));
    chat.turn(wire(auth_prompt(THREAD)), at(2));
    feed(&mut chat, feed_event(auth_prompt(THREAD)));
    assert_eq!(count(&chat, "GitHub"), 1);
    // At rest, from the feed alone; another thread's is not this one's.
    let mut chat = ready();
    feed(&mut chat, feed_event(auth_prompt(THREAD)));
    assert_eq!(count(&chat, "GitHub"), 1);
    feed(&mut chat, feed_event(auth_prompt("thread-2")));
    assert_eq!(count(&chat, "GitHub"), 1);
}

// ----- U1: events the client does not know -----------------------------------------

#[test]
fn u1_an_unknown_event_on_the_feed_or_a_watched_stream_is_counted_and_the_session_goes_on() {
    let (mut chat, stream) = watching();
    let before = chat.session.diagnostics.len();
    feed(
        &mut chat,
        feed_event(json!({"type": "brand_new_thing", "thread_id": THREAD})),
    );
    assert_eq!(chat.session.diagnostics.len(), before + 1);
    // A type the feed keeps clients in step with is known, not counted.
    feed(
        &mut chat,
        feed_event(json!({"type": "thread_cleared", "thread_id": THREAD})),
    );
    assert_eq!(chat.session.diagnostics.len(), before + 1);
    chat.watched_update(
        stream,
        wire(json!({"type": "another_new_thing", "thread_id": THREAD, "seq": 3})),
        at(6),
    );
    assert_eq!(chat.session.diagnostics.len(), before + 2);
    chat.watched_update(stream, reply("still drawn"), at(7));
    assert_eq!(count(&chat, "still drawn"), 1);
    assert!(chat.running());
}

// ----- W3, W11: a thread opened into a running turn ------------------------------

/// Thread-1 opened at launch while a turn started elsewhere runs on it.
fn launched_mid_turn() -> (Chat, Vec<Effect>) {
    let mut opened = opened("A title");
    opened.history = json!([{"role": "user", "content": "from the phone", "message_id": "m-2"}]);
    opened.status = status(live("turn-c", Some("m-2")));
    let mut chat = chat();
    let effects = chat.connected(connection(Some(opened)), at(0));
    (chat, effects)
}

#[test]
fn w11_a_launch_mid_turn_ctrl_c_stops_the_open_thread() {
    let (mut chat, effects) = launched_mid_turn();
    drawn_stream(&effects, "turn-c");
    assert!(chat.running());
    let effects = chat.key(Key::ctrl('c'), at(10));
    assert_eq!(stop_threads(&effects), [THREAD], "{effects:?}");
}

#[test]
fn w11_a_launch_mid_turn_plain_message_is_steered_into_it() {
    let (mut chat, _) = launched_mid_turn();
    let effects = submit(&mut chat, "and also this", at(10));
    let sent = sends(&effects);
    assert_eq!(
        sent.len(),
        1,
        "sent at once into the turn: {effects:?} queued={:?}",
        queued(&chat)
    );
    assert!(sent[0].steered);
    assert_eq!(sent[0].thread_id, THREAD);
}

#[test]
fn w11_a_message_typed_while_connecting_goes_to_the_thread_opened_mid_turn() {
    let mut chat = chat();
    assert!(sends(&submit(&mut chat, "typed early", at(1))).is_empty());
    let mut opened = opened("A title");
    opened.history = json!([{"role": "user", "content": "from the phone", "message_id": "m-2"}]);
    opened.status = status(live("turn-c", Some("m-2")));
    let effects = chat.connected(connection(Some(opened)), at(2));
    let sent: Vec<(String, bool, String)> = sends(&effects)
        .iter()
        .map(|request| {
            (
                request.thread_id.clone(),
                request.steered,
                request.message.clone(),
            )
        })
        .collect();
    assert_eq!(
        sent,
        [(THREAD.to_owned(), true, "typed early".to_owned())],
        "into the turn on the opened thread"
    );
}

/// What the loop reports for a first `/login` that opened `opened`.
fn first_login(opened: Opened) -> LinkOutcome {
    LinkOutcome::Linked(Box::new(Linked {
        place: crate::login::Place {
            api_url: "http://localhost:8000".to_owned(),
            user_id: "default".to_owned(),
        },
        connected: connection(Some(opened)),
        said: vec![("Connected.".to_owned(), false)],
    }))
}

#[test]
fn w11_a_first_login_onto_a_thread_mid_turn_sends_what_was_typed_into_it_and_stops_it() {
    let mut chat = chat();
    chat.waiting("Cannot reach http://backend.test.", false);
    submit(&mut chat, "typed while away", at(1));
    run(&mut chat, "/login http://localhost:8000", at(2));
    let mut opened = opened("A title");
    opened.history = json!([{"role": "user", "content": "from the phone", "message_id": "m-2"}]);
    opened.status = status(live("turn-c", Some("m-2")));
    let effects = chat.linked(first_login(opened), at(3));
    drawn_stream(&effects, "turn-c");
    let sent: Vec<(&str, bool)> = sends(&effects)
        .iter()
        .map(|request| (request.thread_id.as_str(), request.steered))
        .collect();
    assert_eq!(sent, [(THREAD, true)], "{effects:?}");
    let effects = chat.key(Key::ctrl('c'), at(4));
    assert_eq!(stop_threads(&effects), [THREAD]);
}

/// From `chat`'s screen, a switch to thread-2 while a turn another device
/// started runs there.
fn switched_mid_turn(chat: &mut Chat) -> Vec<Effect> {
    run(chat, "/thread switch thread-2", at(10));
    let mut effects = answer(
        chat,
        &form_fixture("hint-switch-thread")["response"],
        at(11),
    );
    let mut opened = opened_thread("thread-2", "Other");
    opened.history = json!([{"role": "user", "content": "from the phone", "message_id": "m-7"}]);
    opened.status = status(live("turn-x", Some("m-7")));
    effects.extend(chat.thread_opened(Ok(opened), at(11)));
    effects
}

/// The transcript's place of the first entry `found` picks.
fn place_of(chat: &Chat, found: impl Fn(&Entry) -> bool) -> usize {
    chat.session
        .transcript
        .iter()
        .position(found)
        .unwrap_or_else(|| panic!("not in {:?}", chat.session.transcript))
}

#[test]
fn w3_a_switch_to_a_thread_mid_turn_tells_steering_and_draws_it_under_the_switch() {
    let mut chat = ready();
    let effects = switched_mid_turn(&mut chat);
    drawn_stream(&effects, "turn-x");
    assert!(chat.running(), "the turn is on screen");
    assert!(chat.steering.busy(), "steering knows the watched turn");
    // Live check L3: the switch's own line is above the thread's history,
    // and the turn's reply comes under its message.
    let switch = place_of(
        &chat,
        |entry| matches!(entry, Entry::Command(exchange) if exchange.output.contains("Switched to thread-2")),
    );
    let message = place_of(
        &chat,
        |entry| matches!(entry, Entry::User(user) if user.text == "from the phone"),
    );
    assert!(switch < message, "{:?}", chat.session.transcript);
    let stream = drawn_stream(&effects, "turn-x");
    chat.watched_update(stream, reply("the phone's answer"), at(12));
    let answer = place_of(&chat, |entry| matches!(entry, Entry::Assistant(_)));
    assert!(message < answer, "{:?}", chat.session.transcript);
    assert_eq!(answer, chat.session.transcript.len() - 1);
}

#[test]
fn w11_a_switch_to_a_thread_mid_turn_ctrl_c_stops_it() {
    let mut chat = ready();
    switched_mid_turn(&mut chat);
    let effects = chat.key(Key::ctrl('c'), at(20));
    assert_eq!(stop_threads(&effects), ["thread-2"], "{effects:?}");
}

#[test]
fn w11_a_switch_to_a_thread_mid_turn_a_typed_message_does_not_cut_it() {
    let mut chat = ready();
    let effects = switched_mid_turn(&mut chat);
    let stream = drawn_stream(&effects, "turn-x");
    let effects = submit(&mut chat, "hello", at(20));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert!(
        sent[0].steered,
        "steered into the watched turn, not a turn of its own: let go={:?} notices={:?}",
        let_go(&effects),
        notices(&chat)
    );
    assert_eq!(sent[0].thread_id, "thread-2");
    assert!(!let_go(&effects).contains(&stream));
    assert!(chat.running());
}

#[test]
fn w11_a_switch_away_from_a_running_own_turn_into_a_running_one_stops_only_the_new_thread() {
    // The own turn's request reached the server (it is let go at once), or
    // not yet (it is let go once it has).
    for reached in [true, false] {
        let mut chat = ready();
        submit(&mut chat, "long work", at(1));
        if reached {
            chat.turn(TurnUpdate::Sent, at(2));
        }
        let effects = switched_mid_turn(&mut chat);
        drawn_stream(&effects, "turn-x");
        assert!(chat.steering.busy());
        let effects = chat.key(Key::ctrl('c'), at(20));
        assert_eq!(stop_threads(&effects), ["thread-2"], "reached={reached}");
    }
}

#[test]
fn switching_back_to_a_thread_whose_own_turn_was_let_go_shows_it_running() {
    let mut chat = ready();
    submit(&mut chat, "long work", at(1));
    chat.turn(TurnUpdate::Sent, at(2));
    let started = json!({"type": "turn_started", "turn_id": "turn-own", "thread_id": THREAD,
        "seq": 1});
    chat.turn(
        TurnUpdate::Started(event::parse(&started.to_string(), Some(THREAD)).expect("an event")),
        at(2),
    );
    // Away to thread-2: the turn is let go and runs on.
    run(&mut chat, "/thread switch thread-2", at(10));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(11),
    );
    chat.thread_opened(Ok(opened_thread("thread-2", "Other")), at(11));
    assert!(!chat.running());
    // Back to thread-1 while that turn still runs there.
    run(&mut chat, "/thread switch thread-1", at(20));
    answer(
        &mut chat,
        &json!({"command": "thread switch", "data": {"state": {"switch_thread":
            {"thread_id": THREAD, "thread_label": THREAD}}}, "level": "success",
            "markdown": "Switched", "success": true}),
        at(21),
    );
    let mut back = opened_thread(THREAD, "A title");
    back.history = json!([{"role": "user", "content": "long work", "message_id": "m-1"}]);
    back.status = status(live("turn-own", Some("m-1")));
    let effects = chat.thread_opened(Ok(back), at(22));
    drawn_stream(&effects, "turn-own");
    assert!(chat.running(), "{effects:?} notices={:?}", notices(&chat));
    let effects = chat.key(Key::ctrl('c'), at(23));
    assert_eq!(stop_threads(&effects), [THREAD]);
}

// ----- the stop's notice ------------------------------------------------------------

#[test]
fn stop_requested_leaves_the_bar_when_the_stopped_turn_settles() {
    let stopping = || {
        Ok(StopOutcome {
            status: StopStatus::Stopping,
            ..StopOutcome::default()
        })
    };
    // A watched turn: answered while it runs, gone when it ends.
    let (mut chat, stream) = watching();
    chat.key(Key::ctrl('c'), at(10));
    answer_stop(&mut chat, stopping(), at(11));
    assert_eq!(notice_text(&chat, at(12)), "Stop requested.");
    chat.watched_update(stream, cancelled(), at(13));
    chat.watched_update(stream, ended(Delivery::Answered), at(14));
    assert_eq!(notice_text(&chat, at(15)), "", "live check L4");
    // An own turn: the same.
    let mut chat = ready();
    submit(&mut chat, "long work", at(1));
    chat.key(Key::ctrl('c'), at(2));
    answer_stop(&mut chat, stopping(), at(3));
    assert_eq!(notice_text(&chat, at(4)), "Stop requested.");
    chat.turn(cancelled(), at(5));
    chat.turn(ended(Delivery::Answered), at(6));
    assert_eq!(notice_text(&chat, at(7)), "");
    // Answered after the turn ended: nothing to say then either.
    let (mut chat, stream) = watching();
    chat.key(Key::ctrl('c'), at(10));
    chat.watched_update(stream, cancelled(), at(11));
    chat.watched_update(stream, ended(Delivery::Answered), at(12));
    answer_stop(&mut chat, stopping(), at(13));
    assert_eq!(notice_text(&chat, at(14)), "");
    // At rest, the answer is the only word of the stop: it stays.
    let mut chat = ready();
    submit(&mut chat, "/stop", at(1));
    answer_stop(&mut chat, stopping(), at(2));
    assert_eq!(notice_text(&chat, at(3)), "Stop requested.");
}

// ----- a message the turn on screen took in -------------------------------------------

/// A `prompt_injected` of the turn on screen, taking in `text` sent from
/// another device.
/// The turn's stream took in a prompt of `source` (`user` for a message).
fn took_in(text: &str, source: &str) -> TurnUpdate {
    wire(
        json!({"type": "prompt_injected", "thread_id": THREAD, "seq": 4,
        "prompts": [{"text": text, "source": source, "prompt_id": "p-9"}]}),
    )
}

#[test]
fn a_message_a_turn_on_screen_took_in_is_not_looked_for_and_the_next_is_echoed_for_its_turn() {
    // The watched turn takes it in.
    let (mut chat, stream) = watching();
    assert_eq!(
        feed(&mut chat, feed_event(message_added("also water the ferns"))),
        None,
        "it waits behind the turn on screen"
    );
    chat.watched_update(stream, took_in("also water the ferns", "user"), at(6));
    chat.watched_update(stream, done(), at(7));
    let effects = chat.watched_update(stream, ended(Delivery::Answered), at(8));
    assert!(
        looks(&effects).is_empty(),
        "nothing left to look for: {effects:?}"
    );
    let effects = feed(&mut chat, feed_event(message_added("the next one"))).expect("a lookup");
    let effects = answer_look(
        &mut chat,
        &effects,
        status(live("turn-n", Some("m-n"))),
        at(9),
    );
    drawn_stream(&effects, "turn-n");
    assert_eq!(count(&chat, "the next one"), 1);
    assert_eq!(
        count(&chat, "also water the ferns"),
        1,
        "drawn once, where taken in"
    );
    // This client's own turn takes it in.
    let mut chat = ready();
    submit(&mut chat, "mine", at(1));
    feed(&mut chat, feed_event(message_added("from the phone")));
    chat.turn(took_in("from the phone", "user"), at(2));
    chat.turn(done(), at(3));
    let effects = chat.turn(ended(Delivery::Answered), at(4));
    assert!(looks(&effects).is_empty(), "{effects:?}");
}

#[test]
fn a_scheduled_prompt_taken_in_leaves_a_message_of_the_same_words_to_look_for() {
    // `message_added` is a user's message only (the backend publishes it
    // for no self-invoked request), so a trigger's prompt is never it.
    let (mut chat, stream) = watching();
    feed(&mut chat, feed_event(message_added("water the ferns")));
    chat.watched_update(stream, took_in("water the ferns", "trigger"), at(6));
    chat.watched_update(stream, done(), at(7));
    let effects = chat.watched_update(stream, ended(Delivery::Answered), at(8));
    assert_eq!(looks(&effects).len(), 1, "{effects:?}");
}

// ----- N1: a notice while its task is looked for -------------------------------------

#[test]
fn n1_a_notice_while_its_task_is_looked_for_is_drawn_once_with_the_turn_drawn_from_the_feed() {
    let mut chat = ready();
    let effects = feed(&mut chat, feed_event(task_started("todo-1"))).expect("a lookup");
    let mut asked = auth_prompt(THREAD);
    asked["task_id"] = json!("todo-1");
    feed(&mut chat, feed_event(asked.clone()));
    assert_eq!(count(&chat, "GitHub"), 0, "kept while looked for");
    answer_look(&mut chat, &effects, nothing_running(), at(5));
    assert!(chat.running(), "drawn from the feed");
    assert_eq!(count(&chat, "GitHub"), 1);
    // Its turn's copy of the same changes nothing.
    feed(&mut chat, feed_event(asked));
    assert_eq!(count(&chat, "GitHub"), 1);
}

#[test]
fn n1_a_notice_of_a_turn_said_not_drawn_is_drawn_once() {
    // Kept while its task is looked for, then said with it.
    let mut chat = ready();
    let effects = feed(&mut chat, feed_event(mirrored("todo-1", "words", 3))).expect("a lookup");
    let mut asked = auth_prompt(THREAD);
    asked["task_id"] = json!("todo-1");
    feed(&mut chat, feed_event(asked.clone()));
    let (_, asked_times) = answer_every_look(&mut chat, effects, &nothing_running());
    assert_eq!(asked_times, nym_core::watch::LOOK_DELAYS.len());
    assert!(
        notices(&chat)
            .iter()
            .any(|line| line.contains("keeps no copy of it")),
        "said: {:?}",
        notices(&chat)
    );
    assert_eq!(count(&chat, "GitHub"), 1);
    // Arriving once it is said: drawn then, and once.
    let mut chat = ready();
    let effects = feed(&mut chat, feed_event(mirrored("todo-1", "words", 3))).expect("a lookup");
    answer_every_look(&mut chat, effects, &nothing_running());
    feed(&mut chat, feed_event(asked.clone()));
    feed(&mut chat, feed_event(asked));
    assert_eq!(count(&chat, "GitHub"), 1);
}

// ----- W12: a connection change ---------------------------------------------------------

#[test]
fn w12_a_connection_change_during_a_watched_turn_lets_its_stream_go_and_draws_nothing_more() {
    let mut chat = ready();
    chat.identity = Some(Identity {
        id: "sam".to_owned(),
        ..Identity::default()
    });
    run(&mut chat, "/account switch robin", at(1));
    // While the connection changes, a scheduled task's turn is drawn.
    let effects = feed(&mut chat, feed_event(task_started("todo-1"))).expect("a lookup");
    let effects = answer_look(
        &mut chat,
        &effects,
        status(scheduled("turn-a", "wake-1", "Water the plants")),
        at(5),
    );
    let stream = drawn_stream(&effects, "turn-a");
    assert!(chat.steering.busy());
    let moved = LinkOutcome::Linked(Box::new(Linked {
        place: crate::login::Place {
            api_url: "http://backend.test".to_owned(),
            user_id: "robin".to_owned(),
        },
        connected: Connected {
            identity: Identity {
                id: "robin".to_owned(),
                ..Identity::default()
            },
            ..connection(None)
        },
        said: Vec::new(),
    }));
    let effects = chat.linked(moved, at(20));
    assert_eq!(let_go(&effects), [stream]);
    assert!(!chat.running());
    assert!(!chat.steering.busy(), "steering let it go");
    chat.watched_update(stream, reply("late words"), at(21));
    assert_eq!(count(&chat, "late words"), 0);
    let effects = submit(&mut chat, "hi", at(22));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert!(!sent[0].steered, "a turn of its own on the new connection");
    assert_ne!(sent[0].thread_id, THREAD);
}

// ----- kept honest: paths the tests above do not reach -----------------------------------

#[test]
fn a_watched_stream_ending_without_its_done_is_closed_here() {
    let (mut chat, stream) = watching();
    chat.watched_update(stream, reply("half a reply"), at(6));
    chat.watched_update(stream, ended(Delivery::Answered), at(7));
    assert!(!chat.running());
    assert!(
        !last_reply(&chat).starts_with("Streaming") && !last_reply(&chat).starts_with("Processing"),
        "{}",
        last_reply(&chat)
    );
}

#[test]
fn a_followed_stream_lost_says_its_end_cannot_be_told_not_that_it_failed() {
    let mut opened = opened("A title");
    opened.status = status(live("turn-d", None));
    let mut chat = chat();
    let effects = chat.connected(connection(Some(opened)), at(0));
    let (ticket, _, _) = streams(&effects)[0].clone();
    chat.watched_update(
        ticket,
        wire(
            json!({"type": "error", "code": "turn_lost", "thread_id": THREAD,
            "content": "The turn's stream was lost."}),
        ),
        at(1),
    );
    chat.watched_update(ticket, ended(Delivery::Answered), at(2));
    let said = notices(&chat);
    assert!(
        said.last()
            .is_some_and(|line| line.contains("can no longer tell")),
        "{said:?}"
    );
    assert!(!said.iter().any(|line| line.contains("failed")), "{said:?}");
}

#[test]
fn an_unknown_event_of_the_attached_turns_task_is_counted_by_its_stream_only() {
    let (mut chat, _) = watching();
    let before = chat.session.diagnostics.len();
    feed(
        &mut chat,
        feed_event(json!({"type": "brand_new_thing", "thread_id": THREAD, "task_id": "todo-1"})),
    );
    assert_eq!(chat.session.diagnostics.len(), before);
}

#[test]
fn a_reopen_answered_after_a_switch_leaves_the_new_thread_on_screen() {
    let mut chat = ready();
    feed(&mut chat, FeedItem::Down(None));
    let back = feed(&mut chat, FeedItem::Up).expect("a lookup");
    let effects = answer_look(&mut chat, &back, status(live("turn-z", Some("m-9"))), at(1));
    assert_eq!(reopens(&effects), 1, "{effects:?}");
    run(&mut chat, "/thread switch thread-2", at(2));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(3),
    );
    chat.thread_opened(Ok(opened_thread("thread-2", "Other")), at(3));
    let mut late = opened("A title");
    late.history = json!([{"role": "user", "content": "thread one's", "message_id": "m-9"}]);
    late.status = status(live("turn-z", Some("m-9")));
    let effects = chat.heard(Heard::Reopened(Box::new(Ok(late))), at(4));
    assert!(streams(&effects).is_empty(), "{effects:?}");
    assert_eq!(count(&chat, "thread one's"), 0);
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.id.as_str()),
        Some("thread-2")
    );
}
