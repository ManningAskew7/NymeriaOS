//! `@file` attachments, the `@path` menu, `/retry` and `/undo` with the
//! real binary in a pseudo-terminal, against the mock backend (milestone 4
//! lane C): a message with a file arrives with it and its echo counts it
//! (A1), a path that names no file keeps the draft (A2), Tab completes a
//! path from the disk (A6), `/retry` sends the last message again with its
//! file (R1), and `/undo` asks, then rewinds (R3). The files are in the
//! test's home, named through `~`.

mod support;

use std::path::PathBuf;
use std::time::{Duration, Instant};

use nym_testkit::backend::{EventScript, MockBackend, RecordedRequest, Reply};
use nym_testkit::pty::PtySession;
use serde_json::{Value, json};
use support::{READY, WAIT, assert_restored, fresh_home, serve, start_connected};

const CHAT: &str = "/chat";
const REWIND: &str = "/threads/thread-1/rewind";
/// What `notes.md` holds: never on screen, never in the history file.
const NOTES: &str = "# private notes, twenty-nine";

fn turn(content: &str) -> Reply {
    let payloads = [
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1}),
        json!({"type": "response", "content": content, "thread_id": "thread-1", "seq": 2}),
        json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 3}),
    ];
    Reply::events(payloads.iter().fold(EventScript::new(), |script, payload| {
        script.payload(Duration::ZERO, payload.to_string())
    }))
}

fn requests(backend: &MockBackend, method: &str, path: &str) -> Vec<RecordedRequest> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.method == method && request.path == path)
        .collect()
}

/// A file in a request: its type, name and length.
type File = (String, String, Option<usize>);

/// Each chat request's message and files.
fn chats(backend: &MockBackend) -> Vec<(String, Vec<File>)> {
    requests(backend, "POST", CHAT)
        .iter()
        .map(|request| {
            let body: Value = serde_json::from_slice(&request.body).expect("a JSON body");
            let files = request
                .attachments
                .iter()
                .map(|file| (file.file_type.clone(), file.file_name.clone(), file.bytes))
                .collect();
            (
                body["message"].as_str().unwrap_or_default().to_owned(),
                files,
            )
        })
        .collect()
}

fn notes_file() -> Vec<File> {
    vec![(
        "document".to_owned(),
        "notes.md".to_owned(),
        Some(NOTES.len()),
    )]
}

/// The composer's text: the rows between its two rules.
fn composer_text(session: &PtySession) -> String {
    let screen = session.emu().screen_text();
    let is_rule = |row: &String| {
        let row = row.trim_end();
        row.chars().count() > 10 && row.chars().all(|c| c == '─')
    };
    let bottom = screen.iter().rposition(is_rule).expect("the bottom rule");
    let top = screen[..bottom]
        .iter()
        .rposition(is_rule)
        .expect("the top rule");
    screen[top + 1..bottom]
        .iter()
        .map(|row| row.trim_end().to_owned())
        .collect::<Vec<_>>()
        .join("\n")
}

fn wait_until(what: &str, ready: impl Fn() -> bool) {
    let deadline = Instant::now() + WAIT;
    while !ready() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(15));
    }
}

/// A session on the fixture thread, its home holding `notes.md` and a
/// `docs` directory.
fn open(test: &str, backend: &MockBackend) -> (PtySession, PathBuf) {
    let home = fresh_home(test);
    std::fs::write(home.join("notes.md"), NOTES).expect("written");
    std::fs::create_dir(home.join("docs")).expect("a directory");
    let session = start_connected(test, backend, "-r thread-1", 100, 30);
    session.wait_for_text(READY, WAIT);
    (session, home)
}

/// Clears the draft (Ctrl+C at rest), then leaves (Ctrl+D).
fn leave(mut session: PtySession) {
    session.send(b"\x03");
    wait_until("an empty draft", || composer_text(&session) == "›");
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
}

#[test]
fn a_message_with_a_file_arrives_with_it_and_its_bytes_go_nowhere_else() {
    // A1.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("Read it."));
    let (mut session, home) = open("attach-send", &backend);
    session.send(b"see @~/notes.md please\r");
    session.wait_for_text("Read it.", WAIT);
    assert_eq!(chats(&backend), [("see please".to_owned(), notes_file())]);
    session.wait_for_text("1 attachment", WAIT);
    assert_eq!(session.emu().count("private notes"), 0, "not on screen");
    leave(session);
    let history = std::fs::read_to_string(home.join("nym_history")).expect("the history file");
    assert!(history.contains("see @~/notes.md please"), "{history}");
    assert!(!history.contains("private notes"), "{history}");
}

#[test]
fn a_path_that_names_no_file_keeps_the_draft_and_says_why() {
    // A2.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let (mut session, _home) = open("attach-missing", &backend);
    session.send(b"read @~/gone.txt\r");
    session.wait_for_text("Attachment not found:", WAIT);
    assert_eq!(composer_text(&session), "› read @~/gone.txt");
    std::thread::sleep(Duration::from_millis(200));
    assert!(requests(&backend, "POST", CHAT).is_empty());
    leave(session);
}

#[test]
fn tab_completes_a_path_from_the_disk() {
    // A6.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let (mut session, _home) = open("attach-menu", &backend);
    session.send(b"see @~/no");
    session.wait_for_text("see @~/no", WAIT);
    session.send(b"\t");
    wait_until("the completed path", || {
        composer_text(&session) == "› see @~/notes.md"
    });
    session.send(b" and @~/d\t");
    wait_until("the directory, left open", || {
        composer_text(&session) == "› see @~/notes.md and @~/docs/"
    });
    leave(session);
}

#[test]
fn retry_sends_the_last_message_again_with_its_file() {
    // R1.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond_in_order("POST", CHAT, vec![turn("First."), turn("Second.")]);
    backend.respond("POST", REWIND, Reply::rewound("thread-1", 1, 2));
    let (mut session, _home) = open("attach-retry", &backend);
    session.send(b"see @~/notes.md\r");
    session.wait_for_text("First.", WAIT);
    session.send(b"/retry\r");
    session.wait_for_text("Second.", WAIT);
    session.wait_for_text("sending its message again", WAIT);
    assert_eq!(
        chats(&backend),
        [
            ("see".to_owned(), notes_file()),
            ("see".to_owned(), notes_file())
        ]
    );
    let order: Vec<String> = support::writes(&backend)
        .into_iter()
        .map(|request| request.path)
        .collect();
    assert_eq!(order, [CHAT, REWIND, CHAT]);
    leave(session);
}

#[test]
fn undo_asks_then_rewinds_and_says_what_it_removed() {
    // R3.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", REWIND, Reply::rewound("thread-1", 1, 2));
    let (mut session, _home) = open("attach-undo", &backend);
    session.send(b"/undo\r");
    session.wait_for_text("Undo the last exchange", WAIT);
    std::thread::sleep(Duration::from_millis(200));
    assert!(
        requests(&backend, "POST", REWIND).is_empty(),
        "it asks first"
    );
    session.send(b"\r");
    session.wait_for_text(
        "Removed the last exchange from the thread (2 messages).",
        WAIT,
    );
    let rewinds = requests(&backend, "POST", REWIND);
    assert_eq!(rewinds.len(), 1);
    let body: Value = serde_json::from_slice(&rewinds[0].body).expect("a JSON body");
    assert_eq!(body, json!({"steps": 1}));
    // The rows stay in scrollback.
    assert_eq!(support::reply_rows(&session), 1);
    leave(session);
}
