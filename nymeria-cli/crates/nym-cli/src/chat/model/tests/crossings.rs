//! Where two features of the session meet, each as the behavior it should
//! have: a form open while a message is handed back (a stop, a turn that
//! failed or never left, a switch), a stop answered across a thread switch,
//! a form left open by a switch, a switch before the running turn reached
//! the server, and Enter on the slash panel with no catalog.

use nym_core::command::MAX_CATALOG_ENTRIES;
use nym_core::form::Form;
use nym_core::state::CommandLevel;

use super::commands::{
    admin, answer, escape, exchanges, executes, form_fixture, key, lines_run, opened_thread, run,
    typed,
};
use super::*;

const SWITCHED: &str = "thread-2";

fn stopping() -> StopOutcome {
    StopOutcome {
        status: StopStatus::Stopping,
        ..StopOutcome::default()
    }
}

fn idle() -> StopOutcome {
    StopOutcome {
        status: StopStatus::Idle,
        ..StopOutcome::default()
    }
}

/// `/model` with `draft` typed while it was out: its picker opens and puts
/// the draft aside.
fn picker_over(chat: &mut Chat, draft: &str, now: Duration) {
    run(chat, "/model", now);
    typed(chat, draft, now);
    answer(chat, &form_fixture("model-picker")["response"], now);
    assert!(chat.form().is_some(), "the picker is open");
    assert_eq!(chat.composer.text(), "", "the draft is put aside");
}

/// A turn on the fixture thread with one message waiting behind it.
fn turn_with_one_waiting(chat: &mut Chat) {
    submit(chat, "first", at(1));
    submit(chat, "waiting message", at(2));
    assert_eq!(chat.steering.count(), 1);
}

/// The switch result for `thread-2` arrives and the thread loads.
pub(super) fn switch_lands(chat: &mut Chat, now: Duration) -> Vec<Effect> {
    let mut effects = answer(chat, &form_fixture("hint-switch-thread")["response"], now);
    effects.extend(chat.thread_opened(Ok(opened_thread(SWITCHED, "Other")), now));
    effects
}

fn open_thread(chat: &Chat) -> Option<&str> {
    chat.thread.as_ref().map(|thread| thread.id.as_str())
}

// ----- B1: a hand-back while a form has the composer ----------------------

#[test]
fn a_stop_answered_while_a_form_is_open_hands_back_into_the_put_aside_draft() {
    let mut chat = admin();
    turn_with_one_waiting(&mut chat);
    picker_over(&mut chat, "my draft", at(3));
    typed(&mut chat, "son", at(4));
    // Ctrl+C in the form stops the turn, as it does anywhere.
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(5))), 1);
    let mut stopped = stopping();
    stopped.restored_prompts = vec![RestoredPrompt {
        text: "from the server".to_owned(),
        ..RestoredPrompt::default()
    }];
    answer_stop(&mut chat, Ok(stopped), at(6));
    assert_eq!(chat.steering.count(), 0);
    // The form's filter is what was typed in it, nothing more.
    assert_eq!(chat.composer.text(), "son");
    assert_eq!(chat.form().map(Form::input_text), Some("son"));
    // Everything handed back is there once the form closes.
    escape(&mut chat, at(7));
    assert!(chat.form().is_none());
    assert_eq!(
        chat.composer.text(),
        "my draft\n---\nfrom the server\n---\nwaiting message"
    );
}

#[test]
fn a_turn_that_fails_while_a_form_is_open_leaves_the_step_alone() {
    let mut chat = admin();
    turn_with_one_waiting(&mut chat);
    picker_over(&mut chat, "my draft", at(3));
    chat.turn(cancelled(), at(4));
    chat.turn(done(), at(5));
    chat.turn(ended(Delivery::Answered), at(6));
    assert_eq!(chat.composer.text(), "", "the filter is untouched");
    // Enter sends the picked row, and only that.
    let effects = key(&mut chat, KeyCode::Enter, at(7));
    assert_eq!(lines_run(&effects), ["/model claude-sonnet-5-5 thread"]);
    // The step's answer closes the form: the draft and the message are back.
    answer(&mut chat, &form_fixture("hint-model")["response"], at(8));
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), "my draft\n---\nwaiting message");
}

