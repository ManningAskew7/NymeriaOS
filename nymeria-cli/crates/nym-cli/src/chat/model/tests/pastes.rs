//! Milestone 6 lane PW in the session: keys faster than typing taken as
//! one paste where the terminal sends no paste events (D139), held keys
//! landing where they were typed whatever opens meanwhile, and a large
//! paste kept in the composer as one element that leaves it in full by
//! every way out (D29).

use nym_core::composer::{KEY_GAP, PASTE_MAX_CHARS, PasteBursts, QUIET};

use super::commands::{admin, answer, escape, form_fixture, run};
use super::*;
use crate::chat::escape::ESCAPE_WAIT;

/// A session whose terminal delivers no paste events.
fn bursting() -> Chat {
    let mut chat = ready();
    chat.bursts = PasteBursts::new(true);
    chat
}

/// `text` as a terminal without bracketed paste types it out: every key
/// in one read, so at one moment, a line break as Enter.
fn typed_out(chat: &mut Chat, text: &str, now: Duration) -> Vec<Effect> {
    let mut effects = Vec::new();
    for character in text.chars() {
        let key = if character == '\n' {
            Key::plain(KeyCode::Enter)
        } else {
            Key::char(character)
        };
        effects.extend(chat.key(key, now));
    }
    effects
}

/// What the composer draws: its text with each large paste as a label.
fn shown(chat: &Chat) -> String {
    chat.composer
        .layout_request(&chat.context())
        .text
        .to_owned()
}

/// A paste over the size that makes it one element, on three lines.
fn large() -> String {
    let line = "abcdefghij".repeat(PASTE_MAX_CHARS / 20);
    format!("{line}\n{line}\nand the end")
}

// ----- D139: pastes told apart by their speed -------------------------------

#[test]
fn keys_faster_than_typing_are_one_paste_whose_line_breaks_submit_nothing() {
    let mut chat = bursting();
    let effects = typed_out(&mut chat, "first line\nsecond line\n", at(10));
    assert!(sends(&effects).is_empty(), "{effects:?}");
    assert_eq!(chat.composer.text(), "", "held until the paste goes quiet");
    assert_eq!(chat.deadline(at(10)), Some(at(10) + QUIET));
    assert!(chat.tick(at(10) + QUIET - at(1)).is_empty());
    assert_eq!(chat.composer.text(), "");
    assert_eq!(chat.tick(at(10) + QUIET), vec![]);
    assert_eq!(chat.composer.text(), "first line\nsecond line\n");
    assert!(chat.busy.is_none(), "nothing was sent");
    // One undo takes the whole paste back: it was one edit.
    chat.key(Key::ctrl('z'), at(400));
    chat.tick(at(500));
    assert_eq!(chat.composer.text(), "");
}

#[test]
fn enter_after_the_paste_sends_it_and_text_typed_at_a_human_pace_sends_too() {
    let mut chat = bursting();
    typed_out(&mut chat, "one\ntwo", at(10));
    chat.tick(at(10) + QUIET);
    let mut effects = chat.key(Key::plain(KeyCode::Enter), at(300));
    assert!(sends(&effects).is_empty(), "held a moment, as every key is");
    effects.extend(chat.tick(at(300) + KEY_GAP));
    assert_eq!(sends(&effects)[0].message, "one\ntwo");

    let mut chat = bursting();
    let mut effects = Vec::new();
    for (index, key) in [Key::char('o'), Key::char('k'), Key::plain(KeyCode::Enter)]
        .into_iter()
        .enumerate()
    {
        let now = at(100 * u64::try_from(index).expect("small"));
        effects.extend(chat.key(key, now));
    }
    effects.extend(chat.tick(at(1_000)));
    assert_eq!(sends(&effects)[0].message, "ok");
}

#[test]
fn the_rest_of_a_key_split_after_its_escape_is_still_dropped_not_pasted() {
    // Ctrl+Up as Escape, then `[1;5A` in one piece: fast enough to look
    // like a paste, but the Escape filter sees it first.
    let mut chat = ready();
    submit(&mut chat, "long task", at(0));
    chat.bursts = PasteBursts::new(true);
    assert_eq!(chat.key(Key::plain(KeyCode::Escape), at(100)), vec![]);
    typed_out(&mut chat, "[1;5A", at(110));
    assert_eq!(chat.tick(at(1_000)), vec![]);
    assert_eq!(chat.composer.text(), "", "nothing was typed");
    assert!(chat.busy.is_some(), "and nothing was stopped");
}

