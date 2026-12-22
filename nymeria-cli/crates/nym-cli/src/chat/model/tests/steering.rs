//! The session carrying out what the steering machine asks (milestone 4,
//! lane B): a message typed while the turn on screen holds the thread goes
//! into it on a request of its own (Q1), shows in the queued panel until a
//! turn reads it (Q2), becomes a turn of its own when it comes too late
//! (Q5), comes back once on a stop or a recall (S1, S3, S4, S6), is let go
//! on a thread switch (D106); a stop while this client's own request only
//! waits in the queue withdraws it (S5, D107); and leaving during a turn
//! asks (L1, L3). The
//! machine's own rules have their tests in `nym-core`; these read what the
//! session does with them.

use nym_core::form::Form;
use nym_core::state::Step;
use nym_core::steering::MessageId;
use nym_protocol::{StopOutcome, StopStatus, Withdrawal};

use super::commands::{admin, answer, exchanges, form_fixture, opened_thread, run};
use super::*;

/// What the turn on screen's request said when it took the thread.
pub(super) fn took_the_thread() -> TurnUpdate {
    TurnUpdate::Started(
        event::parse(
            &json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": THREAD, "seq": 1})
                .to_string(),
            Some(THREAD),
        )
        .expect("an event"),
    )
}

pub(super) fn receipt(prompt_id: &str) -> TurnUpdate {
    wire(
        json!({"type": "prompt_queued", "prompt_id": prompt_id, "queue_thread_id": THREAD,
                "position": 1, "thread_id": THREAD}),
    )
}

/// The holder's stream says its turn read `text` (`prompt_id`).
pub(super) fn injected(prompt_id: &str, text: &str) -> TurnUpdate {
    wire(
        json!({"type": "prompt_injected", "prompt_ids": [prompt_id], "count": 1,
                "prompts": [{"prompt_id": prompt_id, "text": text, "source": "user",
                             "source_label": "default"}],
                "thread_id": THREAD, "seq": 3}),
    )
}

fn restored() -> TurnUpdate {
    wire(json!({"type": "error", "code": "restored", "content": "Returned.", "thread_id": THREAD}))
}

/// A session whose turn for "first" holds the thread.
pub(super) fn holding() -> Chat {
    let mut chat = ready();
    submit(&mut chat, "first", at(10));
    assert_eq!(chat.turn(took_the_thread(), at(11)), vec![]);
    chat
}

/// The one request sent into the running turn among `effects`.
fn steered(effects: &[Effect]) -> (MessageId, &TurnRequest) {
    let found: Vec<(MessageId, &TurnRequest)> = effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Send { id, request } if request.steered => Some((*id, request)),
            _ => None,
        })
        .collect();
    assert_eq!(found.len(), 1, "{effects:?}");
    found[0]
}

fn on_screen(chat: &Chat) -> MessageId {
    chat.busy
        .as_ref()
        .map(|busy| busy.id)
        .expect("a turn on screen")
}

/// `text` sent into the running turn; its id.
pub(super) fn steer(chat: &mut Chat, text: &str, now: Duration) -> MessageId {
    let effects = submit(chat, text, now);
    let (id, request) = steered(&effects);
    assert_eq!(
        (request.thread_id.as_str(), request.message.as_str()),
        (THREAD, text)
    );
    assert!(!request.claim_first);
    id
}

fn withdrawals(effects: &[Effect]) -> Vec<(Ticket, &str, &str)> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Withdraw {
                ticket,
                thread_id,
                prompt_id,
            } => Some((*ticket, thread_id.as_str(), prompt_id.as_str())),
            _ => None,
        })
        .collect()
}

fn idle() -> StopOutcome {
    StopOutcome {
        status: StopStatus::Idle,
        ..StopOutcome::default()
    }
}

fn remembered(effects: &[Effect]) -> Vec<&str> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Remember(text) => Some(text.as_str()),
            _ => None,
        })
        .collect()
}

pub(super) fn stopping_with(restored: &[(&str, &str)]) -> StopOutcome {
    StopOutcome {
        status: StopStatus::Stopping,
        restored_prompts: restored
            .iter()
            .map(|(prompt_id, text)| RestoredPrompt {
                text: (*text).to_owned(),
                prompt_id: Some((*prompt_id).to_owned()),
                ..RestoredPrompt::default()
            })
            .collect(),
        ..StopOutcome::default()
    }
}

// ----- Q1, Q2, Q5: into the running turn ----------------------------------

#[test]
fn a_message_typed_while_the_turn_holds_the_thread_goes_into_it_unechoed() {
    let mut chat = holding();
    let first = on_screen(&chat);
    let id = steer(&mut chat, "more", at(13));
    assert_ne!(id, first);
    assert_eq!(user_messages(&chat), ["first"], "not echoed");
    assert_eq!(queued(&chat), ["more"]);
    assert!(chat.busy.is_some());
}

#[test]
fn before_the_turn_shows_it_holds_the_thread_a_message_waits_here() {
    let mut chat = ready();
    submit(&mut chat, "first", at(10));
    assert!(sends(&submit(&mut chat, "early", at(11))).is_empty());
    // `turn_started` reaches the machine, never the transcript.
    let entries = chat.session.transcript.len();
    assert_eq!(chat.turn(took_the_thread(), at(12)), vec![]);
    assert_eq!(chat.session.transcript.len(), entries);
    // What waits keeps its place: the next message waits behind it, and
    // it runs as a turn of its own once the first ends.
    assert!(sends(&submit(&mut chat, "later", at(13))).is_empty());
    assert_eq!(queued(&chat), ["early", "later"]);
    let effects = complete_turn(&mut chat, at(20));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert!(!sent[0].steered);
    assert_eq!(sent[0].message, "early");
    assert_eq!(user_messages(&chat), ["first", "early"]);
}

