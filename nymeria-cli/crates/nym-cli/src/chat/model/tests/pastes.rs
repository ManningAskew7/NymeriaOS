//! Milestone 6 lane PW in the session: keys faster than typing taken as
//! one paste where the terminal sends no paste events (D139), and a large
//! paste kept in the composer as one element that leaves it in full by
//! every way out (D29).

use nym_core::composer::{KEY_GAP, PASTE_MAX_CHARS, PasteBursts, QUIET};

use super::commands::{admin, answer, escape, form_fixture, run};
use super::*;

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
