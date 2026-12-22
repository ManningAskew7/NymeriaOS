//! `/retry` and `/undo` in the session (behaviors R1 to R3, D124, D125):
//! what is refused and when, the history read before anything changes, the
//! rewind by message id, the exchange the state drops, and what is sent
//! again. Above all, that nothing but the exchange named is ever taken
//! back. The server's answers are given by hand.

use std::path::PathBuf;

use nym_core::command::Owned;
use nym_core::state::CommandLevel;
use nym_protocol::{Error, Rejection};

use super::commands::{escape, exchanges, run};
use super::watching::{answer_look, drawn_stream, live, scheduled, status, task_started};
use super::*;

const NOTES: &str = "/work/notes.md";
/// The id the history gives `hello`.
const HELLO: &str = "m-hello";

/// The history reads among `effects`, by thread.
fn reads(effects: &[Effect]) -> Vec<&str> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::ReadHistory { thread_id } => Some(thread_id.as_str()),
            _ => None,
        })
        .collect()
}

/// The rewinds among `effects`: thread and message.
fn rewinds(effects: &[Effect]) -> Vec<(&str, &str)> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Rewind {
                thread_id,
                message_id,
            } => Some((thread_id.as_str(), message_id.as_str())),
            _ => None,
        })
        .collect()
}

fn removed(effects: &[Effect]) -> Vec<std::ops::Range<usize>> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Removed(range) => Some(range.clone()),
            _ => None,
        })
        .collect()
}

/// What the message's own stream says when its turn takes the thread.
fn started() -> TurnUpdate {
    TurnUpdate::Started(
        event::parse(
            &json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": THREAD}).to_string(),
            Some(THREAD),
        )
        .expect("an event"),
    )
}

/// The message in flight takes the thread and is answered.
fn run_turn(chat: &mut Chat, now: Duration) {
    assert_eq!(chat.turn(started(), now), vec![]);
    complete_turn(chat, now);
}

/// A session whose one exchange, `hello`, ran and is finished.
pub(super) fn answered() -> Chat {
    let mut chat = ready();
    submit(&mut chat, "hello", at(10));
    run_turn(&mut chat, at(11));
    chat
}

/// A session whose one exchange sent `see @notes.md` from here.
fn answered_with_a_file() -> Chat {
    let mut chat = ready();
    submit(&mut chat, "see @notes.md", at(10));
    chat.checked(
        chat.check_ticket,
        Ok(Checked {
            message: "see".to_owned(),
            files: vec![PathBuf::from(NOTES)],
            ..Checked::default()
        }),
        at(10),
    );
    run_turn(&mut chat, at(11));
    chat
}

fn user(text: &str, message_id: &str) -> Value {
    json!({"role": "user", "content": text, "message_id": message_id})
}

fn reply_entry(text: &str) -> Value {
    json!({"role": "assistant", "content": text})
}

/// The thread's history as the server keeps it after `hello` and its reply.
pub(super) fn hello_history() -> Value {
    json!([
        user("earlier", "m-earlier"),
        reply_entry("yes"),
        user("hello", HELLO),
        reply_entry("ok")
    ])
}

/// The server's notes on a message with a document, as it stores them.
pub(super) fn with_notes(text: &str) -> String {
    format!(
        "The user attached 1 file in your sandbox under /w/threads/t/attachments. Use file_read \
         for extracted text and bash_execute for binary inspection.\n- notes.md (1 KB) at \
         /w/threads/t/attachments/notes.md\n\n{text}"
    )
}

fn last_answer(chat: &Chat) -> (String, String, CommandLevel) {
    let exchange = exchanges(chat).last().copied().expect("an answer").clone();
    (exchange.line, exchange.output, exchange.level)
}

/// `/undo --yes` (or `/retry`) up to the history read: the read asked for,
/// and nothing rewound or sent yet.
fn read_for(chat: &mut Chat, line: &str, now: Duration) {
    let effects = run(chat, line, now);
    assert_eq!(reads(&effects), [THREAD], "{effects:?}");
    assert!(rewinds(&effects).is_empty() && sends(&effects).is_empty());
}

// ----- the exchange named, and no other --------------------------------------