#[test]
fn a_message_the_turn_reads_leaves_the_panel_and_shows_in_the_transcript() {
    let mut chat = holding();
    let id = steer(&mut chat, "also this", at(20));
    assert_eq!(chat.stream(id, TurnUpdate::Sent, at(21)), vec![]);
    assert_eq!(chat.stream(id, receipt("p1"), at(22)), vec![]);
    assert_eq!(queued(&chat), ["also this"]);
    let first = on_screen(&chat);
    // The holder's stream says the turn read it.
    chat.stream(first, injected("p1", "also this"), at(23));
    assert_eq!(queued(&chat), Vec::<String>::new());
    assert!(
        chat.session.transcript.iter().any(|entry| matches!(
            entry,
            Entry::User(message) if message.text == "also this"
        )),
        "{:?}",
        chat.session.transcript
    );
    // Its own stream's end changes nothing more.
    chat.stream(id, ended(Delivery::Answered), at(24));
    let effects = complete_turn(&mut chat, at(30));
    assert!(sends(&effects).is_empty());
    assert!(chat.busy.is_none());
}

#[test]
fn a_message_that_took_the_thread_is_rendered_as_its_own_turn_after_the_first() {
    let mut chat = holding();
    let id = steer(&mut chat, "too late", at(20));
    chat.stream(id, TurnUpdate::Sent, at(21));
    // Past the last drain: it became a turn of its own while the first
    // still streams. Nothing of it shows yet.
    chat.stream(id, took_the_thread(), at(22));
    chat.stream(id, reply("its answer"), at(23));
    assert_eq!(user_messages(&chat), ["first"]);
    // The first turn ends: the message is echoed and its turn rendered.
    complete_turn(&mut chat, at(30));
    assert_eq!(user_messages(&chat), ["first", "too late"]);
    assert_eq!(on_screen(&chat), id, "its stream is the turn on screen now");
    assert_eq!(queued(&chat), Vec::<String>::new());
    // The rest of its stream is reduced as the turn on screen's.
    chat.stream(id, done(), at(31));
    assert!(
        chat.stream(id, ended(Delivery::Answered), at(32))
            .is_empty()
    );
    assert!(chat.busy.is_none());
    let replies: Vec<String> = chat
        .session
        .transcript
        .iter()
        .filter_map(|entry| match entry {
            Entry::Assistant(message) => Some(
                message
                    .steps
                    .iter()
                    .filter_map(|step| match step {
                        Step::Text(text) => Some(text.as_str()),
                        _ => None,
                    })
                    .collect(),
            ),
            _ => None,
        })
        .collect();
    assert_eq!(replies, ["ok", "its answer"]);
}

#[test]
fn messages_go_to_the_thread_the_launch_opened() {
    // Typed while connecting, before the thread was known: the machine
    // learns its name and both the turn and what goes into it go there.
    let mut chat = chat();
    submit(&mut chat, "typed early", at(1));
    let effects = chat.connected(connection(Some(opened(""))), at(5));
    assert_eq!(sends(&effects)[0].thread_id, THREAD);
    chat.turn(took_the_thread(), at(6));
    steer(&mut chat, "into it", at(7));
}

// ----- S1, S5: a stop -----------------------------------------------------

#[test]
fn a_stop_brings_a_sent_message_back_once_whichever_report_comes_first() {
    for stream_first in [true, false] {
        let mut chat = holding();
        let id = steer(&mut chat, "come back", at(20));
        chat.stream(id, TurnUpdate::Sent, at(21));
        chat.stream(id, receipt("p1"), at(22));
        let effects = chat.key(Key::ctrl('c'), at(23));
        let ticket = stop_of(&effects);
        if stream_first {
            chat.stream(id, restored(), at(24));
        }
        chat.stopped(ticket, Ok(stopping_with(&[("p1", "come back")])), at(25));
        if !stream_first {
            chat.stream(id, restored(), at(26));
        }
        chat.stream(id, ended(Delivery::Answered), at(27));
        assert_eq!(chat.composer.text(), "come back", "{stream_first}");
        assert_eq!(queued(&chat), Vec::<String>::new());
        // The stopped turn ends: nothing is sent by itself.
        chat.turn(cancelled(), at(30));
        chat.turn(done(), at(31));
        assert!(sends(&chat.turn(ended(Delivery::Answered), at(32))).is_empty());
        assert_eq!(chat.composer.text(), "come back");
    }
}

#[test]
fn a_stop_while_the_own_request_waits_behind_another_turn_takes_it_back() {
    // D107: another client's turn holds the thread; this client's request
    // is only queued, so the stop takes it back and stops nothing.
    let mut chat = ready();
    submit(&mut chat, "mine", at(10));
    let first = on_screen(&chat);
    chat.stream(first, TurnUpdate::Sent, at(11));
    chat.stream(first, receipt("own-1"), at(12));
    let effects = chat.key(Key::ctrl('c'), at(13));
    assert_eq!(stops(&effects), 0, "{effects:?}");
    let asked = withdrawals(&effects);
    assert_eq!(asked.len(), 1, "{effects:?}");
    let (ticket, thread_id, prompt_id) = asked[0];
    assert_eq!((thread_id, prompt_id), (THREAD, "own-1"));
    assert_eq!(
        notice_text(&chat, at(14)),
        "Taking the message back out of the queue..."
    );
    chat.withdrawn(ticket, Ok(Withdrawal::Withdrawn), at(15));
    assert_eq!(chat.composer.text(), "mine");
    assert!(notice_text(&chat, at(16)).starts_with("Taken back out of the queue; 1 message"));
}

// ----- D74: a stop that came before the turn took the thread ---------------

