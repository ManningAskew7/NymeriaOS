//! A message the provider refused: the server takes its exchange out of the
//! thread (`turn_rewound`), and the message comes back to be edited, once,
//! never sent again by this client.

use super::commands::{admin, answer, escape, form_fixture, run, typed};
use super::*;

const NOT_PUT_BACK: &str = "The refused message was not put back; Up finds it.";

fn rewound(prompt: &str) -> TurnUpdate {
    wire(json!({
        "type": "turn_rewound", "autonomous": false, "reason": "refusal", "removed": 2,
        "prompt": prompt, "content": "The turn was declined, so it was rewound.",
        "thread_id": THREAD,
    }))
}

/// The message in flight is refused, and its turn ends.
fn refuse(chat: &mut Chat, prompt: &str, now: Duration) -> Vec<Effect> {
    let mut effects = chat.turn(rewound(prompt), now);
    effects.extend(chat.turn(done(), now));
    effects.extend(chat.turn(ended(Delivery::Answered), now));
    effects
}

/// What Up shows, press after press.
fn up(chat: &mut Chat, presses: usize, now: Duration) -> String {
    for _ in 0..presses {
        chat.key(Key::plain(KeyCode::PageUp), now);
    }
    chat.composer.text().to_owned()
}

fn remembered(effects: &[Effect]) -> Vec<&Effect> {
    effects
        .iter()
        .filter(|effect| matches!(effect, Effect::Remember(_)))
        .collect()
}

#[test]
fn a_refused_message_comes_back_once_and_is_not_sent_again() {
    let mut chat = ready();
    submit(&mut chat, "a delicate question", at(10));
    let mut effects = chat.turn(rewound("a delicate question"), at(20));
    assert_eq!(chat.composer.text(), "a delicate question");
    assert_eq!(chat.composer.caret(), "a delicate question".len());
    assert_eq!(
        user_messages(&chat),
        Vec::<String>::new(),
        "the exchange is gone"
    );
    // Told again, and after the user cleared it: it stays cleared.
    chat.key(Key::ctrl('u'), at(21));
    effects.extend(chat.turn(rewound("a delicate question"), at(22)));
    effects.extend(chat.turn(done(), at(23)));
    effects.extend(chat.turn(ended(Delivery::Answered), at(23)));
    effects.extend(chat.tick(at(60_000)));
    assert_eq!(chat.composer.text(), "");
    assert_eq!(notice_text(&chat, at(24)), "", "nothing more is said");
    assert_eq!(effects, vec![], "nothing is sent");
    assert!(chat.busy.is_none());
}

#[test]
fn a_draft_typed_since_stays_and_a_notice_says_where_the_refused_message_is() {
    let mut chat = ready();
    submit(&mut chat, "a delicate question", at(10));
    typed(&mut chat, "meanwhile", at(15));
    let effects = refuse(&mut chat, "a delicate question", at(20));
    assert_eq!(chat.composer.text(), "meanwhile");
    assert_eq!(notice_text(&chat, at(21)), NOT_PUT_BACK);
    assert!(sends(&effects).is_empty());
    assert_eq!(remembered(&effects), Vec::<&Effect>::new(), "it is there");
    assert_eq!(up(&mut chat, 1, at(30)), "a delicate question");
    chat.key(Key::alt('>'), at(31));
    assert_eq!(chat.composer.text(), "meanwhile");
}

#[test]
fn a_blank_draft_is_nothing_to_keep() {
    let mut chat = ready();
    submit(&mut chat, "question", at(10));
    typed(&mut chat, "  ", at(15));
    refuse(&mut chat, "question", at(20));
    assert_eq!(chat.composer.text(), "question");
}

#[test]
fn a_form_keeps_the_composer_and_the_message_goes_to_the_draft_behind_it() {
    for (draft, after) in [("", "question"), ("meanwhile", "meanwhile")] {
        let mut chat = admin();
        submit(&mut chat, "question", at(10));
        run(&mut chat, "/model", at(11));
        typed(&mut chat, draft, at(12));
        answer(&mut chat, &form_fixture("model-picker")["response"], at(13));
        refuse(&mut chat, "question", at(20));
        assert!(chat.form().is_some());
        assert_eq!(chat.composer.text(), "", "the form's filter is its own");
        escape(&mut chat, at(30));
        assert_eq!(chat.composer.text(), after);
    }
}

#[test]
fn the_message_comes_back_as_typed_or_as_the_server_holds_it_when_that_is_more() {
    // Its files' tokens, which the server's copy does not have.
    let mut chat = ready();
    submit(&mut chat, "see @notes.md", at(10));
    chat.checked(
        chat.check_ticket,
        Ok(Checked {
            message: "see".to_owned(),
            files: vec!["/work/notes.md".into()],
            ..Checked::default()
        }),
        at(11),
    );
    refuse(&mut chat, "see", at(20));
    assert_eq!(chat.composer.text(), "see @notes.md");

    // Refused with a message before it that never got a reply.
    let mut chat = ready();
    submit(&mut chat, "and this", at(10));
    refuse(&mut chat, "first that\n\nand \u{7}this", at(20));
    assert_eq!(chat.composer.text(), "first that\n\nand this");

    // The server names none.
    let mut chat = ready();
    submit(&mut chat, "question", at(10));
    refuse(&mut chat, "", at(20));
    assert_eq!(chat.composer.text(), "question");
}

#[test]
fn a_refused_message_no_history_entry_holds_is_added_for_up() {
    let mut chat = ready();
    submit(&mut chat, "and this", at(10));
    typed(&mut chat, "meanwhile", at(15));
    let effects = refuse(&mut chat, "first that\n\nand this", at(20));
    assert_eq!(
        remembered(&effects),
        [&Effect::Remember("first that\n\nand this".to_owned())]
    );
    assert_eq!(up(&mut chat, 1, at(30)), "first that\n\nand this");
}

#[test]
fn a_scheduled_turns_refusal_hands_nothing_back() {
    let mut chat = ready();
    submit(&mut chat, "question", at(10));
    chat.turn(
        wire(
            json!({"type": "turn_rewound", "autonomous": true, "prompt": "the todo's prompt",
            "thread_id": THREAD}),
        ),
        at(20),
    );
    assert_eq!(chat.composer.text(), "");
    assert_eq!(notice_text(&chat, at(21)), "");
}

#[test]
fn what_waited_behind_a_refused_message_goes_out_and_the_refused_one_does_not() {
    let mut chat = ready();
    submit(&mut chat, "refused", at(10));
    submit(&mut chat, "next", at(11));
    let effects = refuse(&mut chat, "refused", at(20));
    let sent: Vec<&str> = sends(&effects)
        .iter()
        .map(|request| request.message.as_str())
        .collect();
    assert_eq!(sent, ["next"]);
    assert_eq!(chat.composer.text(), "refused");
}