#[test]
fn a_message_the_server_never_took_is_never_taken_back() {
    // `hello` is on the server; `second` never reached it (a file gone at
    // send, a 413, a dropped connection), yet its exchange stays drawn.
    // Asking the server to take "the last exchange" back would remove
    // `hello`.
    for line in ["/retry", "/undo --yes", "/undo"] {
        let mut chat = answered();
        submit(&mut chat, "second", at(20));
        chat.turn(ended(Delivery::NotSent), at(21));
        assert_eq!(chat.composer.text(), "second", "handed back");
        chat.composer.load("");
        let effects = run(&mut chat, line, at(22));
        assert!(
            reads(&effects).is_empty()
                && rewinds(&effects).is_empty()
                && sends(&effects).is_empty(),
            "{line}: {effects:?}"
        );
        assert!(chat.form().is_none(), "{line}: nothing to ask");
        assert_eq!(
            last_answer(&chat).1,
            "Nothing was removed: the last message was never sent. It went back to the composer \
             when it failed.",
            "{line}"
        );
        assert_eq!(user_messages(&chat), ["hello", "second"], "{line}");
    }
}

#[test]
fn a_message_refused_with_its_images_is_never_taken_back() {
    // A busy thread refuses images (they cannot be queued): the message
    // never ran, though an answer began.
    let mut chat = answered();
    submit(&mut chat, "look", at(20));
    let refused = wire(
        json!({"type": "error", "code": "queue_image_attachments_unsupported",
        "content": "Images cannot be queued.", "thread_id": THREAD}),
    );
    chat.turn(refused, at(21));
    chat.turn(ended(Delivery::Answered), at(22));
    chat.composer.load("");
    let effects = run(&mut chat, "/undo --yes", at(23));
    assert!(reads(&effects).is_empty() && rewinds(&effects).is_empty());
    assert!(
        last_answer(&chat)
            .1
            .starts_with("Nothing was removed: the last message was never sent")
    );
}

#[test]
fn a_message_no_turn_of_its_own_ran_here_is_not_taken_back() {
    // No answer came (the server may or may not have it), or it waited
    // behind another turn and came back: either way no turn of its own
    // showed, so the thread may not hold it.
    let unanswered = |chat: &mut Chat| {
        chat.turn(ended(Delivery::Unanswered), at(21));
    };
    let queued_then_taken_back = |chat: &mut Chat| {
        chat.turn(
            wire(
                json!({"type": "prompt_queued", "prompt_id": "p-1", "queue_thread_id": THREAD,
                "position": 1, "thread_id": THREAD}),
            ),
            at(21),
        );
        chat.turn(
            wire(
                json!({"type": "error", "code": "withdrawn", "content": "Withdrawn.",
                "thread_id": THREAD}),
            ),
            at(22),
        );
        chat.turn(ended(Delivery::Answered), at(23));
    };
    for (how, end) in [
        ("unanswered", &unanswered as &dyn Fn(&mut Chat)),
        ("queued, taken back", &queued_then_taken_back),
    ] {
        let mut chat = answered();
        submit(&mut chat, "second", at(20));
        end(&mut chat);
        chat.composer.load("");
        let effects = run(&mut chat, "/retry", at(30));
        assert!(
            reads(&effects).is_empty()
                && rewinds(&effects).is_empty()
                && sends(&effects).is_empty(),
            "{how}: {effects:?}"
        );
        assert!(
            last_answer(&chat)
                .1
                .starts_with("Nothing was removed: the last message may not be in the thread"),
            "{how}: {}",
            last_answer(&chat).1
        );
    }
}

#[test]
fn a_message_that_ran_on_another_thread_is_not_taken_back_here() {
    // A leading mention sent it on: this thread never held it.
    let mut chat = ready();
    submit(&mut chat, "@notes look again", at(10));
    // The disk says `@notes` names no file.
    chat.checked(chat.check_ticket, Ok(Checked::default()), at(10));
    // The server says where it went before the turn there streams back.
    chat.turn(
        wire(
            json!({"type": "dispatched", "thread_id": THREAD, "target_thread_id": "t-notes",
            "title": "Notes", "matched_ref": "notes"}),
        ),
        at(11),
    );
    chat.turn(started(), at(11));
    chat.turn(reply("done there"), at(11));
    chat.turn(
        wire(json!({"type": "done", "thread_id": THREAD, "model": "m",
            "dispatched_to": {"thread_id": "t-notes", "title": "Notes"}})),
        at(12),
    );
    chat.turn(ended(Delivery::Answered), at(12));
    let effects = run(&mut chat, "/undo --yes", at(20));
    assert!(reads(&effects).is_empty() && rewinds(&effects).is_empty());
    assert_eq!(
        last_answer(&chat).1,
        "Nothing was removed: the last message ran on thread Notes, not on this one."
    );
}