#[test]
fn a_stop_that_came_before_the_turn_took_the_thread_is_sent_again_when_it_does() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    let first = on_screen(&chat);
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(20))), 1);
    answer_stop(&mut chat, Ok(idle()), at(30));
    // An event is not the turn taking the thread: nothing is sent.
    assert_eq!(stops(&chat.stream(first, reply("early"), at(35))), 0);
    assert_eq!(stops(&chat.stream(first, took_the_thread(), at(40))), 1);
    // Once only, and not while that second request is in flight.
    assert_eq!(stops(&chat.stream(first, reply(" more"), at(41))), 0);
    assert_eq!(chat.key(Key::ctrl('c'), at(42)), vec![]);
    // Nor once it has been answered.
    answer_stop(&mut chat, Ok(stopping_with(&[])), at(45));
    assert_eq!(stops(&chat.stream(first, reply(" still"), at(46))), 0);
}

#[test]
fn the_events_before_a_queued_request_takes_the_thread_never_send_a_stop_that_came_too_early() {
    // The backend says `queued`, then `prompt_queued`: another client's
    // turn holds the thread, and a stop now would stop that turn.
    let mut chat = ready();
    submit(&mut chat, "mine", at(10));
    let first = on_screen(&chat);
    chat.stream(first, TurnUpdate::Sent, at(11));
    let ticket = stop_of(&chat.key(Key::ctrl('c'), at(12)));
    chat.stopped(ticket, Ok(idle()), at(13));
    let waiting = wire(
        json!({"type": "queued", "content": "Waiting for current turn to halt...",
                              "holder": "other", "thread_id": THREAD}),
    );
    assert_eq!(stops(&chat.stream(first, waiting, at(14))), 0);
    assert_eq!(stops(&chat.stream(first, receipt("own-1"), at(14))), 0);
    // Pressed again now, the request is taken back instead (D107).
    let effects = chat.key(Key::ctrl('c'), at(15));
    assert_eq!(stops(&effects), 0, "{effects:?}");
    assert_eq!(withdrawals(&effects).len(), 1, "{effects:?}");
}

#[test]
fn a_late_stop_is_not_sent_again_while_another_stop_is_on_its_way() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    let first = on_screen(&chat);
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(20))), 1);
    answer_stop(&mut chat, Ok(idle()), at(30));
    // Pressed again before the turn took the thread: a second request is out.
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(35))), 1);
    // The turn takes the thread: the request already out covers it.
    assert_eq!(stops(&chat.stream(first, took_the_thread(), at(40))), 0);
}

#[test]
fn a_stop_answered_idle_after_the_turn_took_the_thread_is_not_repeated() {
    let mut chat = holding();
    let first = on_screen(&chat);
    chat.key(Key::ctrl('c'), at(20));
    answer_stop(&mut chat, Ok(idle()), at(30));
    assert_eq!(
        notice_text(&chat, at(31)),
        "Nothing is running on this thread."
    );
    assert_eq!(stops(&chat.stream(first, reply(" more"), at(40))), 0);
    assert_eq!(stops(&chat.stream(first, took_the_thread(), at(41))), 0);
}

// ----- S3, S4, S6: Down ---------------------------------------------------

#[test]
fn down_withdraws_what_the_backend_holds_and_brings_it_back() {
    let mut chat = holding();
    let id = steer(&mut chat, "take me back", at(20));
    chat.stream(id, TurnUpdate::Sent, at(21));
    chat.stream(id, receipt("p1"), at(22));
    let effects = chat.key(Key::plain(KeyCode::Down), at(23));
    let asked = withdrawals(&effects);
    assert_eq!(asked.len(), 1, "{effects:?}");
    assert_eq!((asked[0].1, asked[0].2), (THREAD, "p1"));
    assert_eq!(
        notice_text(&chat, at(30_000)),
        "Taking queued messages back..."
    );
    chat.withdrawn(asked[0].0, Ok(Withdrawal::Withdrawn), at(24));
    assert_eq!(chat.composer.text(), "take me back");
    assert_eq!(
        notice_text(&chat, at(25)),
        "1 queued message returned to the composer."
    );
    assert!(chat.busy.is_some(), "the turn goes on");
    assert_eq!(stops(&effects), 0);
}

/// The queued panel names Down only while the key does that: in each state,
/// what it says is what Down then does.
#[test]
fn the_queued_panel_names_down_exactly_while_it_takes_messages_back() {
    type Before = fn(&mut Chat);
    let states: [(&str, bool, Before); 8] = [
        ("an empty draft", true, |_| {}),
        ("a draft, at its end", true, |chat| type_in(chat, "draft")),
        ("a draft, above its last row", false, |chat| {
            chat.composer.load("one\ntwo");
            chat.key(Key::plain(KeyCode::Up), at(23));
        }),
        ("the slash panel", false, |chat| type_in(chat, "/")),
        ("a slash panel with no row", false, |chat| {
            type_in(chat, "/zzz");
        }),
        ("a prompt's form", false, |chat| {
            let prompt = json!({"type": "hook_approval", "thread_id": THREAD,
                "record_id": "r-1", "tool_name": "bash_execute"});
            chat.feed(feed_event(prompt), at(23));
            assert!(chat.form().is_some());
        }),
        ("a recalled line", false, |chat| {
            chat.key(Key::plain(KeyCode::Up), at(23));
        }),
        ("a stop that brings them back itself", false, |chat| {
            assert_eq!(stops(&chat.key(Key::ctrl('c'), at(23))), 1);
        }),
    ];
    for (state, named, before) in states {
        let mut chat = holding();
        chat.composer.remember("an earlier line");
        let id = steer(&mut chat, "take me back", at(20));
        chat.stream(id, receipt("p1"), at(22));
        before(&mut chat);
        assert_eq!(chat.down_recalls(), named, "{state}");
        let effects = chat.key(Key::plain(KeyCode::Down), at(24));
        assert_eq!(withdrawals(&effects).len(), usize::from(named), "{state}");
        assert!(!(named && chat.down_recalls()), "{state}: on their way");
    }
    assert!(!ready().down_recalls(), "nothing is queued");
}

