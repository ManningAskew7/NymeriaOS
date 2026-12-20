//! A message's `@file` attachments in the session (behaviors A1 to A7, Q4,
//! D120, D123) and the `@path` menu (A6, D28): what Enter asks of the disk
//! and what it takes, where the paths go, what comes back and when. The
//! disk's answers are given by hand; `attach_io` has its own tests.

use std::path::PathBuf;

use nym_core::state::Attachment;

use super::*;

const NOTES: &str = "/work/notes.md";

fn checks(effects: &[Effect]) -> Vec<&Check> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Check(check) => Some(check),
            _ => None,
        })
        .collect()
}

fn checked(message: &str, files: &[&str]) -> Result<Checked, String> {
    Ok(Checked {
        message: message.to_owned(),
        files: files.iter().map(PathBuf::from).collect(),
    })
}

fn pills(chat: &Chat) -> Vec<Vec<Attachment>> {
    chat.session
        .transcript
        .iter()
        .filter_map(|entry| match entry {
            Entry::User(message) => Some(message.attachments.clone()),
            _ => None,
        })
        .collect()
}

/// The message `line` typed and its files checked as `message` with
/// `files`: the effects of the answer.
fn typed_with_files(chat: &mut Chat, line: &str, message: &str, files: &[&str]) -> Vec<Effect> {
    let effects = submit(chat, line, at(10));
    assert_eq!(checks(&effects), [&Check::Line(line.to_owned())]);
    chat.checked(checked(message, files), at(11))
}

// ----- A1, A2: Enter asks the disk first ---------------------------------

#[test]
fn a_message_naming_a_file_is_sent_with_it_once_the_disk_has_answered() {
    let mut chat = ready();
    let effects = submit(&mut chat, "see @notes.md now", at(10));
    assert_eq!(
        effects,
        [Effect::Check(Check::Line("see @notes.md now".to_owned()))],
        "nothing is taken before the answer"
    );
    assert_eq!(chat.composer.text(), "see @notes.md now");
    assert!(chat.busy.is_none());

    let effects = chat.checked(checked("see now", &[NOTES]), at(11));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert_eq!(
        (sent[0].message.as_str(), sent[0].files.as_slice()),
        ("see now", [PathBuf::from(NOTES)].as_slice())
    );
    assert_eq!(chat.composer.text(), "", "the submit is taken");
    assert!(
        effects.contains(&Effect::Remember("see @notes.md now".to_owned())),
        "the history keeps the line as typed: paths, no bytes"
    );
    assert_eq!(user_messages(&chat), ["see now"]);
    assert_eq!(
        pills(&chat),
        [vec![Attachment {
            name: "notes.md".to_owned(),
            mime_type: "text/markdown".to_owned(),
            path: Some(PathBuf::from(NOTES)),
        }]],
        "the echo counts its file"
    );
}

#[test]
fn a_problem_with_a_file_keeps_the_draft_and_says_the_first_one() {
    let mut chat = ready();
    submit(&mut chat, "read @gone.txt and @big.png", at(10));
    let problem = "Attachment not found: /work/gone.txt";
    let effects = chat.checked(Err(problem.to_owned()), at(11));
    assert_eq!(effects, []);
    assert_eq!(chat.composer.text(), "read @gone.txt and @big.png");
    let notice = chat.notice(at(12)).expect("a notice");
    assert_eq!(
        (notice.text.as_str(), notice.level),
        (problem, NoticeLevel::Warning)
    );
    assert!(chat.busy.is_none() && chat.steering.count() == 0);
    // Enter again asks again.
    let effects = chat.key(Key::plain(KeyCode::Enter), at(13));
    assert_eq!(checks(&effects).len(), 1);
}

#[test]
fn a_line_that_cannot_name_a_file_goes_at_once_and_a_word_naming_nothing_stays_text() {
    // A5: a leading mention is sent as typed, the disk unasked.
    let mut chat = ready();
    let effects = submit(&mut chat, "@thread-2 summarize this", at(10));
    assert!(checks(&effects).is_empty());
    assert_eq!(sends(&effects)[0].message, "@thread-2 summarize this");
    assert!(sends(&effects)[0].files.is_empty());
    complete_turn(&mut chat, at(11));
    // A3: a word the disk says names nothing goes as typed.
    let effects = typed_with_files(&mut chat, "ping @bob", "ping @bob", &[]);
    assert_eq!(sends(&effects)[0].message, "ping @bob");
    assert!(sends(&effects)[0].files.is_empty());
    assert_eq!(pills(&chat)[1], []);
}

#[test]
fn a_lone_path_naming_a_file_is_that_file_alone() {
    // D123: what the disk made of it is what is sent.
    let mut chat = ready();
    let effects = typed_with_files(&mut chat, "@notes.md", "[attachment]", &[NOTES]);
    assert_eq!(sends(&effects)[0].message, "[attachment]");
    assert_eq!(sends(&effects)[0].files, [PathBuf::from(NOTES)]);
}

#[test]
fn a_message_typed_while_files_are_checked_waits_in_the_composer() {
    let mut chat = ready();
    submit(&mut chat, "see @notes.md", at(10));
    chat.composer.load("");
    let effects = submit(&mut chat, "and this", at(11));
    assert_eq!(effects, [], "it would overtake the message before it");
    assert_eq!(chat.composer.text(), "and this");
    assert_eq!(
        notice_text(&chat, at(12)),
        "Not sent yet: the files of the message before are being checked."
    );
    let effects = chat.checked(checked("see", &[NOTES]), at(13));
    assert_eq!(sends(&effects)[0].message, "see");
    assert_eq!(chat.composer.text(), "and this", "typed since: left alone");
}

