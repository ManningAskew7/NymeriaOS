//! `/retry` and `/undo` in the session (behaviors R1 to R3, D124, D125):
//! what is refused and when, the rewind before anything changes, the
//! exchange the state drops, and what is sent again. The server's answers
//! are given by hand.

use std::path::PathBuf;

use nym_core::command::Owned;
use nym_core::state::{Attachment, CommandLevel};
use nym_protocol::{Error, Rejection};

use super::commands::{escape, exchanges, run};
use super::*;

const NOTES: &str = "/work/notes.md";

fn rewinds(effects: &[Effect]) -> Vec<&str> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Rewind { thread_id } => Some(thread_id.as_str()),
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

/// A session whose one exchange, `hello`, is finished.
fn answered() -> Chat {
    let mut chat = ready();
    submit(&mut chat, "hello", at(10));
    complete_turn(&mut chat, at(11));
    chat
}

/// A session whose one exchange sent `see @notes.md` from here.
fn answered_with_a_file() -> Chat {
    let mut chat = ready();
    submit(&mut chat, "see @notes.md", at(10));
    chat.checked(
        Ok(Checked {
            message: "see".to_owned(),
            files: vec![PathBuf::from(NOTES)],
        }),
        at(10),
    );
    complete_turn(&mut chat, at(11));
    chat
}

fn last_answer(chat: &Chat) -> (String, String, CommandLevel) {
    let exchange = exchanges(chat).last().copied().expect("an answer").clone();
    (exchange.line, exchange.output, exchange.level)
}

// ----- R1, R2: /retry -----------------------------------------------------

#[test]
fn retry_rewinds_first_then_drops_the_exchange_and_sends_the_message_again() {
    let mut chat = answered();
    let exchange = chat.session.last_exchange().expect("an exchange");
    let effects = run(&mut chat, "/retry", at(20));
    assert_eq!(rewinds(&effects), [THREAD]);
    assert!(
        sends(&effects).is_empty(),
        "nothing is sent before the rewind holds"
    );
    assert_eq!(user_messages(&chat), ["hello"], "nothing changed yet");
    assert_eq!(notice_text(&chat, at(21)), "Running /retry...");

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
        [Effect::Check(Check::Files(vec![PathBuf::from(NOTES)]))],
        "the disk first: nothing rewound yet"
    );
    assert_eq!(chat.composer.text(), "/retry");
    let effects = chat.checked(
        Ok(Checked {
            message: String::new(),
            files: vec![PathBuf::from(NOTES)],
        }),
        at(21),
    );
    assert_eq!(rewinds(&effects), [THREAD]);
    assert_eq!(chat.composer.text(), "", "taken once checked");
    let effects = chat.rewound(Ok(2), at(30));
    let sent = sends(&effects);
    assert_eq!(
        (sent[0].message.as_str(), sent[0].files.as_slice()),
        ("see", [PathBuf::from(NOTES)].as_slice())
    );
    // Unsent after all, it comes back as a line that sends its file.
    chat.turn(ended(Delivery::NotSent), at(31));
    assert_eq!(chat.composer.text(), format!("see @{NOTES}"));
}

#[test]
fn a_retry_whose_file_is_gone_stops_before_anything_is_rewound() {
    let mut chat = answered_with_a_file();
    run(&mut chat, "/retry", at(20));
    let effects = chat.checked(Err(format!("Attachment not found: {NOTES}")), at(21));
    assert_eq!(effects, []);
    assert_eq!(chat.composer.text(), "/retry", "the line stays");
    assert_eq!(
        notice_text(&chat, at(22)),
        format!("/retry stopped, nothing was removed: Attachment not found: {NOTES}")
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
        .filter(|effect| matches!(effect, Effect::Check(_)))
        .count()
}

#[test]
fn retry_with_a_new_prompt_sends_it_exactly_as_typed() {
    // R2: the words after the command, spacing kept.
    let mut chat = answered();
    let effects = run(&mut chat, "/retry  say it   twice ", at(20));
    assert_eq!(rewinds(&effects), [THREAD], "no file to check");
    let effects = chat.rewound(Ok(2), at(30));
    assert_eq!(sends(&effects)[0].message, "say it   twice");
    assert!(
        last_answer(&chat)
            .1
            .ends_with("sending the new prompt in its place.")
    );
    // A new prompt naming a file is a typed message: its file goes too.
    complete_turn(&mut chat, at(31));
    let effects = run(&mut chat, "/retry look at @notes.md", at(40));
    assert_eq!(
        effects,
        [Effect::Check(Check::Line("look at @notes.md".to_owned()))]
    );
    let effects = chat.checked(
        Ok(Checked {
            message: "look at".to_owned(),
            files: vec![PathBuf::from(NOTES)],
        }),
        at(41),
    );
    assert_eq!(rewinds(&effects), [THREAD]);
    let effects = chat.rewound(Ok(2), at(42));
    assert_eq!(sends(&effects)[0].message, "look at");
    assert_eq!(sends(&effects)[0].files, [PathBuf::from(NOTES)]);
}

#[test]
fn retry_without_an_exchange_or_a_thread_says_pythons_words() {
    // R2.
    let mut chat = ready();
    let effects = run(&mut chat, "/retry", at(1));
    assert!(rewinds(&effects).is_empty());
    assert_eq!(last_answer(&chat).1, "No user message found to retry.");
    let mut chat = super::chat();
    chat.connected(connection(None), at(0));
    run(&mut chat, "/retry", at(1));
    assert_eq!(last_answer(&chat).1, "No active thread is selected.");
}

#[test]
fn retry_and_undo_wait_while_a_turn_runs_or_messages_wait() {
    // R2: refused with a clear line, nothing sent, the line kept.
    let mut chat = answered();
    submit(&mut chat, "busy now", at(20));
    for line in ["/retry", "/undo --yes"] {
        let effects = run(&mut chat, line, at(21));
        assert!(rewinds(&effects).is_empty() && sends(&effects).is_empty());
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
}

#[test]
fn a_retry_of_a_message_whose_files_this_session_did_not_send_is_refused() {
    let mut chat = ready();
    chat.session.start_turn(
        "see",
        vec![Attachment {
            name: "notes.md".to_owned(),
            mime_type: "text/markdown".to_owned(),
            path: None,
        }],
        at(1),
    );
    chat.session.apply(&local_done(THREAD), at(2));
    let effects = run(&mut chat, "/retry", at(3));
    assert!(rewinds(&effects).is_empty() && checks_of(&effects) == 0);
    assert!(
        last_answer(&chat)
            .1
            .starts_with("The last message carried files this session did not send"),
        "{}",
        last_answer(&chat).1
    );
}

// ----- R3: /undo ----------------------------------------------------------

#[test]
fn undo_asks_first_then_rewinds_and_drops_the_exchange() {
    let mut chat = answered();
    let exchange = chat.session.last_exchange().expect("an exchange");
    let effects = run(&mut chat, "/undo", at(20));
    assert!(rewinds(&effects).is_empty(), "it asks first");
    let form = chat.form_view().expect("the question");
    assert_eq!(form.title, "Undo the last exchange");
    let nym_render::form_panel::FormBody::Action { description } = &form.body else {
        panic!("an action step: {:?}", form.body);
    };
    assert!(description.contains("\"hello\""), "{description}");

    let effects = chat.key(Key::plain(KeyCode::Enter), at(21));
    assert_eq!(rewinds(&effects), [THREAD]);
    assert!(chat.form().is_none());
    assert_eq!(notice_text(&chat, at(22)), "Running /undo...");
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
             /redraw draws the transcript without it."
                .to_owned(),
            CommandLevel::Success
        )
    );
}