#[test]
fn a_turn_that_ran_after_the_last_message_stops_the_rewind() {
    // Whatever the client drew of it: a hidden wakeup (a scheduled task, a
    // delivered result), another device's message, a compaction, a tool's
    // notice. A rewind to `hello` would take that with it.
    let after = [
        json!({"role": "user", "hidden": true, "content": "", "message_id": "wake-1"}),
        user("from the phone", "m-phone"),
        json!({"role": "user", "content": "deliver it", "message_id": "m-auto",
            "autonomous_source": "completion"}),
        json!({"role": "system", "kind": "compaction_notice", "content": "Context compacted"}),
        json!({"role": "system", "kind": "tool_expiry_notice", "content": "[System: ...]"}),
    ];
    for entry in after {
        for line in ["/retry", "/undo --yes", "/undo"] {
            let mut chat = answered();
            // The client heard of a background turn, or of nothing at all.
            feed(
                &mut chat,
                feed_event(json!({"type": "task_started", "thread_id": THREAD,
                "task_id": "task-1", "prompt": "deliver", "source": "completion"})),
            );
            read_for(&mut chat, line, at(20));
            let mut history = hello_history();
            history
                .as_array_mut()
                .expect("a list")
                .extend([entry.clone(), reply_entry("something else")]);
            let effects = chat.history_read(Ok(history), at(21));
            assert!(
                rewinds(&effects).is_empty() && sends(&effects).is_empty(),
                "{entry} {line}: {effects:?}"
            );
            assert!(chat.form().is_none(), "{entry} {line}: no question");
            assert_eq!(
                last_answer(&chat),
                (
                    line.to_owned(),
                    "Nothing was removed: something ran in the thread after that message. /thread \
                     switch thread-1 opens the thread again and shows it."
                        .to_owned(),
                    CommandLevel::Error
                ),
                "{entry} {line}"
            );
            assert_eq!(user_messages(&chat), ["hello"]);
            // Nothing is out any more: a message goes at once.
            chat.composer.load("");
            assert_eq!(sends(&submit(&mut chat, "next", at(22))).len(), 1);
        }
    }
}

#[test]
fn a_thread_that_ends_with_a_different_message_is_not_rewound() {
    // The texts differ, or the files do, or the thread has no user message
    // the client can name.
    let cases = [
        json!([user("hello again", "m-x"), reply_entry("ok")]),
        json!([user("oh hello", "m-x"), reply_entry("ok")]),
        json!([{"role": "user", "content": "hello",
            "attachments": [{"name": "a.png", "type": "image"}], "message_id": "m-x"}]),
        json!([{"role": "user", "content": "hello"}, reply_entry("ok")]),
        json!([reply_entry("only a reply")]),
        json!({"messages": "not a list"}),
    ];
    for history in cases {
        let mut chat = answered();
        read_for(&mut chat, "/undo --yes", at(20));
        let effects = chat.history_read(Ok(history.clone()), at(21));
        assert!(rewinds(&effects).is_empty(), "{history}: {effects:?}");
        assert!(
            last_answer(&chat)
                .1
                .starts_with("Nothing was removed: something ran in the thread"),
            "{history}"
        );
    }
}

#[test]
fn a_history_that_cannot_be_read_rewinds_nothing() {
    let mut chat = answered();
    read_for(&mut chat, "/retry", at(20));
    let effects = chat.history_read(Err("connection refused".to_owned()), at(21));
    assert!(rewinds(&effects).is_empty() && sends(&effects).is_empty());
    assert_eq!(
        last_answer(&chat).1,
        "Nothing was removed: the thread could not be read (connection refused)."
    );
    assert!(chat.notice(at(22)).is_none(), "nothing running");
}

// ----- R1, R2: /retry ---------------------------------------------------------