/// `text` typed at a human pace from `from` ms, each key settled; the
/// moment after the last.
fn typed_slowly(chat: &mut Chat, text: &str, from: u64) -> u64 {
    let mut now = from;
    for character in text.chars() {
        chat.key(Key::char(character), at(now));
        chat.tick(at(now) + KEY_GAP);
        now += 150;
    }
    now
}

fn approval(record: &str) -> serde_json::Value {
    json!({"type": "hook_approval", "thread_id": THREAD, "record_id": record,
        "tool_name": "bash_execute", "prompt": "Deploy now?", "tool_args_preview": "deploy.sh"})
}

fn answers(effects: &[Effect]) -> usize {
    effects
        .iter()
        .filter(|effect| matches!(effect, Effect::Watch(WatchEffect::Answer { .. })))
        .count()
}

#[test]
fn a_paste_that_starts_with_a_blank_line_sends_nothing() {
    let mut chat = bursting();
    let now = typed_slowly(&mut chat, "Here is the log:", 0);
    let mut effects = typed_out(&mut chat, "\n\nERROR one\nERROR two\n", at(now));
    effects.extend(chat.tick(at(now) + QUIET));
    assert!(sends(&effects).is_empty(), "{:?}", sends(&effects));
    assert_eq!(
        chat.composer.text(),
        "Here is the log:\n\nERROR one\nERROR two\n"
    );
    // Tab-indented code keeps every tab, none taken for completion.
    let mut chat = bursting();
    for key in [
        Key::plain(KeyCode::Tab),
        Key::plain(KeyCode::Tab),
        Key::char('i'),
        Key::char('f'),
    ] {
        chat.key(key, at(10));
    }
    chat.tick(at(10) + QUIET);
    assert_eq!(chat.composer.text(), "\t\tif");
}

#[test]
fn a_paste_that_starts_with_a_blank_line_answers_no_open_prompt() {
    let mut chat = bursting();
    chat.feed(feed_event(approval("rec-1")), at(0));
    assert!(chat.form().is_some(), "the approval form is open");
    // Long after the form's Enter guard.
    let mut effects = typed_out(&mut chat, "\n\nsome notes\n", at(2_000));
    effects.extend(chat.tick(at(2_000) + QUIET));
    assert_eq!(answers(&effects), 0, "{effects:?}");
    assert!(chat.form().is_some(), "still asking");
}

#[test]
fn a_held_enter_is_still_typed() {
    let mut chat = bursting();
    let now = typed_slowly(&mut chat, "hi", 0);
    // Key repeat faster than the gap: never a paste, each Enter a key.
    let mut effects = Vec::new();
    for step in 0..4 {
        effects.extend(chat.key(Key::plain(KeyCode::Enter), at(now + step)));
    }
    effects.extend(chat.tick(at(now + 1_000)));
    let sent: Vec<&str> = sends(&effects)
        .iter()
        .map(|send| send.message.as_str())
        .collect();
    assert_eq!(
        sent,
        ["hi"],
        "the first sends the draft, the rest find it empty"
    );
}

#[test]
fn a_prompt_that_arrives_while_a_paste_is_held_opens_after_it_lands_in_the_draft() {
    let mut chat = bursting();
    typed_out(&mut chat, "important pasted text", at(10));
    assert_eq!(chat.composer.text(), "", "held");
    chat.feed(feed_event(approval("rec-2")), at(20));
    assert!(chat.form().is_none(), "not while keys are held");
    assert!(
        !notice_text(&chat, at(20)).contains("It opens when"),
        "nothing visible is in its way: {}",
        notice_text(&chat, at(20))
    );
    chat.tick(at(10) + QUIET);
    assert!(chat.form().is_some(), "open once the paste is handed on");
    assert_eq!(chat.composer.text(), "", "the composer is the form's");
    // Left pending with Escape: the draft comes back, the paste in it.
    escape(&mut chat, at(500));
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), "important pasted text");
}