#[test]
fn undo_with_yes_does_not_ask_and_other_words_are_a_usage_error() {
    for line in ["/undo --yes", "/undo -Y"] {
        let mut chat = answered();
        let effects = run(&mut chat, line, at(20));
        assert_eq!(rewinds(&effects), [THREAD], "{line}");
        assert!(chat.form().is_none());
    }
    let mut chat = answered();
    let effects = run(&mut chat, "/undo now", at(20));
    assert!(rewinds(&effects).is_empty());
    assert_eq!(last_answer(&chat).1, "Usage: /undo [--yes]");
    let mut chat = ready();
    run(&mut chat, "/undo --yes", at(1));
    assert_eq!(last_answer(&chat).1, "No exchange to undo.");
}

#[test]
fn escape_on_the_question_removes_nothing() {
    let mut chat = answered();
    run(&mut chat, "/undo", at(20));
    let effects = escape(&mut chat, at(21));
    assert!(rewinds(&effects).is_empty());
    assert!(chat.form().is_none());
    assert_eq!(last_answer(&chat).1, "Nothing was removed.");
    assert_eq!(user_messages(&chat), ["hello"]);
}

#[test]
fn a_refused_rewind_says_the_servers_sentence_and_changes_nothing() {
    // R3: 409 while a turn holds the thread, 404 when the exchange is gone.
    let mut chat = answered();
    let before = chat.session.transcript.len();
    run(&mut chat, "/retry", at(20));
    let busy =
        "Thread is busy (held by 'telegram' for 12s). Stop the current turn before rewinding.";
    let effects = chat.rewound(Err(busy.to_owned()), at(21));
    assert!(removed(&effects).is_empty() && sends(&effects).is_empty());
    assert_eq!(
        last_answer(&chat),
        ("/retry".to_owned(), busy.to_owned(), CommandLevel::Error)
    );
    assert_eq!(
        chat.session.transcript.len(),
        before + 1,
        "only the answer added"
    );
    assert_eq!(user_messages(&chat), ["hello"]);
    assert!(chat.notice(at(22)).is_none(), "nothing running");
}

#[test]
fn while_a_rewind_is_out_nothing_typed_starts_and_no_command_runs() {
    let mut chat = answered();
    run(&mut chat, "/undo --yes", at(20));
    chat.composer.load("");
    assert_eq!(submit(&mut chat, "too soon", at(21)), []);
    assert_eq!(chat.composer.text(), "too soon");
    assert_eq!(
        notice_text(&chat, at(22)),
        "Not sent yet: the thread is being rewound."
    );
    chat.composer.load("");
    let effects = run(&mut chat, "/status", at(23));
    assert!(
        super::commands::executes(&effects).is_empty(),
        "the command waits"
    );
    let effects = chat.rewound(Ok(2), at(30));
    assert_eq!(
        super::commands::lines_run(&effects),
        ["/status"],
        "then it runs"
    );
}

#[test]
fn a_rewinds_refusal_is_the_servers_detail_or_pythons_fallback() {
    let rejected = |status: u16, message: &str, code: Option<&str>| {
        Error::Rejected(Rejection {
            status,
            message: message.to_owned(),
            code: code.map(str::to_owned),
            retry_after: None,
        })
    };
    let gone = "Rewind target not found in thread state.";
    assert_eq!(rewind_failed(&rejected(404, gone, None)), gone);
    assert_eq!(
        rewind_failed(&rejected(422, "{\"x\": 1}", Some("bad"))),
        "Rewind failed (HTTP 422)."
    );
    assert_eq!(
        rewind_failed(&rejected(502, "<html>bad gateway</html>", None)),
        "Rewind failed (HTTP 502)."
    );
    assert_eq!(
        rewind_failed(&rejected(404, "  ", None)),
        "Rewind failed (HTTP 404)."
    );
}