#[test]
fn retry_reads_the_thread_then_rewinds_to_its_message_and_sends_it_again() {
    let mut chat = answered();
    let exchange = chat.session.last_exchange().expect("an exchange");
    read_for(&mut chat, "/retry", at(20));
    assert_eq!(user_messages(&chat), ["hello"], "nothing changed yet");
    assert_eq!(notice_text(&chat, at(21)), "Running /retry...");

    let effects = chat.history_read(Ok(hello_history()), at(22));
    assert_eq!(
        rewinds(&effects),
        [(THREAD, HELLO)],
        "by its id, not a count"
    );
    assert!(
        sends(&effects).is_empty(),
        "nothing is sent before the rewind holds"
    );
    assert_eq!(notice_text(&chat, at(23)), "Running /retry...");

    let effects = chat.rewound(Ok(2), at(30));
    assert_eq!(removed(&effects), [exchange]);
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert_eq!(
        (sent[0].message.as_str(), sent[0].thread_id.as_str()),
        ("hello", THREAD)
    );
    assert_eq!(
        user_messages(&chat),
        ["hello"],
        "the old one gone, the new one echoed"
    );
    assert_eq!(
        last_answer(&chat),
        (
            "/retry".to_owned(),
            "Removed the last exchange from the thread (2 messages); sending its message again."
                .to_owned(),
            CommandLevel::Info
        )
    );
}

#[test]
fn retry_sends_its_files_again_from_their_paths_checked_before_the_rewind() {
    // R1, D124.
    let mut chat = answered_with_a_file();
    let effects = run(&mut chat, "/retry", at(20));
    assert_eq!(
        effects,
        [Effect::Check {
            ticket: chat.check_ticket,
            check: Check::Files(vec![PathBuf::from(NOTES)])
        }],
        "the disk first: nothing read or rewound yet"
    );
    assert_eq!(chat.composer.text(), "/retry");
    let effects = chat.checked(
        chat.check_ticket,
        Ok(Checked {
            message: String::new(),
            files: vec![PathBuf::from(NOTES)],
            ..Checked::default()
        }),
        at(21),
    );
    assert_eq!(reads(&effects), [THREAD]);
    assert_eq!(chat.composer.text(), "", "taken once checked");
    // The server keeps the text under its notes on the file.
    let history = json!([{"role": "user", "content": with_notes("see"), "message_id": "m-see",
        "attachments": [{"name": "notes.md", "type": "document"}]}, reply_entry("ok")]);
    let effects = chat.history_read(Ok(history), at(22));
    assert_eq!(rewinds(&effects), [(THREAD, "m-see")]);
    let effects = chat.rewound(Ok(2), at(30));
    let sent = sends(&effects);
    assert_eq!(
        (sent[0].message.as_str(), sent[0].files.as_slice()),
        ("see", [PathBuf::from(NOTES)].as_slice())
    );
    // Unsent after all, it comes back as the line that sends its file.
    chat.turn(ended(Delivery::NotSent), at(31));
    assert_eq!(chat.composer.text(), "see @notes.md");
}

#[test]
fn a_retry_whose_file_is_gone_stops_before_anything_is_read_or_rewound() {
    let mut chat = answered_with_a_file();
    run(&mut chat, "/retry", at(20));
    let effects = chat.checked(
        chat.check_ticket,
        Err(format!("Attachment not found: {NOTES}")),
        at(21),
    );
    assert_eq!(effects, []);
    assert_eq!(chat.composer.text(), "/retry", "the line stays");
    assert_eq!(
        notice_text(&chat, at(22)),
        format!("Attachment not found: {NOTES}. Nothing was removed.")
    );
    assert_eq!(
        chat.notice(at(22)).map(|notice| notice.level),
        Some(NoticeLevel::Warning)
    );
    assert_eq!(user_messages(&chat), ["see"]);
    // Nothing is out: it can be asked again.
    assert_eq!(checks_of(&run(&mut chat, "/retry", at(23))), 1);
}

fn checks_of(effects: &[Effect]) -> usize {
    effects
        .iter()
        .filter(|effect| matches!(effect, Effect::Check { .. }))
        .count()
}

#[test]
fn retry_with_a_new_prompt_sends_it_exactly_as_typed() {
    // R2: the words after the command, spacing kept.
    let mut chat = answered();
    read_for(&mut chat, "/retry  say it   twice ", at(20));
    let effects = chat.history_read(Ok(hello_history()), at(21));
    assert_eq!(rewinds(&effects), [(THREAD, HELLO)]);
    let effects = chat.rewound(Ok(2), at(30));
    assert_eq!(sends(&effects)[0].message, "say it   twice");
    assert!(
        last_answer(&chat)
            .1
            .ends_with("sending the new prompt in its place.")
    );
    // A new prompt naming a file is a typed message: its file goes too.
    run_turn(&mut chat, at(31));
    let effects = run(&mut chat, "/retry look at @notes.md", at(40));
    assert_eq!(
        effects,
        [Effect::Check {
            ticket: chat.check_ticket,
            check: Check::Line("look at @notes.md".to_owned())
        }]
    );
    let effects = chat.checked(
        chat.check_ticket,
        Ok(Checked {
            message: "look at".to_owned(),
            files: vec![PathBuf::from(NOTES)],
            ..Checked::default()
        }),
        at(41),
    );
    assert_eq!(reads(&effects), [THREAD]);
    let history = json!([user("say it   twice", "m-2"), reply_entry("ok")]);
    let effects = chat.history_read(Ok(history), at(42));
    assert_eq!(rewinds(&effects), [(THREAD, "m-2")]);
    let effects = chat.rewound(Ok(2), at(43));
    assert_eq!(sends(&effects)[0].message, "look at");
    assert_eq!(sends(&effects)[0].files, [PathBuf::from(NOTES)]);
}