#[test]
fn a_message_that_never_left_comes_back_beside_a_secret_step_not_inside_it() {
    let mut chat = admin();
    submit(&mut chat, "the message that never left", at(1));
    run(&mut chat, "/provider setup mistral", at(2));
    answer(
        &mut chat,
        &form_fixture("chain-first-step")["response"],
        at(3),
    );
    assert!(chat.context().secret);
    typed(&mut chat, "sk-KEY", at(4));
    chat.turn(ended(Delivery::NotSent), at(5));
    assert_eq!(
        chat.composer.text(),
        "sk-KEY",
        "the value is what was typed"
    );
    let effects = key(&mut chat, KeyCode::Enter, at(6));
    assert_eq!(lines_run(&effects), ["/provider setup key sk-KEY"]);
    // The step fails on the way: the form closes and the message is back.
    chat.command_done(Err("timed out".to_owned()), at(7));
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), "the message that never left");
}

#[test]
fn what_was_handed_back_during_a_form_survives_ctrl_g_and_a_chains_next_step() {
    let mut chat = admin();
    turn_with_one_waiting(&mut chat);
    picker_over(&mut chat, "draft", at(3));
    chat.key(Key::ctrl('c'), at(4));
    answer_stop(&mut chat, Ok(stopping()), at(5));
    chat.key(Key::ctrl('g'), at(6));
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), "draft\n---\nwaiting message");

    // A chain: the next step keeps the draft put aside, and what came back.
    let mut chat = admin();
    turn_with_one_waiting(&mut chat);
    run(&mut chat, "/provider setup mistral", at(3));
    typed(&mut chat, "draft", at(3));
    answer(
        &mut chat,
        &form_fixture("chain-first-step")["response"],
        at(4),
    );
    chat.key(Key::ctrl('c'), at(5));
    answer_stop(&mut chat, Ok(stopping()), at(6));
    typed(&mut chat, "code-abc", at(7));
    assert_eq!(
        lines_run(&key(&mut chat, KeyCode::Enter, at(8))),
        ["/provider setup key code-abc"]
    );
    answer(
        &mut chat,
        &form_fixture("chain-later-step")["response"],
        at(9),
    );
    assert!(chat.form().is_some(), "the next step");
    escape(&mut chat, at(10));
    assert_eq!(chat.composer.text(), "draft\n---\nwaiting message");
}

// ----- B2: a stop asked before a switch -----------------------------------

#[test]
fn a_stop_asked_before_a_switch_never_stops_or_empties_the_new_thread() {
    for late in [Ok(idle()), Ok(stopping()), Err("refused".to_owned())] {
        let mut chat = admin();
        submit(&mut chat, "long work", at(1));
        chat.turn(TurnUpdate::Sent, at(2));
        chat.turn(reply("working"), at(2));
        // A switch typed during the turn, then Ctrl+C for that turn.
        run(&mut chat, "/thread switch thread-2", at(3));
        let ticket = stop_of(&chat.key(Key::ctrl('c'), at(4)));
        switch_lands(&mut chat, at(5));
        assert_eq!(open_thread(&chat), Some(SWITCHED));
        // A turn on the new thread, a message behind it, a draft.
        assert_eq!(sends(&submit(&mut chat, "hello there", at(6))).len(), 1);
        submit(&mut chat, "waiting on two", at(7));
        typed(&mut chat, "a draft", at(8));
        // The old stop's answer arrives.
        chat.stopped(ticket, late.clone(), at(9));
        assert_eq!(queued(&chat), ["waiting on two"], "{late:?}");
        assert_eq!(chat.composer.text(), "a draft", "{late:?}");
        let first = TurnUpdate::Event(
            event::parse(
                &json!({"type": "response", "content": "hi", "thread_id": SWITCHED}).to_string(),
                Some(SWITCHED),
            )
            .expect("an event"),
        );
        assert_eq!(stops(&chat.turn(first, at(10))), 0, "{late:?}");
    }
}