fn type_in(chat: &mut Chat, text: &str) {
    for character in text.chars() {
        chat.key(Key::char(character), at(23));
    }
}

#[test]
fn down_with_nothing_queued_asks_nothing() {
    let mut chat = holding();
    for character in "draft".chars() {
        chat.key(Key::char(character), at(19));
    }
    assert_eq!(chat.key(Key::plain(KeyCode::Down), at(20)), vec![]);
    assert_eq!(notice_text(&chat, at(21)), "");
    assert_eq!(chat.composer.text(), "draft");
    assert!(chat.busy.is_some(), "the turn goes on");
}

#[test]
fn a_recall_that_finds_nothing_left_to_bring_back_takes_its_notice_down() {
    let mut chat = holding();
    let id = steer(&mut chat, "read meanwhile", at(20));
    chat.stream(id, receipt("p1"), at(21));
    let effects = chat.key(Key::plain(KeyCode::Down), at(22));
    let ticket = withdrawals(&effects)[0].0;
    // The turn read it before the withdrawal got there.
    let first = on_screen(&chat);
    chat.stream(first, injected("p1", "read meanwhile"), at(23));
    chat.withdrawn(ticket, Ok(Withdrawal::NotQueued), at(24));
    assert_eq!(chat.composer.text(), "");
    assert_eq!(notice_text(&chat, at(25)), "", "no notice left behind");
}

// ----- D106: a thread switch ----------------------------------------------

#[test]
fn a_switch_lets_messages_sent_into_the_turn_go_once_they_reached_the_server() {
    let mut chat = admin();
    submit(&mut chat, "long work", at(1));
    let first = on_screen(&chat);
    chat.stream(first, TurnUpdate::Sent, at(2));
    chat.stream(first, took_the_thread(), at(2));
    let reached = steer(&mut chat, "reached", at(3));
    chat.stream(reached, TurnUpdate::Sent, at(4));
    chat.stream(reached, receipt("p1"), at(4));
    let on_its_way = steer(&mut chat, "on its way", at(5));
    run(&mut chat, "/thread switch thread-2", at(6));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(7),
    );
    let effects = chat.thread_opened(Ok(opened_thread("thread-2", "")), at(8));
    assert!(effects.contains(&Effect::Release(first)), "{effects:?}");
    assert!(effects.contains(&Effect::Release(reached)), "{effects:?}");
    assert!(
        !effects.contains(&Effect::Release(on_its_way)),
        "not cut short: {effects:?}"
    );
    assert_eq!(queued(&chat), Vec::<String>::new());
    // Once it has reached the server it is let go too.
    assert_eq!(
        chat.stream(on_its_way, TurnUpdate::Sent, at(9)),
        vec![Effect::Release(on_its_way)]
    );

    // One that never left comes back, said for the thread it was for.
    let mut chat = admin();
    submit(&mut chat, "long work", at(1));
    let first = on_screen(&chat);
    chat.stream(first, TurnUpdate::Sent, at(2));
    chat.stream(first, took_the_thread(), at(2));
    let lost = steer(&mut chat, "never left", at(3));
    run(&mut chat, "/thread switch thread-2", at(6));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(7),
    );
    chat.thread_opened(Ok(opened_thread("thread-2", "")), at(8));
    chat.stream(lost, ended(Delivery::NotSent), at(9));
    assert_eq!(chat.composer.text(), "never left");
    assert!(
        notices(&chat)
            .iter()
            .any(|text| text.contains(THREAD) && text.contains("not sent")),
        "{:?}",
        notices(&chat)
    );
}

#[test]
fn a_message_refused_before_a_switch_lands_comes_back_once() {
    let mut chat = admin();
    submit(&mut chat, "long work", at(1));
    let first = on_screen(&chat);
    chat.stream(first, TurnUpdate::Sent, at(2));
    chat.stream(first, took_the_thread(), at(2));
    let refused = steer(&mut chat, "refused one", at(3));
    run(&mut chat, "/thread switch thread-2", at(5));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(6),
    );
    // Its driver reports the request's error and then its end, one after
    // the other; the switch's load is read between the two.
    chat.stream(
        refused,
        wire(json!({"type": "error", "code": "api_transport_error",
                    "content": "409 Conflict", "thread_id": THREAD})),
        at(6),
    );
    assert_eq!(chat.composer.text(), "refused one");
    chat.thread_opened(Ok(opened_thread("thread-2", "")), at(7));
    chat.stream(refused, ended(Delivery::NotSent), at(8));
    assert_eq!(chat.composer.text(), "refused one", "back once");
}

/// The server's answer to `/thread switch` naming the thread already open.
fn switched_to_the_open_thread() -> serde_json::Value {
    json!({"command": "thread switch", "level": "success", "markdown": "Switched to same",
           "success": true,
           "data": {"state": {"switch_thread": {"thread_id": THREAD, "thread_label": "same"}}}})
}

fn links(effects: &[Effect]) -> usize {
    effects
        .iter()
        .filter(|effect| matches!(effect, Effect::Link(_)))
        .count()
}

