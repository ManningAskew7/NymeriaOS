//! A message the provider refused: the server takes its exchange out of the
//! thread (`turn_rewound`), and the message comes back to be edited, once,
//! never sent again by this client.

use super::commands::{admin, answer, escape, form_fixture, run, typed};
use super::rewind::with_notes;
use super::steering::{injected, receipt, steer, took_the_thread};
use super::watching::watching;
use super::*;

const NOT_PUT_BACK: &str = "Your draft stayed; Up finds the refused message.";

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
    effects.retain(|effect| !matches!(effect, Effect::Poll { .. }));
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
fn a_message_with_files_comes_back_with_their_tokens() {
    // The server's copy does not have them.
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
    refuse(&mut chat, &with_notes("see"), at(20));
    assert_eq!(chat.composer.text(), "see @notes.md");
}

#[test]
fn a_message_comes_back_when_the_server_names_none() {
    let mut chat = ready();
    submit(&mut chat, "question", at(10));
    refuse(&mut chat, "", at(20));
    assert_eq!(chat.composer.text(), "question");
}

/// A turn for "delete the old backups" that ran a tool and then took in
/// `texts`, sent into it from here.
fn took_in_after_a_tool(texts: &[&str]) -> Chat {
    let mut chat = ready();
    submit(&mut chat, "delete the old backups", at(10));
    chat.turn(took_the_thread(), at(11));
    chat.turn(
        wire(
            json!({"type": "tool_call", "id": "t1", "name": "bash_execute",
            "args": {"command": "rm -r old"}, "thread_id": THREAD, "seq": 2}),
        ),
        at(12),
    );
    let mut prompts = Vec::new();
    let mut ids = Vec::new();
    for (index, text) in texts.iter().enumerate() {
        let id = steer(&mut chat, text, at(13));
        let prompt_id = format!("p{index}");
        chat.stream(id, TurnUpdate::Sent, at(14));
        chat.stream(id, receipt(&prompt_id), at(15));
        prompts.push(json!({"prompt_id": prompt_id, "text": text, "source": "user"}));
        ids.push(id);
    }
    chat.turn(
        wire(
            json!({"type": "tool_result", "id": "t1", "name": "bash_execute", "result": "done",
            "thread_id": THREAD, "seq": 3}),
        ),
        at(16),
    );
    chat.turn(
        wire(json!({"type": "prompt_injected",
            "prompt_ids": prompts.iter().map(|prompt| &prompt["prompt_id"]).collect::<Vec<_>>(),
            "prompts": prompts, "thread_id": THREAD, "seq": 4})),
        at(17),
    );
    for id in ids {
        chat.stream(id, ended(Delivery::Answered), at(18));
    }
    chat
}

#[test]
fn a_refused_message_sent_into_a_turn_comes_back_itself_never_the_turns_first() {
    let mut chat = took_in_after_a_tool(&["a delicate question"]);
    refuse(&mut chat, "a delicate question", at(20));
    assert_eq!(
        user_messages(&chat),
        ["delete the old backups"],
        "its tool ran: it stays"
    );
    assert_eq!(chat.composer.text(), "a delicate question");
    // One Enter sends that, and nothing whose tools already ran.
    let effects = chat.key(Key::plain(KeyCode::Enter), at(30));
    let sent: Vec<&str> = sends(&effects)
        .iter()
        .map(|request| request.message.as_str())
        .collect();
    assert_eq!(sent, ["a delicate question"]);
}

#[test]
fn messages_refused_together_come_back_in_order_each_in_its_own_paragraph() {
    let mut chat = took_in_after_a_tool(&["one and more", "two"]);
    refuse(&mut chat, "one and more\n\ntwo", at(20));
    assert_eq!(chat.composer.text(), "one and more\n\ntwo");

    let mut chat = took_in_after_a_tool(&["one", "two"]);
    typed(&mut chat, "meanwhile", at(19));
    let effects = refuse(&mut chat, "one\n\ntwo", at(20));
    assert_eq!(
        notice_text(&chat, at(21)),
        "Your draft stayed; Up finds the refused messages."
    );
    assert_eq!(
        remembered(&effects),
        Vec::<&Effect>::new(),
        "both are there"
    );
    assert_eq!(up(&mut chat, 1, at(30)), "two");
    assert_eq!(up(&mut chat, 1, at(31)), "one");
}