// ----- B3: a form open when a switch lands --------------------------------

#[test]
fn a_switch_closes_a_form_of_the_thread_left_and_gives_the_draft_back() {
    let mut chat = admin();
    turn_with_one_waiting(&mut chat);
    chat.turn(TurnUpdate::Sent, at(2));
    chat.turn(reply("working"), at(2));
    run(&mut chat, "/model", at(3));
    run(&mut chat, "/thread switch thread-2", at(3));
    typed(&mut chat, "my draft", at(3));
    let effects = answer(&mut chat, &form_fixture("model-picker")["response"], at(4));
    assert_eq!(lines_run(&effects), ["/thread switch thread-2"]);
    assert!(chat.form().is_some());
    // Enter on the picker: its step waits behind the switch.
    assert!(lines_run(&key(&mut chat, KeyCode::Enter, at(5))).is_empty());
    let effects = switch_lands(&mut chat, at(6));
    assert_eq!(open_thread(&chat), Some(SWITCHED));
    assert!(chat.form().is_none(), "closed by the switch");
    assert!(
        executes(&effects).is_empty(),
        "its step never runs: {effects:?}"
    );
    assert_eq!(chat.commands_waiting(), 0);
    // The draft, and the message that waited for the thread left.
    assert_eq!(chat.composer.text(), "my draft\n---\nwaiting message");
    let notes: Vec<&str> = exchanges(&chat)
        .iter()
        .flat_map(|exchange| exchange.notes.iter().map(String::as_str))
        .collect();
    assert_eq!(
        notes,
        [
            "Closed. Nothing was sent.",
            "The turn on thread thread-1 keeps running on the backend; its reply will be in that \
             thread."
        ]
    );
}

// ----- B4: a switch before the running turn reached the server ------------

/// A new session whose first message is out (its claim too), and a switch
/// to `thread-2` that lands before the turn has shown itself.
pub(super) fn switched_before_the_first_message_landed() -> (Chat, Vec<Effect>) {
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    assert_eq!(
        sends(&submit(&mut chat, "my first message", at(1))).len(),
        1
    );
    run(&mut chat, "/thread switch thread-2", at(2));
    let effects = switch_lands(&mut chat, at(3));
    (chat, effects)
}

#[test]
fn a_switch_before_the_turn_reached_the_server_does_not_cut_its_send_short() {
    let (mut chat, effects) = switched_before_the_first_message_landed();
    assert_eq!(open_thread(&chat), Some(SWITCHED));
    assert!(
        !effects
            .iter()
            .any(|effect| matches!(effect, Effect::Release(_))),
        "its send is not cut short: {effects:?}"
    );
    assert!(
        !notices(&chat)
            .iter()
            .any(|text| text.contains("keeps running")),
        "{:?}",
        notices(&chat)
    );
    // A message for the new thread waits for it.
    assert!(sends(&submit(&mut chat, "on two", at(4))).is_empty());
    // It never left: back in the composer, said for the thread it was for.
    let effects = chat.turn(ended(Delivery::NotSent), at(5));
    assert_eq!(chat.composer.text(), "my first message");
    assert!(
        notices(&chat)
            .iter()
            .any(|text| text.contains("0000abcd") && text.contains("not sent")),
        "{:?}",
        notices(&chat)
    );
    // What waited goes out now, on the new thread.
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert_eq!(
        (sent[0].thread_id.as_str(), sent[0].message.as_str()),
        (SWITCHED, "on two")
    );
}