#[test]
fn a_switch_to_the_thread_already_open_changes_nothing_while_a_turn_runs() {
    let mut chat = admin();
    submit(&mut chat, "long work", at(1));
    let first = on_screen(&chat);
    chat.stream(first, TurnUpdate::Sent, at(2));
    chat.stream(first, took_the_thread(), at(2));
    run(&mut chat, "/thread switch thread-1", at(3));
    let effects = answer(&mut chat, &switched_to_the_open_thread(), at(4));
    assert_eq!(acts(effects), vec![], "nothing loaded, nothing let go");
    assert_eq!(on_screen(&chat), first, "the turn stays on screen");
    let shown = exchanges(&chat);
    assert_eq!(
        shown.last().map(|exchange| exchange.notes.clone()),
        Some(vec!["Thread thread-1 is already open.".to_owned()])
    );
    // A connection change waits for the turn, as ever.
    assert_eq!(
        links(&run(&mut chat, "/login http://127.0.0.1:8010", at(5))),
        0
    );
    assert_eq!(
        notice_text(&chat, at(5)),
        "/login has to wait: a turn is running."
    );
    // A message typed now goes into the turn and settles as usual.
    chat.composer.load("");
    let after = steer(&mut chat, "after", at(6));
    chat.stream(after, TurnUpdate::Sent, at(7));
    chat.stream(after, receipt("p9"), at(7));
    chat.stream(first, injected("p9", "after"), at(8));
    assert_eq!(queued(&chat), Vec::<String>::new());
    assert_eq!(user_messages(&chat), ["long work", "after"]);
    chat.stream(after, ended(Delivery::Answered), at(9));
    chat.stream(first, done(), at(10));
    chat.stream(first, ended(Delivery::Answered), at(10));
    assert!(chat.busy.is_none() && !chat.steering.busy());
    // At rest the same answer opens the thread again, as any switch does.
    run(&mut chat, "/thread switch thread-1", at(11));
    let effects = answer(&mut chat, &switched_to_the_open_thread(), at(12));
    assert_eq!(
        effects,
        [Effect::OpenThread {
            thread_id: THREAD.to_owned()
        }]
    );
    chat.thread_opened(Ok(opened_thread(THREAD, "")), at(13));
    // And a connection change goes now.
    assert_eq!(
        links(&run(&mut chat, "/login http://127.0.0.1:8010", at(14))),
        1
    );
}

// ----- L1, L3: leaving during a turn --------------------------------------

#[test]
fn leaving_at_rest_never_asks() {
    let mut chat = ready();
    assert_eq!(chat.key(Key::ctrl('d'), at(1)), vec![Effect::Quit]);
    assert!(chat.farewell().is_empty());
}

#[test]
fn leaving_during_a_turn_asks_and_escape_or_ctrl_c_stays() {
    for stay in [Key::plain(KeyCode::Escape), Key::ctrl('c')] {
        let mut chat = holding();
        assert_eq!(chat.key(Key::ctrl('d'), at(20)), vec![]);
        assert_eq!(chat.form().map(Form::title), Some("A turn is running"));
        let effects = chat.key(stay, at(21));
        let effects = [effects, chat.tick(at(200))].concat();
        assert!(!effects.contains(&Effect::Quit), "{effects:?}");
        assert_eq!(stops(&effects), 0, "staying stops nothing: {effects:?}");
        assert!(chat.form().is_none());
        assert!(chat.busy.is_some());
    }
}

/// One that may hold a secret is not kept (below), so the question does not
/// say that all are, and what it does say is seen whole at 80 columns.
#[test]
fn the_question_about_leaving_promises_to_keep_no_secret() {
    let mut chat = holding();
    chat.key(Key::ctrl('d'), at(20));
    let view = chat.form_view().expect("the question");
    let theme = nym_render::Theme::default();
    let ctx = nym_render::FooterCtx {
        width: 80,
        theme: &theme,
        caps: nym_render::RenderCaps::default(),
    };
    let rows = nym_render::form_panel::form_panel_rows(&view, 20, &ctx);
    let row = rows
        .iter()
        .map(nym_core::row::Row::text)
        .find(|row| row.contains("Stop it and leave"))
        .expect("the row");
    assert!(
        row.ends_with("queued messages are kept, except possible secrets"),
        "{row:?}"
    );
}

/// The question open, the cursor moved `down` rows, then Enter.
fn choose(chat: &mut Chat, down: usize, now: Duration) -> Vec<Effect> {
    assert_eq!(chat.key(Key::ctrl('d'), now), vec![]);
    for _ in 0..down {
        chat.key(Key::plain(KeyCode::Down), now);
    }
    chat.key(Key::plain(KeyCode::Enter), now)
}

#[test]
fn each_answer_to_the_question_is_honored() {
    // Leave it running.
    let mut chat = holding();
    assert_eq!(choose(&mut chat, 0, at(20)), vec![Effect::Quit]);
    assert_eq!(
        chat.farewell(),
        ["The turn is still running on the backend; its reply will be in the thread."]
    );
    // Stay.
    let mut chat = holding();
    assert_eq!(choose(&mut chat, 2, at(20)), vec![]);
    assert!(chat.form().is_none() && chat.busy.is_some());
    // Always leave it running.
    let mut chat = holding();
    assert_eq!(
        choose(&mut chat, 3, at(20)),
        vec![Effect::SaveLeaving(LeaveChoice::Running), Effect::Quit]
    );
    // Always stop it and leave: saved, then the stop.
    let mut chat = holding();
    let effects = choose(&mut chat, 4, at(20));
    assert_eq!(effects[0], Effect::SaveLeaving(LeaveChoice::Stop));
    assert_eq!(stops(&effects), 1);
    assert!(!effects.contains(&Effect::Quit));
}