#[test]
fn retry_without_an_exchange_or_a_thread_says_there_is_nothing_to_send_again() {
    // R2.
    let mut chat = ready();
    let effects = run(&mut chat, "/retry", at(1));
    assert!(reads(&effects).is_empty());
    assert_eq!(last_answer(&chat).1, "There is no message to send again.");
    let mut chat = super::chat();
    chat.connected(connection(None), at(0));
    run(&mut chat, "/retry", at(1));
    assert_eq!(
        last_answer(&chat).1,
        "This thread has no messages yet. Send one first."
    );
}

#[test]
fn retry_and_undo_wait_while_a_turn_runs_messages_wait_or_files_are_checked() {
    // R2: refused with a clear line, nothing read or sent, the line kept.
    let mut chat = answered();
    submit(&mut chat, "busy now", at(20));
    for line in ["/retry", "/undo --yes"] {
        let effects = run(&mut chat, line, at(21));
        assert!(reads(&effects).is_empty() && sends(&effects).is_empty());
        assert_eq!(chat.composer.text(), line);
        let name = line.split_whitespace().next().unwrap_or_default();
        assert_eq!(
            notice_text(&chat, at(22)),
            format!("{name} has to wait: a turn is running.")
        );
    }
    let mut chat = answered();
    chat.composer.load("");
    // Held by a connection change, a message waits here.
    chat.linking = Some(super::super::link::running(Owned::Login, "/login"));
    submit(&mut chat, "waits", at(30));
    chat.linking = None;
    assert_eq!(queued(&chat), ["waits"]);
    run(&mut chat, "/retry", at(31));
    assert_eq!(
        notice_text(&chat, at(32)),
        "/retry has to wait: messages are waiting to be sent."
    );
    // A message's files on their way to being checked: its turn comes first.
    let mut chat = answered();
    submit(&mut chat, "see @notes.md", at(40));
    for line in ["/retry", "/undo --yes"] {
        chat.composer.load("");
        let effects = run(&mut chat, line, at(41));
        assert!(reads(&effects).is_empty(), "{line}: {effects:?}");
        let name = line.split_whitespace().next().unwrap_or_default();
        assert_eq!(
            notice_text(&chat, at(42)),
            format!("{name} has to wait: files are being checked.")
        );
    }
}

#[test]
fn a_retry_of_a_message_whose_files_this_session_did_not_send_is_refused() {
    let history = json!([{"role": "user", "content": "see", "message_id": "m-see",
        "attachments": [{"name": "notes.md", "mime_type": "text/markdown"}]},
        reply_entry("ok")]);
    let mut opened = opened("A title");
    opened.history = history;
    let mut chat = super::chat();
    chat.connected(connection(Some(opened)), at(0));
    let effects = run(&mut chat, "/retry", at(3));
    assert!(reads(&effects).is_empty() && checks_of(&effects) == 0);
    assert!(
        last_answer(&chat)
            .1
            .starts_with("The last message carried files this session did not send"),
        "{}",
        last_answer(&chat).1
    );
}

// ----- R3: /undo ----------------------------------------------------------------