#[test]
fn a_turn_left_before_it_reached_the_server_is_let_go_once_it_does() {
    let (mut chat, _) = switched_before_the_first_message_landed();
    assert!(sends(&submit(&mut chat, "on two", at(4))).is_empty());
    assert!(
        notice_text(&chat, at(4)).ends_with("sent once the other thread's message is."),
        "the wait is said: {}",
        notice_text(&chat, at(4))
    );
    // Its claim is the thread left's: the session stays on the new one.
    assert_eq!(chat.turn(TurnUpdate::Claimed, at(5)), []);
    assert_eq!(open_thread(&chat), Some(SWITCHED));
    let entries = chat.session.transcript.len();
    let left = chat
        .left_turn
        .as_ref()
        .map(|left| left.id)
        .expect("the turn left");
    let effects = chat.turn(TurnUpdate::Sent, at(6));
    assert!(effects.contains(&Effect::Release(left)), "{effects:?}");
    assert!(
        notices(&chat)
            .iter()
            .any(|text| text.contains("0000abcd") && text.contains("keeps running")),
        "{:?}",
        notices(&chat)
    );
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert_eq!(
        (sent[0].thread_id.as_str(), sent[0].message.as_str()),
        (SWITCHED, "on two")
    );
    // Only the note and the new turn joined the new thread's transcript.
    assert_eq!(chat.session.transcript.len(), entries + 3);
}

#[test]
fn a_turn_left_whose_request_failed_says_so_on_the_thread_open() {
    for (delivery, back) in [
        (Delivery::NotSent, "my first message"),
        (Delivery::Unanswered, ""),
    ] {
        let (mut chat, _) = switched_before_the_first_message_landed();
        let entries = chat.session.transcript.len();
        // The driver's error event, then its end: the thread left's.
        let failed = TurnUpdate::Event(
            event::parse(
                &json!({"type": "error", "content": "connection refused", "code": "api_transport_error", "thread_id": "0000abcd"}).to_string(),
                Some("0000abcd"),
            )
            .expect("an event"),
        );
        assert_eq!(chat.turn(failed, at(4)), []);
        assert_eq!(chat.session.transcript.len(), entries, "{delivery:?}");
        chat.turn(ended(delivery), at(5));
        assert_eq!(chat.composer.text(), back, "{delivery:?}");
        let said = notices(&chat);
        let note = said.last().expect("a note");
        assert!(note.contains("0000abcd"), "{note}");
        if delivery == Delivery::Unanswered {
            assert!(note.contains("may not have reached"), "{note}");
        }
        // Nothing stands in the way any more.
        assert_eq!(sends(&submit(&mut chat, "next", at(6))).len(), 1);
    }
}

// ----- B6: Enter on the slash panel with no catalog -----------------------

#[test]
fn with_no_catalog_enter_sends_a_typed_server_command_as_typed() {
    for word in ["/status", "/log", "/exp"] {
        let mut chat = ready();
        typed(&mut chat, word, at(1));
        let effects = key(&mut chat, KeyCode::Enter, at(2));
        assert_eq!(
            executes(&effects),
            [(word, THREAD)],
            "{word}: composer {:?}, notice {:?}",
            chat.composer.text(),
            notice_text(&chat, at(3))
        );
    }
}

#[test]
fn a_failed_catalog_fetch_is_tried_again_when_the_panel_opens_later() {
    let mut chat = ready();
    let effects = typed(&mut chat, "/", at(60_000));
    assert_eq!(effects, [Effect::FetchCatalog]);
}

#[test]
fn a_failed_catalog_fetch_is_tried_again_not_more_than_every_few_seconds() {
    let mut chat = ready();
    // Failed at 0: too soon, then the panel is not up, then due.
    assert_eq!(typed(&mut chat, "/", at(1_000)), []);
    chat.composer.load("");
    assert_eq!(typed(&mut chat, "hello", at(9_000)), []);
    chat.composer.load("");
    assert_eq!(typed(&mut chat, "/", at(9_000)), [Effect::FetchCatalog]);
    // While it is out, and when it fails again, the clock starts over.
    assert_eq!(typed(&mut chat, "s", at(10_000)), []);
    chat.catalog_fetched(Err("refused".to_owned()), at(11_000));
    assert_eq!(typed(&mut chat, "t", at(14_000)), []);
    assert_eq!(typed(&mut chat, "a", at(16_000)), [Effect::FetchCatalog]);
    // Once a catalog arrived, nothing more is asked.
    chat.catalog_fetched(Ok(super::commands::entries("user")), at(17_000));
    chat.composer.load("");
    assert_eq!(typed(&mut chat, "/", at(60_000)), []);
}