// ----- Q4: a message with files waits, and its files are read when sent --

#[test]
fn a_message_with_files_typed_during_a_turn_waits_and_starts_a_turn_of_its_own() {
    // The turn holds the thread, so text alone would go into it.
    let mut chat = super::steering::holding();
    let effects = typed_with_files(&mut chat, "and @notes.md", "and", &[NOTES]);
    assert!(sends(&effects).is_empty(), "never into the running turn");
    assert_eq!(queued(&chat), ["and"]);
    assert_eq!(pills(&chat).len(), 1, "not echoed yet");

    let effects = complete_turn(&mut chat, at(20));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "{effects:?}");
    assert_eq!(
        (sent[0].message.as_str(), sent[0].files.as_slice()),
        ("and", [PathBuf::from(NOTES)].as_slice()),
        "the paths, read by the driver when it sends"
    );
    assert!(!sent[0].steered);
    assert_eq!(pills(&chat)[1][0].name, "notes.md");
}

#[test]
fn a_message_whose_file_cannot_be_sent_comes_back_as_typed_with_the_reason() {
    // Read when sent: a file that went meanwhile (or a 413, A7) leaves the
    // message unsent, and its line comes back with its token.
    let mut chat = ready();
    typed_with_files(&mut chat, "see @notes.md", "see", &[NOTES]);
    let reason = "Attachment not found: /work/notes.md";
    chat.turn(
        wire(json!({"type": "error", "code": "attachment_error", "content": reason, "thread_id": THREAD})),
        at(20),
    );
    chat.turn(ended(Delivery::NotSent), at(21));
    assert_eq!(chat.composer.text(), "see @notes.md");
    let Some(reply) = chat
        .session
        .transcript
        .iter()
        .rev()
        .find_map(|entry| match entry {
            Entry::Assistant(reply) => Some(reply),
            _ => None,
        })
    else {
        panic!("a reply");
    };
    assert_eq!(
        reply.steps,
        [nym_core::state::Step::Error(reason.to_owned())],
        "the reason, under the echo"
    );
}

#[test]
fn a_message_a_busy_thread_will_not_queue_for_its_images_comes_back() {
    let mut chat = ready();
    typed_with_files(&mut chat, "look @a.png", "look", &["/work/a.png"]);
    chat.turn(
        wire(
            json!({"type": "error", "code": "queue_image_attachments_unsupported",
                     "content": "Thread is busy.", "thread_id": THREAD}),
        ),
        at(20),
    );
    assert_eq!(chat.composer.text(), "", "not before the turn ends");
    chat.turn(ended(Delivery::Answered), at(21));
    assert_eq!(chat.composer.text(), "look @a.png");
}

#[test]
fn a_waiting_message_with_files_that_comes_back_leaves_no_files_behind() {
    let mut chat = ready();
    submit(&mut chat, "first", at(10));
    typed_with_files(&mut chat, "and @notes.md", "and", &[NOTES]);
    assert_eq!(chat.attached.len(), 1);
    // Down on an empty draft takes back what waits.
    chat.key(Key::plain(KeyCode::Down), at(12));
    assert_eq!(chat.composer.text(), "and @notes.md", "as typed");
    assert!(chat.attached.is_empty(), "typed again, its files go again");
    // The turn ends with nothing left to start.
    assert!(sends(&complete_turn(&mut chat, at(20))).is_empty());
}

// ----- A6: the `@path` menu ----------------------------------------------

#[test]
fn tab_on_a_path_asks_for_what_it_may_name_and_the_answer_completes_it() {
    let mut chat = ready();
    for character in "see @sr".chars() {
        chat.key(Key::char(character), at(1));
    }
    let effects = chat.key(Key::plain(KeyCode::Tab), at(2));
    assert_eq!(effects, [Effect::ListPaths("sr".to_owned())]);
    assert!(chat.paths_listed("sr", vec!["src/".to_owned()]));
    assert_eq!(chat.composer.text(), "see @src/", "one match at once");

    // A late listing for a token that has changed since is dropped.
    chat.key(Key::plain(KeyCode::Tab), at(3));
    chat.key(Key::char('m'), at(4));
    assert!(!chat.paths_listed("src/", vec!["src/main.rs".to_owned()]));
    assert_eq!(chat.composer.text(), "see @src/m");

    // Several open the menu, drawn as panel rows.
    assert!(chat.paths_listed(
        "src/m",
        vec!["src/main.rs".to_owned(), "src/mod/".to_owned()]
    ));
    let view = chat.completion_panel().expect("the menu");
    let rows: Vec<(&str, &str)> = view
        .rows
        .iter()
        .map(|row| (row.command.as_str(), row.description.as_str()))
        .collect();
    assert_eq!(
        rows,
        [("src/main.rs", "attach file"), ("src/mod/", "directory")]
    );
    assert!(chat.slash_panel().is_none());
    super::commands::escape(&mut chat, at(5));
    assert!(chat.completion_panel().is_none());
    assert_eq!(chat.composer.text(), "see @src/m", "Escape closes it only");
}

#[test]
fn tab_on_a_leading_mention_asks_nothing() {
    let mut chat = ready();
    for character in "@thr".chars() {
        chat.key(Key::char(character), at(1));
    }
    assert_eq!(chat.key(Key::plain(KeyCode::Tab), at(2)), []);
}