#[test]
fn undo_asks_quoting_the_message_the_history_named_then_reads_again_and_rewinds() {
    let mut chat = answered();
    let exchange = chat.session.last_exchange().expect("an exchange");
    read_for(&mut chat, "/undo", at(20));
    assert!(
        chat.form().is_none(),
        "the history first: the question quotes it"
    );
    let effects = chat.history_read(Ok(hello_history()), at(21));
    assert!(rewinds(&effects).is_empty(), "it asks first");
    let form = chat.form_view().expect("the question");
    assert_eq!(form.title, "Undo the last exchange");
    let nym_render::form_panel::FormBody::Action { description } = &form.body else {
        panic!("an action step: {:?}", form.body);
    };
    assert_eq!(description, "Remove \"hello\" and its reply?");
    assert!(chat.notice(at(22)).is_none(), "nothing runs while it asks");

    // Answered: the thread must still end with that message.
    let effects = chat.key(Key::plain(KeyCode::Enter), at(23));
    assert_eq!(reads(&effects), [THREAD]);
    assert!(rewinds(&effects).is_empty());
    assert!(chat.form().is_none());
    let effects = chat.history_read(Ok(hello_history()), at(24));
    assert_eq!(rewinds(&effects), [(THREAD, HELLO)]);
    assert_eq!(notice_text(&chat, at(25)), "Running /undo...");
    assert_eq!(
        user_messages(&chat),
        ["hello"],
        "nothing changed before the answer"
    );

    let effects = chat.rewound(Ok(2), at(30));
    assert_eq!(removed(&effects), [exchange]);
    assert!(sends(&effects).is_empty());
    assert_eq!(user_messages(&chat), Vec::<String>::new());
    assert_eq!(
        last_answer(&chat),
        (
            "/undo".to_owned(),
            "Removed the last exchange from the thread (2 messages). Its rows stay on screen; \
             /redraw prints the transcript without it."
                .to_owned(),
            CommandLevel::Success
        )
    );
}

#[test]
fn a_turn_that_ran_while_undo_asked_stops_the_rewind() {
    // A scheduled task runs while the question is open: the answer to the
    // question is not an answer about the task's exchange.
    let mut chat = answered();
    read_for(&mut chat, "/undo", at(20));
    chat.history_read(Ok(hello_history()), at(21));
    let effects = chat.key(Key::plain(KeyCode::Enter), at(22));
    assert_eq!(reads(&effects), [THREAD]);
    let mut history = hello_history();
    history.as_array_mut().expect("a list").extend([
        json!({"role": "user", "hidden": true, "content": "", "message_id": "wake-9"}),
        reply_entry("task done"),
    ]);
    let effects = chat.history_read(Ok(history), at(23));
    assert!(rewinds(&effects).is_empty(), "{effects:?}");
    assert!(
        last_answer(&chat)
            .1
            .starts_with("Nothing was removed: something ran in the thread")
    );
    // The thread ending with another message of the same text is not it
    // either: the user agreed to the one quoted.
    let mut chat = answered();
    read_for(&mut chat, "/undo", at(20));
    chat.history_read(Ok(hello_history()), at(21));
    chat.key(Key::plain(KeyCode::Enter), at(22));
    let mut history = hello_history();
    history
        .as_array_mut()
        .expect("a list")
        .extend([user("hello", "m-hello-2"), reply_entry("again")]);
    let effects = chat.history_read(Ok(history), at(23));
    assert!(rewinds(&effects).is_empty(), "{effects:?}");
}

#[test]
fn undos_question_quotes_a_short_head_of_a_long_message() {
    let long = "please summarise   the  meeting notes from yesterday and list every action item";
    let mut chat = ready();
    submit(&mut chat, long, at(10));
    run_turn(&mut chat, at(11));
    read_for(&mut chat, "/undo", at(20));
    let history = json!([user(long, "m-long"), reply_entry("ok")]);
    chat.history_read(Ok(history), at(21));
    let form = chat.form_view().expect("the question");
    let nym_render::form_panel::FormBody::Action { description } = &form.body else {
        panic!("an action step");
    };
    assert_eq!(
        description,
        "Remove \"please summarise the meeting notes fr...\" and its reply?"
    );
    assert!(nym_core::text::width(description) <= 70, "{description}");
}

#[test]
fn undo_with_yes_does_not_ask_and_other_words_are_a_usage_error() {
    for line in ["/undo --yes", "/undo -Y"] {
        let mut chat = answered();
        read_for(&mut chat, line, at(20));
        let effects = chat.history_read(Ok(hello_history()), at(21));
        assert_eq!(rewinds(&effects), [(THREAD, HELLO)], "{line}");
        assert!(chat.form().is_none());
    }
    let mut chat = answered();
    let effects = run(&mut chat, "/undo now", at(20));
    assert!(reads(&effects).is_empty());
    assert_eq!(last_answer(&chat).1, "Usage: /undo [--yes]");
    let mut chat = ready();
    run(&mut chat, "/undo --yes", at(1));
    assert_eq!(last_answer(&chat).1, "There is nothing to undo.");
}