// ----- B7: a catalog too large to read ------------------------------------

/// `count` catalog entries, each a command of its own.
fn many_entries(count: usize) -> Vec<Value> {
    (0..count)
        .map(|index| json!({"name": format!("cmd{index}"), "description": "x", "category": "Misc"}))
        .collect()
}

#[test]
fn a_catalog_over_the_cap_is_refused_said_once_and_not_kept() {
    let mut chat = admin();
    let held = chat.catalog.clone();
    let (effects, shown) = chat.catalog_fetched(Ok(many_entries(MAX_CATALOG_ENTRIES + 1)), at(1));
    assert_eq!(effects, [], "nothing saved, nothing asked");
    assert!(shown, "the notice is painted");
    assert_eq!(chat.catalog, held, "the catalog held stays");
    let said = "The backend listed 2,001 commands, more than nym reads. The list that / opens \
                holds nym's own.";
    assert_eq!(notice_text(&chat, at(2)), said);
    assert_eq!(notices(&chat), [said], "too long for the bar");
    // Said once: a second refusal is quiet, and the panel never asks again.
    let mut chat = ready();
    chat.catalog_fetched(Ok(many_entries(MAX_CATALOG_ENTRIES + 1)), at(1));
    chat.say("something else", at(2));
    let (effects, shown) = chat.catalog_fetched(Ok(many_entries(MAX_CATALOG_ENTRIES + 5)), at(3));
    assert_eq!((effects, shown), (vec![], false));
    assert_eq!(notice_text(&chat, at(3)), "something else");
    assert_eq!(typed(&mut chat, "/", at(60_000)), []);
    // At the cap it is read.
    let (effects, _) = chat.catalog_fetched(Ok(many_entries(MAX_CATALOG_ENTRIES)), at(61_000));
    assert_eq!(effects.len(), 1, "saved");
    assert!(!chat.catalog.is_empty());
}

#[test]
fn a_cached_catalog_over_the_cap_is_left_unread() {
    let mut chat = chat();
    chat.use_cached_catalog(&many_entries(MAX_CATALOG_ENTRIES + 1), "default", "1.0.0");
    assert!(chat.catalog.is_empty());
    chat.use_cached_catalog(&many_entries(3), "default", "1.0.0");
    assert!(!chat.catalog.is_empty());
}

// ----- B8: what holds a typed secret ---------------------------------------

#[test]
fn debug_output_of_what_holds_a_typed_secret_hides_it() {
    let mut chat = admin();
    let effects = run(&mut chat, "/auth set K7Q2 sk-DEBUG-SECRET-1", at(1));
    assert!(!format!("{effects:?}").contains("DEBUG-SECRET"));
    assert!(!format!("{:?}", chat.command_out).contains("DEBUG-SECRET"));

    let mut chat = admin();
    run(&mut chat, "/provider setup mistral", at(1));
    answer(
        &mut chat,
        &form_fixture("chain-first-step")["response"],
        at(2),
    );
    typed(&mut chat, "sk-STEP-SECRET-2", at(3));
    assert!(!format!("{:?}", chat.form).contains("STEP-SECRET"));
    assert!(!format!("{:?}", chat.composer).contains("STEP-SECRET"));
    let effects = key(&mut chat, KeyCode::Enter, at(4));
    assert!(!format!("{effects:?}").contains("STEP-SECRET"));
    assert!(!format!("{:?}", chat.command_out).contains("STEP-SECRET"));
    assert!(!format!("{:?}", chat.form).contains("STEP-SECRET"));
}

// ----- B8: a command that wrote to the thread not yet claimed --------------