/// A session on a thread whose last message, with a document, never got a
/// reply, and this client's next one in flight.
fn after_an_unanswered_message() -> Chat {
    let mut chat = chat();
    chat.connected(
        connection(Some(Opened {
            history: json!([{"role": "user", "content": with_notes("read it"), "message_id": "m1",
                "attachments": [{"name": "notes.md", "type": "document"}]}]),
            ..opened("A title")
        })),
        at(0),
    );
    submit(&mut chat, "and this", at(10));
    chat
}

#[test]
fn a_message_refused_with_one_before_it_comes_back_without_the_servers_notes() {
    let prompt = format!("{}\n\nand this", with_notes("read it"));
    let mut chat = after_an_unanswered_message();
    refuse(&mut chat, &prompt, at(20));
    assert_eq!(chat.composer.text(), "read it\n\nand this");

    // Not put back, the one this session never sent is added for Up.
    let mut chat = after_an_unanswered_message();
    typed(&mut chat, "meanwhile", at(15));
    let effects = refuse(&mut chat, &prompt, at(20));
    assert_eq!(
        remembered(&effects),
        [&Effect::Remember("read it".to_owned())]
    );
    assert_eq!(up(&mut chat, 1, at(30)), "read it");
    assert_eq!(up(&mut chat, 1, at(31)), "and this");
}

#[test]
fn an_input_refused_after_a_message_was_answered_brings_that_message_not_back() {
    // A background task's result, drawn as a notice, is what the provider
    // refused.
    let took_in = || {
        wire(
            json!({"type": "prompt_injected", "prompt_ids": ["p1"], "thread_id": THREAD, "seq": 4,
            "prompts": [{"prompt_id": "p1", "text": "ingest finished", "source": "background_task"}]}),
        )
    };
    let mut chat = ready();
    submit(&mut chat, "question", at(10));
    chat.turn(reply("An answer."), at(11));
    chat.turn(took_in(), at(12));
    refuse(&mut chat, "ingest finished", at(20));
    assert_eq!(chat.composer.text(), "", "answered already");

    // Nor one whose tool ran, though the refused text holds its words.
    let mut chat = ready();
    submit(&mut chat, "ingest", at(10));
    chat.turn(
        wire(
            json!({"type": "tool_call", "id": "t1", "name": "bash_execute", "args": {},
            "thread_id": THREAD, "seq": 2}),
        ),
        at(11),
    );
    chat.turn(took_in(), at(12));
    refuse(&mut chat, "ingest finished", at(20));
    assert_eq!(chat.composer.text(), "");
}

#[test]
fn a_message_sent_into_a_turn_started_elsewhere_comes_back_and_no_one_elses() {
    // Whether the turn is a scheduled one's or another client's.
    for autonomous in [false, true] {
        let rewound = |prompt: &str| {
            wire(
                json!({"type": "turn_rewound", "autonomous": autonomous, "prompt": prompt,
                "content": "The turn was declined.", "thread_id": THREAD}),
            )
        };
        let (mut chat, stream) = watching();
        chat.watched_update(stream, reply("working"), at(10));
        let id = steer(&mut chat, "a delicate question", at(13));
        chat.stream(id, TurnUpdate::Sent, at(14));
        chat.stream(id, receipt("p1"), at(15));
        chat.watched_update(stream, injected("p1", "a delicate question"), at(17));
        chat.stream(id, ended(Delivery::Answered), at(18));
        let effects = chat.watched_update(stream, rewound("a delicate question"), at(20));
        assert_eq!(chat.composer.text(), "a delicate question");
        assert!(sends(&effects).is_empty());

        // Another client's is not this one's to send.
        let (mut chat, stream) = watching();
        chat.watched_update(stream, reply("working"), at(10));
        chat.watched_update(stream, injected("p9", "theirs"), at(17));
        chat.watched_update(stream, rewound("theirs"), at(20));
        assert_eq!(chat.composer.text(), "");
    }
}