#[test]
fn stop_and_leave_waits_for_the_answer_and_keeps_what_came_back() {
    let mut chat = holding();
    let id = steer(&mut chat, "mine", at(20));
    chat.stream(id, receipt("p1"), at(21));
    let effects = choose(&mut chat, 1, at(22));
    let ticket = stop_of(&effects);
    assert!(!effects.contains(&Effect::Quit), "{effects:?}");
    // Nothing starts meanwhile, and the stop's answer ends the session.
    let effects = chat.stopped(
        ticket,
        Ok(stopping_with(&[("p1", "mine"), ("other-1", "theirs")])),
        at(23),
    );
    assert_eq!(effects.last(), Some(&Effect::Quit), "{effects:?}");
    // "mine" is the newest history entry already: only "theirs" is new.
    let remembered: Vec<&Effect> = effects
        .iter()
        .filter(|effect| matches!(effect, Effect::Remember(_)))
        .collect();
    assert_eq!(remembered, [&Effect::Remember("theirs".to_owned())]);
    assert_eq!(
        chat.farewell(),
        [
            "The turn was stopped.",
            "2 messages came back from the queue. Up recalls them in the next session."
        ]
    );
}

#[test]
fn leaving_keeps_nothing_that_may_hold_a_secret_and_says_so() {
    let secret = "try\n/providr key set openai sk-live-123456";
    let mut chat = admin();
    submit(&mut chat, "first", at(10));
    chat.turn(took_the_thread(), at(11));
    let send = |chat: &mut Chat, text: &str, prompt: &str| {
        chat.composer.load(text);
        let effects = chat.submit(text, at(20));
        assert_eq!(
            remembered(&effects).contains(&text),
            text != secret,
            "the rule when it was typed"
        );
        let (id, _) = steered(&effects);
        chat.stream(id, receipt(prompt), at(21));
    };
    send(&mut chat, "harmless", "p1");
    send(&mut chat, secret, "p2");
    let ticket = stop_of(&choose(&mut chat, 1, at(22)));
    let answer = stopping_with(&[("p1", "harmless"), ("p2", secret), ("p3", "theirs")]);
    let effects = chat.stopped(ticket, Ok(answer), at(23));
    assert_eq!(remembered(&effects), ["theirs"]);
    assert_eq!(
        chat.farewell(),
        [
            "The turn was stopped.",
            "2 messages came back from the queue. Up recalls them in the next session.",
            "1 message came back from the queue. It may hold a secret, so it was not kept.",
        ]
    );

    // Nor does Up recall one that never left this client.
    let mut chat = admin();
    submit(&mut chat, "first", at(10));
    for text in [secret, "and @bob, look", secret] {
        chat.composer.load(text);
        chat.submit(text, at(20));
        chat.checked(
            chat.check_ticket,
            Ok(Checked {
                message: text.to_owned(),
                ..Checked::default()
            }),
            at(20),
        );
    }
    assert_eq!(
        chat.farewell()[1..],
        [
            "1 queued message was not sent. Up recalls it in the next session.",
            "2 queued messages were not sent. They may hold secrets, so they were not kept.",
        ]
    );
}

#[test]
fn a_second_leave_while_stopping_on_the_way_out_leaves_at_once() {
    let mut chat = holding();
    choose(&mut chat, 1, at(20));
    assert_eq!(chat.key(Key::ctrl('d'), at(21)), vec![Effect::Quit]);
}

#[test]
fn a_saved_answer_is_used_without_asking() {
    let mut chat = holding();
    chat.leave_default = Some(LeaveChoice::Running);
    assert_eq!(chat.key(Key::ctrl('d'), at(20)), vec![Effect::Quit]);

    let mut chat = holding();
    chat.leave_default = Some(LeaveChoice::Stop);
    let effects = acts(submit(&mut chat, "/exit", at(20)));
    assert_eq!(stops(&effects), 1, "{effects:?}");
    assert!(chat.form().is_none(), "not asked");
    // An answer the backend could not give still lets the session go.
    let ticket = stop_of(&effects);
    let effects = chat.stopped(ticket, Err("refused".to_owned()), at(21));
    assert_eq!(effects, vec![Effect::Quit]);
    assert_eq!(
        chat.farewell(),
        ["Could not reach the backend to stop the turn; it may still be running."]
    );
}

#[test]
fn the_leaving_lines_say_what_is_still_queued_and_what_was_saved() {
    let mut chat = holding();
    steer(&mut chat, "on the server", at(20));
    submit(&mut chat, "still here", at(21));
    assert_eq!(queued(&chat), ["on the server", "still here"]);
    chat.leave_choice_saved(LeaveChoice::Running, Some(Ok(())));
    assert_eq!(
        chat.farewell(),
        [
            "The turn is still running on the backend; its reply will be in the thread.",
            "1 sent message is still queued on the backend; the turn will pick it up.",
            "1 queued message was not sent. Up recalls it in the next session.",
            "Saved in cli.json: leaving during a turn now leaves it running.",
        ]
    );
}

/// This client's request is only queued behind another client's turn
/// (D107); the turn on screen is its.
fn queued_behind_another_turn() -> (Chat, MessageId) {
    let mut chat = ready();
    submit(&mut chat, "mine", at(10));
    let first = on_screen(&chat);
    chat.stream(first, TurnUpdate::Sent, at(11));
    chat.stream(first, receipt("own-1"), at(12));
    (chat, first)
}

/// The one withdrawal among `effects`.
fn withdrawal_of(effects: &[Effect]) -> Ticket {
    let asked = withdrawals(effects);
    assert_eq!(asked.len(), 1, "{effects:?}");
    asked[0].0
}