#[test]
fn escape_on_the_question_removes_nothing() {
    let mut chat = answered();
    read_for(&mut chat, "/undo", at(20));
    chat.history_read(Ok(hello_history()), at(21));
    let effects = escape(&mut chat, at(22));
    assert!(reads(&effects).is_empty() && rewinds(&effects).is_empty());
    assert!(chat.form().is_none());
    assert_eq!(last_answer(&chat).1, "Nothing was removed.");
    assert_eq!(user_messages(&chat), ["hello"]);
}

#[test]
fn a_refused_rewind_says_the_servers_sentence_and_changes_nothing() {
    // R3: 409 while a turn holds the thread, 404 when the message is gone.
    for refusal in [
        "Thread is busy (held by 'telegram' for 12s). Stop the current turn before rewinding.",
        "Rewind target not found in thread state. It may have been removed by compaction; \
         refresh the conversation and try again.",
    ] {
        let mut chat = answered();
        let before = chat.session.transcript.len();
        read_for(&mut chat, "/retry", at(20));
        chat.history_read(Ok(hello_history()), at(21));
        let effects = chat.rewound(Err(refusal.to_owned()), at(22));
        assert!(removed(&effects).is_empty() && sends(&effects).is_empty());
        assert_eq!(
            last_answer(&chat),
            ("/retry".to_owned(), refusal.to_owned(), CommandLevel::Error)
        );
        assert_eq!(
            chat.session.transcript.len(),
            before + 1,
            "only the answer added"
        );
        assert_eq!(user_messages(&chat), ["hello"]);
        assert!(chat.notice(at(23)).is_none(), "nothing running");
    }
}

#[test]
fn a_rewind_that_removed_nothing_drops_nothing_and_sends_nothing() {
    for (line, said) in [
        (
            "/retry",
            "Nothing was removed: the backend had nothing to take back. Nothing was sent again.",
        ),
        (
            "/undo --yes",
            "Nothing was removed: the backend had nothing to take back.",
        ),
    ] {
        let mut chat = answered();
        let before = chat.session.transcript.len();
        read_for(&mut chat, line, at(20));
        chat.history_read(Ok(hello_history()), at(21));
        let effects = chat.rewound(Ok(0), at(22));
        assert!(
            removed(&effects).is_empty() && sends(&effects).is_empty(),
            "{line}: {effects:?}"
        );
        assert_eq!(
            last_answer(&chat),
            (line.to_owned(), said.to_owned(), CommandLevel::Warning)
        );
        assert_eq!(chat.session.transcript.len(), before + 1, "{line}");
    }
}

#[test]
fn while_the_thread_is_read_or_rewound_nothing_typed_starts_and_no_command_runs() {
    let mut chat = answered();
    read_for(&mut chat, "/undo --yes", at(20));
    chat.composer.load("");
    assert_eq!(submit(&mut chat, "too soon", at(21)), []);
    assert_eq!(chat.composer.text(), "too soon");
    assert_eq!(
        notice_text(&chat, at(22)),
        "Not sent yet: /undo is reading the thread."
    );
    chat.composer.load("");
    let effects = run(&mut chat, "/status", at(23));
    assert!(
        super::commands::executes(&effects).is_empty(),
        "the command waits"
    );
    chat.history_read(Ok(hello_history()), at(24));
    chat.composer.load("");
    assert_eq!(submit(&mut chat, "still too soon", at(25)), []);
    assert_eq!(
        notice_text(&chat, at(26)),
        "Not sent yet: the last exchange is being removed."
    );
    let effects = chat.rewound(Ok(2), at(30));
    assert_eq!(
        super::commands::lines_run(&effects),
        ["/status"],
        "then it runs"
    );
}

#[test]
fn a_message_sent_into_the_turn_is_taken_back_by_its_queued_input() {
    // A message the running turn picked up is a queued input on the server:
    // the last exchange drawn is that message and what followed it, and the
    // rewind names that input.
    let mut chat = ready();
    submit(&mut chat, "first", at(10));
    chat.turn(started(), at(11));
    chat.turn(reply("working"), at(11));
    let picked = wire(
        json!({"type": "prompt_injected", "prompt_ids": ["p-9"], "count": 1,
        "prompts": [{"prompt_id": "p-9", "text": "also this", "source": "user"}],
        "thread_id": THREAD}),
    );
    chat.turn(picked, at(12));
    complete_turn(&mut chat, at(13));
    assert_eq!(user_messages(&chat), ["first", "also this"]);
    read_for(&mut chat, "/undo --yes", at(20));
    let history = json!([user("first", "m-first"), reply_entry("working"),
        {"role": "system", "kind": "queued_batch", "queued_batch": {"id": "b", "total": 1,
            "inputs": [{"text": "also this", "source": "user", "prompt_id": "p-9",
                        "message_id": "m-also"}]}},
        reply_entry("ok")]);
    let effects = chat.history_read(Ok(history), at(21));
    assert_eq!(rewinds(&effects), [(THREAD, "m-also")]);
}