#[test]
fn a_message_that_became_a_turn_of_its_own_and_was_refused_comes_back_once() {
    let mut chat = ready();
    submit(&mut chat, "first", at(0));
    chat.turn(took_the_thread(), at(1));
    let id = steer(&mut chat, "second", at(2));
    chat.stream(id, TurnUpdate::Sent, at(3));
    for update in [
        took_the_thread(),
        rewound("second"),
        rewound("second"),
        done(),
    ] {
        chat.stream(id, update, at(4));
    }
    assert_eq!(chat.composer.text(), "", "the first turn is on screen");
    complete_turn(&mut chat, at(10));
    assert_eq!(user_messages(&chat), ["first"]);
    assert_eq!(chat.composer.text(), "second");
}

#[test]
fn a_refused_message_that_may_hold_a_secret_goes_below_the_draft_and_in_no_history() {
    let line = "what is wrong with this?\n/providr key set openai sk-live-123456";
    let send = || {
        let mut chat = admin();
        chat.composer.load(line);
        let effects = chat.submit(line, at(10));
        assert_eq!(sends(&effects).len(), 1, "sent as a message");
        (chat, effects)
    };
    let (mut chat, mut effects) = send();
    typed(&mut chat, "meanwhile", at(15));
    effects.extend(refuse(&mut chat, line, at(20)));
    assert_eq!(remembered(&effects), Vec::<&Effect>::new());
    assert_eq!(chat.composer.text(), format!("meanwhile\n---\n{line}"));
    assert_eq!(
        notice_text(&chat, at(21)),
        "The refused message is back in the composer."
    );
    chat.key(Key::ctrl('u'), at(30));
    assert!(!up(&mut chat, 9, at(31)).contains("sk-live"), "not for Up");

    // With no draft it goes where any other does.
    let (mut chat, _) = send();
    assert_eq!(refuse(&mut chat, line, at(20)), vec![]);
    assert_eq!(chat.composer.text(), line);
}

#[test]
fn a_draft_under_a_history_walk_or_a_search_is_a_draft() {
    let over: [(&str, Vec<Key>); 3] = [
        ("a walk", vec![Key::plain(KeyCode::PageUp)]),
        (
            "a walk whose entry was cleared",
            vec![Key::plain(KeyCode::PageUp), Key::ctrl('u')],
        ),
        ("a search", vec![Key::ctrl('r'), Key::char('d')]),
    ];
    for (what, keys) in over {
        let mut chat = ready();
        submit(&mut chat, "a delicate question", at(1));
        typed(&mut chat, "typed by hand", at(10));
        for key in keys {
            chat.key(key, at(20));
        }
        let shown = chat.composer.text().to_owned();
        refuse(&mut chat, "a delicate question", at(22));
        assert_eq!(chat.composer.text(), shown, "{what} goes on");
        assert_eq!(notice_text(&chat, at(23)), NOT_PUT_BACK, "{what}");
        chat.key(Key::ctrl('g'), at(24));
        chat.key(Key::alt('>'), at(25));
        assert_eq!(chat.composer.text(), "typed by hand", "after {what}");
    }
}

#[test]
fn nothing_typed_as_the_refusal_arrives_is_glued_to_the_message() {
    // Keys held to see whether they are a paste: a draft not shown yet.
    let mut chat = ready();
    submit(&mut chat, "a delicate question", at(10));
    chat.bursts = PasteBursts::new(true);
    typed(&mut chat, "ok", at(20));
    assert_eq!(chat.composer.text(), "", "held");
    chat.turn(rewound("a delicate question"), at(21));
    chat.tick(at(1000));
    assert_eq!(chat.composer.text(), "ok");
    assert_eq!(notice_text(&chat, at(1001)), NOT_PUT_BACK);

    // A search with nothing typed into it yet, over an empty draft.
    let mut chat = ready();
    submit(&mut chat, "a delicate question", at(10));
    chat.key(Key::ctrl('r'), at(20));
    chat.turn(rewound("a delicate question"), at(21));
    assert_eq!(notice_text(&chat, at(22)), NOT_PUT_BACK);
    typed(&mut chat, "xyz", at(23));
    chat.key(Key::ctrl('g'), at(24));
    assert_eq!(chat.composer.text(), "");
}