#[test]
fn a_command_that_changed_the_new_thread_makes_it_the_one_to_resume() {
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    assert_eq!(chat.resume_thread(), None);
    // A result that carries no hint changed nothing there.
    run(&mut chat, "/status", at(1));
    answer(&mut chat, &super::commands::said("All good."), at(2));
    assert_eq!(chat.resume_thread(), None);
    // A failed one neither.
    run(&mut chat, "/thread rename Planning", at(3));
    let mut failed = form_fixture("hint-thread-label")["response"].clone();
    failed["success"] = json!(false);
    answer(&mut chat, &failed, at(4));
    assert_eq!(chat.resume_thread(), None);
    run(&mut chat, "/thread rename Planning", at(5));
    answer(
        &mut chat,
        &form_fixture("hint-thread-label")["response"],
        at(6),
    );
    assert_eq!(chat.resume_thread(), Some("0000abcd"));
    // Once a thread is open, that one.
    assert_eq!(admin().resume_thread(), Some(THREAD));
}

// ----- B9: behaviors the survivor table found untested ---------------------

#[test]
fn help_for_help_is_the_servers_card() {
    for line in ["/help help", "/help /help", "/h /h"] {
        let mut chat = admin();
        assert_eq!(executes(&run(&mut chat, line, at(1))), [(line, THREAD)]);
    }
}

#[test]
fn a_form_step_whose_call_fails_closes_the_form_and_says_why() {
    let mut chat = admin();
    picker_over(&mut chat, "", at(1));
    let effects = key(&mut chat, KeyCode::Enter, at(2));
    assert_eq!(lines_run(&effects), ["/model claude-sonnet-5-5 thread"]);
    chat.command_done(Err("connection refused".to_owned()), at(3));
    assert!(chat.form().is_none());
    let last = exchanges(&chat).pop().expect("an entry");
    assert_eq!(last.line, "/model claude-sonnet-5-5 thread");
    assert_eq!(last.level, CommandLevel::Error);
    assert!(
        last.output.contains("connection refused"),
        "{}",
        last.output
    );
}

#[test]
fn a_switch_forgets_the_title_heard_on_the_thread_left() {
    let mut chat = admin();
    run(&mut chat, "/thread rename scrubbed-1", at(1));
    answer(
        &mut chat,
        &form_fixture("hint-thread-label")["response"],
        at(2),
    );
    assert_eq!(chat.title.as_deref(), Some("scrubbed-1"));
    run(&mut chat, "/thread switch thread-2", at(3));
    switch_lands(&mut chat, at(4));
    assert_eq!(chat.title, None);
}

#[test]
fn a_switch_forgets_the_model_a_command_set_on_the_thread_left() {
    let mut chat = admin();
    run(&mut chat, "/model claude-sonnet-5-5", at(1));
    answer(&mut chat, &form_fixture("hint-model")["response"], at(2));
    assert!(chat.model_hint.is_some());
    run(&mut chat, "/thread switch thread-2", at(3));
    switch_lands(&mut chat, at(4));
    assert_eq!(chat.model_hint, None);
    assert_eq!(chat.session.model, "", "nothing ran here yet");
}

#[test]
fn a_submitted_steps_text_leaves_the_composer() {
    let mut chat = admin();
    picker_over(&mut chat, "", at(1));
    typed(&mut chat, "opus", at(2));
    assert_eq!(lines_run(&key(&mut chat, KeyCode::Enter, at(3))).len(), 1);
    assert_eq!(chat.composer.text(), "");

    let mut chat = admin();
    run(&mut chat, "/provider setup mistral", at(1));
    answer(
        &mut chat,
        &form_fixture("chain-first-step")["response"],
        at(2),
    );
    typed(&mut chat, "sk-LEAVES", at(3));
    assert_eq!(lines_run(&key(&mut chat, KeyCode::Enter, at(4))).len(), 1);
    assert_eq!(chat.composer.text(), "", "the masked value is gone");
}