#[test]
fn stop_and_leave_through_a_withdrawal_leaves_once_it_is_answered() {
    // Taken back: in the composer and the history; the turn ahead goes on.
    let (mut chat, _) = queued_behind_another_turn();
    let ticket = withdrawal_of(&choose(&mut chat, 1, at(13)));
    let effects = chat.withdrawn(ticket, Ok(Withdrawal::Withdrawn), at(14));
    assert_eq!(effects.last(), Some(&Effect::Quit), "{effects:?}");
    assert_eq!(
        chat.farewell(),
        [
            "The message was taken back out of the queue; the turn ahead of it keeps running.",
            "1 message came back from the queue. Up recalls it in the next session.",
        ]
    );
    // Failed: said, with no more than is known, and the session leaves.
    let sure = "Could not take the message back; it is still queued on the backend.";
    let unsure = "Could not take the message back; it may still be queued.";
    for (delivery, said) in [
        (Delivery::NotSent, sure),
        (Delivery::Unanswered, unsure),
        (Delivery::Answered, unsure),
    ] {
        let (mut chat, _) = queued_behind_another_turn();
        let ticket = withdrawal_of(&choose(&mut chat, 1, at(13)));
        let effects = chat.withdrawn(ticket, Err(delivery), at(14));
        assert_eq!(effects, vec![Effect::Quit]);
        assert_eq!(chat.farewell(), [said], "{delivery:?}");
    }
}

/// The same on the bar, for a stop that stays.
#[test]
fn a_stop_that_could_not_take_a_queued_message_back_says_what_is_known() {
    for (delivery, said) in [
        (
            Delivery::NotSent,
            "Still queued: the backend did not answer.",
        ),
        (
            Delivery::Unanswered,
            "Could not take the message back; it may still be queued.",
        ),
        (
            Delivery::Answered,
            "Could not take the message back; it may still be queued.",
        ),
    ] {
        let (mut chat, _) = queued_behind_another_turn();
        let ticket = withdrawal_of(&chat.key(Key::ctrl('c'), at(13)));
        chat.withdrawn(ticket, Err(delivery), at(14));
        assert_eq!(notice_text(&chat, at(15)), said, "{delivery:?}");
    }
}

#[test]
fn stop_and_leave_sends_the_stop_a_request_that_left_the_queue_still_needs() {
    // The withdrawal finds the request gone from the queue before it took
    // the thread: the stop goes when it does, and the session leaves once
    // that stop is answered. Asked, or kept as the answer.
    for saved in [false, true] {
        let (mut chat, first) = queued_behind_another_turn();
        let effects = if saved {
            chat.leave_default = Some(LeaveChoice::Stop);
            chat.key(Key::ctrl('d'), at(13))
        } else {
            choose(&mut chat, 1, at(13))
        };
        let ticket = withdrawal_of(&effects);
        let effects = chat.withdrawn(ticket, Ok(Withdrawal::NotQueued), at(14));
        assert!(!effects.contains(&Effect::Quit), "{saved}: {effects:?}");
        let effects = chat.stream(first, took_the_thread(), at(15));
        let ticket = stop_of(&effects);
        assert!(!effects.contains(&Effect::Quit), "{saved}: {effects:?}");
        let effects = chat.stopped(ticket, Ok(stopping_with(&[])), at(16));
        assert_eq!(effects.last(), Some(&Effect::Quit), "{saved}: {effects:?}");
        assert_eq!(chat.farewell(), ["The turn was stopped."], "{saved}");
    }
}

#[test]
fn stop_and_leave_goes_when_the_stop_it_waits_for_can_no_longer_be_sent() {
    let left_the_queue = "The message was already picked up; its reply will be in the thread.";
    // The turn ahead picked the request up: no stop goes into that turn.
    let (mut chat, first) = queued_behind_another_turn();
    let ticket = withdrawal_of(&choose(&mut chat, 1, at(13)));
    chat.withdrawn(ticket, Ok(Withdrawal::NotQueued), at(14));
    let effects = chat.stream(first, injected("own-1", "mine"), at(15));
    assert_eq!(stops(&effects), 0, "{effects:?}");
    assert_eq!(effects.last(), Some(&Effect::Quit), "{effects:?}");
    assert_eq!(chat.farewell(), [left_the_queue]);
    // The request's stream ended first.
    let (mut chat, first) = queued_behind_another_turn();
    let ticket = withdrawal_of(&choose(&mut chat, 1, at(13)));
    chat.withdrawn(ticket, Ok(Withdrawal::NotQueued), at(14));
    let effects = chat.stream(first, ended(Delivery::Answered), at(15));
    assert_eq!(effects.last(), Some(&Effect::Quit), "{effects:?}");
    assert_eq!(chat.farewell(), [left_the_queue]);
    // Asked to leave again meanwhile.
    let (mut chat, _) = queued_behind_another_turn();
    let ticket = withdrawal_of(&choose(&mut chat, 1, at(13)));
    chat.withdrawn(ticket, Ok(Withdrawal::NotQueued), at(14));
    assert_eq!(chat.key(Key::ctrl('d'), at(15)), vec![Effect::Quit]);
    assert_eq!(chat.farewell(), [left_the_queue]);
}

#[test]
fn stop_and_leave_after_a_stop_that_came_too_early_waits_for_the_turn_to_take_the_thread() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    let first = on_screen(&chat);
    let ticket = stop_of(&choose(&mut chat, 1, at(11)));
    let effects = chat.stopped(ticket, Ok(idle()), at(12));
    assert!(!effects.contains(&Effect::Quit), "{effects:?}");
    let ticket = stop_of(&chat.stream(first, took_the_thread(), at(13)));
    let effects = chat.stopped(ticket, Ok(stopping_with(&[])), at(14));
    assert_eq!(effects.last(), Some(&Effect::Quit), "{effects:?}");
    assert_eq!(chat.farewell(), ["The turn was stopped."]);
}