#[test]
fn a_commands_form_that_opens_while_keys_are_held_leaves_them_in_the_draft() {
    // A paste, then a short run of typed keys.
    for (held, deadline) in [("pasted words", QUIET), ("ok", KEY_GAP)] {
        let mut chat = admin();
        chat.bursts = PasteBursts::new(true);
        run(&mut chat, "/model", at(1));
        typed_out(&mut chat, held, at(2));
        assert_eq!(chat.composer.text(), "", "held");
        answer(&mut chat, &form_fixture("model-picker")["response"], at(3));
        assert!(chat.form().is_some());
        chat.tick(at(2) + deadline);
        assert_eq!(chat.composer.text(), "", "the form's filter took nothing");
        escape(&mut chat, at(500));
        assert!(chat.form().is_none());
        assert_eq!(chat.composer.text(), held, "back with the draft");
    }
}

#[test]
fn keys_typed_into_a_form_that_closed_by_itself_go_with_it() {
    let mut chat = bursting();
    let now = typed_slowly(&mut chat, "my draft", 0);
    chat.feed(feed_event(approval("rec-1")), at(now));
    assert!(chat.form().is_some());
    typed_out(&mut chat, "meant for the form", at(now + 2_000));
    let ended = json!({"type": "hook_approval_resolved", "thread_id": THREAD,
        "record_id": "rec-1", "tool_name": "bash_execute", "outcome": "approved",
        "resolved_by": "desktop"});
    chat.feed(feed_event(ended), at(now + 2_010));
    assert!(chat.form().is_none(), "answered elsewhere");
    let effects = chat.tick(at(now + 2_000) + QUIET);
    assert!(sends(&effects).is_empty());
    assert_eq!(
        chat.composer.text(),
        "my draft",
        "the chat draft, untouched"
    );
}

#[test]
fn stop_and_leave_keys_pressed_just_after_a_paste_still_act() {
    // Ctrl+C 40 ms after the paste's last key stops the turn.
    let mut chat = ready();
    submit(&mut chat, "long task", at(0));
    chat.bursts = PasteBursts::new(true);
    typed_out(&mut chat, "pasted", at(100));
    let mut effects = chat.key(Key::ctrl('c'), at(140));
    effects.extend(chat.tick(at(2_000)));
    assert_eq!(stops(&effects), 1);
    // Editing keys act too: Home just after the paste, then Ctrl+D, which
    // deletes forward.
    let mut chat = bursting();
    typed_out(&mut chat, "abc", at(100));
    chat.key(Key::plain(KeyCode::Home), at(140));
    chat.key(Key::ctrl('d'), at(300));
    chat.tick(at(2_000));
    assert_eq!(chat.composer.text(), "bc", "Home and Ctrl+D both acted");
}

#[test]
fn an_escape_let_go_while_a_paste_is_held_comes_after_the_paste() {
    // The Escape is pressed after the paste's keys, by more than the gap,
    // and let go by its filter before the paste goes quiet.
    let mut chat = ready();
    submit(&mut chat, "long task", at(0));
    chat.bursts = PasteBursts::new(true);
    typed_out(&mut chat, "pasted", at(100));
    let pressed = 100 + KEY_GAP.as_millis() as u64 + 1;
    assert!(
        chat.key(Key::plain(KeyCode::Escape), at(pressed))
            .is_empty()
    );
    let let_go = at(pressed) + ESCAPE_WAIT;
    assert!(let_go < at(100) + QUIET, "the paste is still held");
    let effects = chat.tick(let_go);
    assert_eq!(chat.composer.text(), "pasted", "the paste first");
    assert_eq!(stops(&effects), 1, "then the Escape");
    // One pressed with the paste came with it: dropped, nothing stops.
    let mut chat = ready();
    submit(&mut chat, "long task", at(0));
    chat.bursts = PasteBursts::new(true);
    typed_out(&mut chat, "pasted", at(100));
    chat.key(Key::plain(KeyCode::Escape), at(101));
    let mut effects = chat.tick(at(101) + ESCAPE_WAIT);
    effects.extend(chat.tick(at(2_000)));
    assert_eq!(stops(&effects), 0);
    assert_eq!(chat.composer.text(), "pasted");
}