#[test]
fn a_failed_rewind_says_what_became_of_the_thread_first() {
    let failed = |error: &Error| rewind_failed("http://127.0.0.1:8000", error);
    let rejected = |status: u16, message: &str, code: Option<&str>| {
        Error::Rejected(Rejection {
            status,
            message: message.to_owned(),
            code: code.map(str::to_owned),
            retry_after: None,
        })
    };
    let gone = "Rewind target not found in thread state.";
    // Refused: nothing changed, and the backend's own sentence says why.
    assert_eq!(
        failed(&rejected(404, gone, None)),
        format!("Nothing was removed: {gone}")
    );
    // A refusal without a sentence of its own: its status.
    assert_eq!(
        failed(&rejected(422, "{\"x\": 1}", Some("bad"))),
        "Nothing was removed: HTTP 422."
    );
    assert_eq!(
        failed(&rejected(404, "  ", None)),
        "Nothing was removed: HTTP 404."
    );
    // Never reached the backend: nothing changed either, and no errno.
    assert_eq!(
        failed(&Error::Unreachable("connection refused".to_owned())),
        "Nothing was removed: nothing answers at http://127.0.0.1:8000 (connection refused)."
    );
    // Taken and then failed, or never answered: it may have been removed.
    assert_eq!(
        failed(&rejected(502, "<html>bad gateway</html>", None)),
        "Could not confirm the removal: HTTP 502."
    );
}

// ----- after a turn this client did not start --------------------------------

#[test]
fn after_another_devices_turn_retry_names_that_devices_message() {
    let mut chat = answered();
    let added = json!({"type": "message_added", "thread_id": THREAD, "task_id": "",
        "role": "user", "content": "from the phone"});
    let effects = feed(&mut chat, feed_event(added)).expect("a lookup");
    let effects = answer_look(
        &mut chat,
        &effects,
        status(live("turn-b", Some("m-phone"))),
        at(12),
    );
    let stream = drawn_stream(&effects, "turn-b");
    chat.watched_update(stream, reply("phone answer"), at(13));
    chat.watched_update(stream, done(), at(14));
    chat.watched_update(stream, ended(Delivery::Answered), at(15));
    read_for(&mut chat, "/retry", at(20));
    let mut history = hello_history();
    history.as_array_mut().expect("a list").extend([
        user("from the phone", "m-phone"),
        reply_entry("phone answer"),
    ]);
    let effects = chat.history_read(Ok(history), at(21));
    assert_eq!(
        rewinds(&effects),
        [(THREAD, "m-phone")],
        "the last exchange"
    );
}

#[test]
fn after_a_scheduled_tasks_turn_drawn_here_a_rewind_says_so_and_asks_nothing() {
    // Live check L2: what ran is on screen, so there is nothing to reopen
    // the thread for, and the server need not be asked.
    for line in ["/retry", "/undo --yes", "/undo"] {
        let mut chat = answered();
        let effects = feed(&mut chat, feed_event(task_started("todo-1"))).expect("a lookup");
        let effects = answer_look(
            &mut chat,
            &effects,
            status(scheduled("turn-a", "wake-1", "Water the plants")),
            at(12),
        );
        let stream = drawn_stream(&effects, "turn-a");
        chat.watched_update(stream, reply("watered"), at(13));
        chat.watched_update(stream, done(), at(14));
        chat.watched_update(stream, ended(Delivery::Answered), at(15));
        let effects = run(&mut chat, line, at(20));
        assert!(
            reads(&effects).is_empty()
                && rewinds(&effects).is_empty()
                && sends(&effects).is_empty(),
            "{line}: {effects:?}"
        );
        assert!(chat.form().is_none(), "{line}: no question");
        assert_eq!(
            last_answer(&chat),
            (
                line.to_owned(),
                "Nothing was removed: a background task ran after the last message.".to_owned(),
                CommandLevel::Error
            ),
            "{line}"
        );
    }
}