#[test]
fn a_switch_that_lands_while_leaving_still_waits_for_the_stop_and_holds_what_is_typed() {
    let mut chat = admin();
    submit(&mut chat, "long work", at(1));
    let first = on_screen(&chat);
    chat.stream(first, TurnUpdate::Sent, at(2));
    chat.stream(first, took_the_thread(), at(2));
    let mine = steer(&mut chat, "mine", at(3));
    chat.stream(mine, receipt("p1"), at(3));
    // A switch is out beside the turn when the user leaves with a stop.
    run(&mut chat, "/thread switch thread-2", at(4));
    let ticket = stop_of(&choose(&mut chat, 1, at(5)));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(6),
    );
    let effects = chat.thread_opened(Ok(opened_thread("thread-2", "")), at(7));
    assert!(
        !effects.contains(&Effect::Quit),
        "the stop is out: {effects:?}"
    );
    // Typed meanwhile: it waits, the session is leaving.
    assert!(sends(&submit(&mut chat, "typed meanwhile", at(8))).is_empty());
    // The answer for the thread left: what it took out of the queue is
    // kept, and the way out says what the stop did.
    let effects = chat.stopped(
        ticket,
        Ok(stopping_with(&[("p1", "mine"), ("other-1", "theirs")])),
        at(9),
    );
    assert_eq!(effects.last(), Some(&Effect::Quit), "{effects:?}");
    assert_eq!(remembered(&effects), ["theirs"], "mine is in the history");
    assert_eq!(chat.farewell()[0], "The turn was stopped.");
}

#[test]
fn what_came_back_while_the_question_was_open_is_kept_whichever_way_the_session_leaves() {
    for leave_again in [false, true] {
        let mut chat = holding();
        let mine = steer(&mut chat, "mine", at(20));
        chat.stream(mine, TurnUpdate::Sent, at(21));
        chat.stream(mine, receipt("p1"), at(21));
        let ticket = stop_of(&chat.key(Key::ctrl('c'), at(22)));
        assert_eq!(chat.key(Key::ctrl('d'), at(23)), vec![]);
        // The stop answers while the question is open.
        chat.stopped(
            ticket,
            Ok(stopping_with(&[("other-1", "theirs"), ("p1", "mine")])),
            at(24),
        );
        // "Leave it running", or Ctrl+D again.
        let effects = if leave_again {
            chat.key(Key::ctrl('d'), at(25))
        } else {
            chat.key(Key::plain(KeyCode::Enter), at(25))
        };
        assert_eq!(effects.last(), Some(&Effect::Quit), "{effects:?}");
        assert_eq!(remembered(&effects), ["theirs"], "mine is in the history");
        assert_eq!(
            chat.farewell(),
            [
                "The turn was stopped.",
                "2 messages came back from the queue. Up recalls them in the next session.",
            ],
            "{leave_again}"
        );
    }
}

#[test]
fn what_waits_stays_while_the_question_about_leaving_is_open() {
    let mut chat = ready();
    submit(&mut chat, "first", at(10));
    // The turn has not shown it holds the thread: this one waits here.
    submit(&mut chat, "behind it", at(11));
    assert_eq!(chat.key(Key::ctrl('d'), at(12)), vec![]);
    // The turn ends while the question is open: nothing starts.
    let effects = complete_turn(&mut chat, at(13));
    assert!(sends(&effects).is_empty(), "{effects:?}");
    assert_eq!(queued(&chat), ["behind it"]);
    // Staying lets it go.
    let effects = super::commands::escape(&mut chat, at(14));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert_eq!(sent[0].message, "behind it");
}

// ----- Ctrl+C and Escape while what a turn left is settled ------------------

/// The turn ended with a message sent into it still unanswered: the machine
/// settles what it left, and nothing is on screen.
fn settling() -> Chat {
    let mut chat = holding();
    steer(&mut chat, "unanswered", at(20));
    complete_turn(&mut chat, at(21));
    assert!(chat.busy.is_none() && chat.steering.busy(), "settling");
    chat
}

#[test]
fn ctrl_c_while_a_turn_is_settled_clears_a_draft_and_otherwise_asks_the_stop() {
    let mut chat = settling();
    for character in "draft".chars() {
        chat.key(Key::char(character), at(22));
    }
    assert_eq!(chat.key(Key::ctrl('c'), at(23)), vec![]);
    assert_eq!(chat.composer.text(), "", "cleared, as at rest");
    assert_eq!(stop_threads(&chat.key(Key::ctrl('c'), at(24))), [THREAD]);
}

#[test]
fn escape_while_a_turn_is_settled_asks_the_stop() {
    let mut chat = settling();
    assert_eq!(chat.key(Key::plain(KeyCode::Escape), at(30)), vec![]);
    assert_eq!(stop_threads(&chat.tick(at(200))), [THREAD]);
}

#[test]
fn what_waited_for_the_thread_left_comes_back_and_never_starts_on_the_way() {
    // The turn ends while the switch loads: what waited behind it is held,
    // and once the new thread is open it comes back instead of starting.
    let mut chat = admin();
    submit(&mut chat, "long work", at(1));
    submit(&mut chat, "for the old thread", at(2));
    run(&mut chat, "/thread switch thread-2", at(3));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(4),
    );
    assert!(sends(&complete_turn(&mut chat, at(5))).is_empty(), "held");
    let effects = chat.thread_opened(Ok(opened_thread("thread-2", "")), at(6));
    assert!(sends(&effects).is_empty(), "{effects:?}");
    assert_eq!(chat.composer.text(), "for the old thread");
    assert!(chat.busy.is_none());
}

#[test]
fn a_switch_that_cannot_load_lets_what_waited_go_once_the_turn_ended_meanwhile() {
    let mut chat = admin();
    submit(&mut chat, "long work", at(1));
    submit(&mut chat, "for this thread", at(2));
    run(&mut chat, "/thread switch thread-2", at(3));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(4),
    );
    assert!(sends(&complete_turn(&mut chat, at(5))).is_empty(), "held");
    let effects = chat.thread_opened(Err("Cannot open thread 'thread-2': gone".to_owned()), at(6));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert_eq!(
        (sent[0].message.as_str(), sent[0].thread_id.as_str()),
        ("for this thread", THREAD)
    );
}