#[test]
fn typing_read_in_one_batch_is_taken_as_a_paste_a_known_limit() {
    // D139: keys typed while the loop was busy are read together, at one
    // moment, and three of them are a paste: Enter is a line break.
    let mut chat = bursting();
    let mut effects = typed_out(&mut chat, "ok\n", at(500));
    effects.extend(chat.tick(at(2_000)));
    assert!(sends(&effects).is_empty());
    assert_eq!(chat.composer.text(), "ok\n");
}

#[test]
fn a_paste_event_switches_the_detector_off() {
    let mut chat = bursting();
    chat.key(Key::Paste("real paste".to_owned()), at(1));
    assert!(!chat.bursts.on());
    assert_eq!(chat.composer.text(), "real paste");
    let effects = typed_out(&mut chat, "\n", at(2));
    assert_eq!(
        sends(&effects)[0].message,
        "real paste",
        "Enter is a key again"
    );
}

// ----- D29: a large paste is one element and leaves in full ----------------

#[test]
fn a_large_paste_is_drawn_as_its_label_and_sent_echoed_and_kept_in_full() {
    let pasted = large();
    let mut chat = ready();
    typed_out(&mut chat, "look: ", at(1));
    chat.key(Key::Paste(pasted.clone()), at(2));
    assert_eq!(shown(&chat), "look: [pasted text #1: 1,013 chars, 3 lines]");
    let effects = chat.key(Key::plain(KeyCode::Enter), at(3));
    let full = format!("look: {pasted}");
    assert_eq!(sends(&effects)[0].message, full);
    assert_eq!(
        user_messages(&chat),
        std::slice::from_ref(&full),
        "the echo"
    );
    assert!(
        effects.contains(&Effect::Remember(full)),
        "the history file"
    );
}

#[test]
fn a_large_paste_typed_out_as_keys_is_one_element_too() {
    let pasted = large();
    let mut chat = bursting();
    typed_out(&mut chat, &pasted, at(1));
    chat.tick(at(1) + QUIET);
    assert_eq!(shown(&chat), "[pasted text #1: 1,013 chars, 3 lines]");
    assert_eq!(chat.composer.text(), pasted);
}

#[test]
fn a_large_paste_queued_during_a_turn_comes_back_whole_and_as_text() {
    let pasted = large();
    let mut chat = ready();
    submit(&mut chat, "long task", at(10));
    chat.key(Key::Paste(pasted.clone()), at(20));
    chat.key(Key::plain(KeyCode::Enter), at(21));
    assert_eq!(queued(&chat), std::slice::from_ref(&pasted));
    chat.key(Key::plain(KeyCode::Down), at(30));
    assert_eq!(chat.composer.text(), pasted);
    assert_eq!(shown(&chat), pasted, "what comes back is text");
}

#[test]
fn the_editor_gets_a_large_paste_in_full_and_gives_back_text() {
    let pasted = large();
    let mut chat = ready();
    chat.key(Key::Paste(pasted.clone()), at(1));
    chat.key(Key::ctrl('x'), at(2));
    assert_eq!(
        chat.key(Key::ctrl('e'), at(3)),
        vec![Effect::OpenEditor(pasted.clone())]
    );
    chat.edited(Ok(format!("{pasted}\n")), at(4));
    assert_eq!(shown(&chat), pasted);
}

#[test]
fn a_draft_a_form_put_aside_comes_back_in_full() {
    let pasted = large();
    let mut chat = admin();
    run(&mut chat, "/model", at(1));
    chat.key(Key::Paste(pasted.clone()), at(2));
    answer(&mut chat, &form_fixture("model-picker")["response"], at(3));
    assert_eq!(chat.composer.text(), "", "the composer is the form's");
    escape(&mut chat, at(4));
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), pasted);
}

#[test]
fn an_at_word_inside_a_large_paste_is_read_as_typed() {
    let pasted = format!("{}\nsee @notes.md please", "y".repeat(PASTE_MAX_CHARS));
    let mut chat = ready();
    chat.key(Key::Paste(pasted.clone()), at(1));
    let effects = chat.key(Key::plain(KeyCode::Enter), at(2));
    assert_eq!(
        effects,
        [Effect::Check {
            ticket: chat.check_ticket,
            check: Check::Line(pasted),
        }],
        "the files it names are asked about, as for typed text"
    );
}
