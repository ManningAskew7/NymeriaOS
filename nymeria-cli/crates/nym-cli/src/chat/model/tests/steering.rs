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

use super::commands::{admin, answer, form_fixture, opened_thread, run};
use super::*;

/// What the turn on screen's request said when it took the thread.
fn took_the_thread() -> TurnUpdate {
    TurnUpdate::Started(
        event::parse(
            &json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": THREAD, "seq": 1})
                .to_string(),
            Some(THREAD),
        )
        .expect("an event"),
    )
}

fn receipt(prompt_id: &str) -> TurnUpdate {
    wire(
        json!({"type": "prompt_queued", "prompt_id": prompt_id, "queue_thread_id": THREAD,
                "position": 1, "thread_id": THREAD}),
    )
}

/// The holder's stream says its turn read `text` (`prompt_id`).
fn injected(prompt_id: &str, text: &str) -> TurnUpdate {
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
fn steer(chat: &mut Chat, text: &str, now: Duration) -> MessageId {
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

fn stopping_with(restored: &[(&str, &str)]) -> StopOutcome {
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
    assert!(chat.context().queued);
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

#[test]
fn down_with_nothing_queued_asks_nothing() {
    let mut chat = holding();
    assert!(!chat.context().queued);
    assert_eq!(chat.key(Key::plain(KeyCode::Down), at(20)), vec![]);
    assert_eq!(notice_text(&chat, at(21)), "");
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
        ["The turn is still running on the server; its reply will be in the thread."]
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
            "The turn is still running on the server; its reply will be in the thread.",
            "1 sent message is still queued on the server; the turn will pick it up.",
            "1 queued message was not sent. Up recalls it in the next session.",
            "Saved in cli.json: leaving during a turn now leaves it running.",
        ]
    );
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