/// Ctrl+X Ctrl+E on `draft`, then `meanwhile`, then the editor's return
/// with `edited`, long after.
fn edited_while(
    chat: &mut Chat,
    draft: &str,
    meanwhile: impl FnOnce(&mut Chat),
    edited: Result<&str, &str>,
) {
    typed(chat, draft, at(100));
    chat.key(Key::ctrl('x'), at(101));
    assert_eq!(
        chat.key(Key::ctrl('e'), at(101)),
        vec![Effect::OpenEditor(draft.to_owned())]
    );
    meanwhile(chat);
    let edited = edited.map(str::to_owned).map_err(str::to_owned);
    chat.edited(edited, at(60_000));
}

#[test]
fn a_message_refused_while_the_editor_has_the_draft_goes_below_the_edited_text() {
    for (edited, after) in [
        (Ok(""), "a delicate question"),
        (
            Ok("written meanwhile\n"),
            "written meanwhile\n---\na delicate question",
        ),
        (Err("it crashed"), "a delicate question"),
    ] {
        let mut chat = ready();
        submit(&mut chat, "a delicate question", at(10));
        let refused = |chat: &mut Chat| {
            refuse(chat, "a delicate question", at(200));
        };
        edited_while(&mut chat, "", refused, edited);
        assert_eq!(chat.composer.text(), after);
    }
}

#[test]
fn what_a_stop_hands_back_while_the_editor_has_the_draft_goes_below_the_edited_text() {
    let mut chat = ready();
    submit(&mut chat, "first", at(10));
    submit(&mut chat, "waiting", at(11));
    let failed = |chat: &mut Chat| {
        chat.turn(cancelled(), at(200));
        chat.turn(ended(Delivery::Answered), at(201));
    };
    edited_while(&mut chat, "draft", failed, Ok("draft, longer"));
    assert_eq!(chat.composer.text(), "draft, longer\n---\nwaiting");
}

#[test]
fn what_was_said_while_the_editor_had_the_terminal_is_said_when_it_is_back() {
    let mut chat = ready();
    submit(&mut chat, "a delicate question", at(10));
    let two_things = |chat: &mut Chat| {
        refuse(chat, "a delicate question", at(200));
        chat.warn("Something else.", at(300));
        // Told twice, said once.
        chat.warn("Something else.", at(400));
    };
    edited_while(&mut chat, "draft", two_things, Ok("draft, longer"));
    assert_eq!(chat.composer.text(), "draft, longer");
    let mut said = Vec::new();
    let mut now = at(60_000);
    // The bar's own reading again falls due meanwhile, once.
    chat.tick(now);
    while let Some(notice) = chat.notice(now) {
        said.push(notice.text);
        now = chat.deadline(now).expect("it ends");
        chat.tick(now);
    }
    assert_eq!(said, [NOT_PUT_BACK, "Something else."]);
    assert_eq!(now, at(60_000) + 2 * NOTICE_TTL, "each for its full time");
}

#[test]
fn only_the_newest_notices_are_said_after_a_long_absence_and_the_editors_failure_first() {
    let mut chat = ready();
    let many = |chat: &mut Chat| {
        for index in 0..20 {
            chat.warn(&format!("notice {index}"), at(200));
        }
    };
    edited_while(&mut chat, "draft", many, Err("it crashed"));
    let mut said = Vec::new();
    let mut now = at(60_000);
    while let Some(notice) = chat.notice(now) {
        said.push(notice.text);
        now += NOTICE_TTL;
        chat.tick(now);
    }
    assert_eq!(
        said,
        [
            "it crashed",
            "notice 15",
            "notice 16",
            "notice 17",
            "notice 18",
            "notice 19"
        ]
    );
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
