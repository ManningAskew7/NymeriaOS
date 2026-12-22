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
use support::{IDLE_BAR, READY, WAIT, fresh_home, serve, start_connected};

const CHAT: &str = "/chat";
const HISTORY: &str = "/threads/thread-1/history";
const REWIND: &str = "/threads/thread-1/rewind";
/// The id the fixture's history gives its one message.
const FIXTURE_MESSAGE: &str = "00000000-0000-0000-0000-000000000001";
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

/// The fixture thread's history, then `entries` after it.
fn history_with(entries: &[Value]) -> Reply {
    let mut messages = vec![
        json!({"role": "user", "content": "Reply with exactly this sentence and nothing else: \
            Hello from the resume fixture. Do not use any tools.", "message_id": FIXTURE_MESSAGE}),
        json!({"role": "assistant", "content": "Hello from the resume fixture."}),
    ];
    messages.extend_from_slice(entries);
    Reply::json(
        200,
        json!({"thread_id": "thread-1", "messages": messages}).to_string(),
    )
}

/// Waits until the turn has ended here, not only on the screen: the reply
/// is drawn at its `done`, but the turn is over for the session only once
/// its stream has ended, and the bar reads Ready only from then on.
fn turn_over(session: &PtySession, reply: &str) {
    session.wait_for_text(reply, WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
}

/// Clears the draft (Ctrl+C at rest), then leaves (Ctrl+D).
/// [`support::leave`] with what is in the composer dropped first.
fn leave(mut session: PtySession) {
    support::wait_at_rest(&session);
    session.send(b"\x03");
    wait_until("an empty draft", || composer_text(&session) == "›");
    support::leave(session);
}

#[test]
fn a_message_with_a_file_arrives_with_it_and_its_bytes_go_nowhere_else() {
    // A1.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("Read it."));
    let (mut session, home) = open("attach-send", &backend);
    session.send(b"see @~/notes.md please\r");
    turn_over(&session, "Read it.");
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
    // Said once the disk answered, so nothing can be sent after it; the
    // path as typed (D130).
    session.wait_for_text("Warning: Attachment not found: ~/gone.txt", WAIT);
    assert_eq!(composer_text(&session), "› read @~/gone.txt");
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
    // A line that is so far one token completes too (D123).
    session.send(b"\x03");
    wait_until("an empty draft", || composer_text(&session) == "›");
    session.send(b"@~/no\t");
    wait_until("the lone token completed", || {
        composer_text(&session) == "› @~/notes.md"
    });
    leave(session);
}

#[test]
fn retry_sends_the_last_message_again_with_its_file() {
    // R1: the history is read first, and the rewind names the message the
    // thread ends with, which the server keeps under its notes on the file.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond_in_order("POST", CHAT, vec![turn("First."), turn("Second.")]);
    let sent = json!({"role": "user", "message_id": "m-see",
        "content": "The user attached 1 file in your sandbox under /w.\n- notes.md (1 KB) at /w/notes.md\n\nsee",
        "attachments": [{"name": "notes.md", "type": "document"}]});
    backend.respond_in_order(
        "GET",
        HISTORY,
        vec![
            history_with(&[]),
            history_with(&[sent, json!({"role": "assistant", "content": "First."})]),
        ],
    );
    backend.respond("POST", REWIND, Reply::rewound("thread-1", 1, 2));
    let (mut session, _home) = open("attach-retry", &backend);
    session.send(b"see @~/notes.md\r");
    // `/retry` typed right after the reply: refused while the turn still
    // runs here, so it is typed once the turn is over.
    turn_over(&session, "First.");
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
    let rewinds = requests(&backend, "POST", REWIND);
    let body: Value = serde_json::from_slice(&rewinds[0].body).expect("a JSON body");
    assert_eq!(body, json!({"to_message_id": "m-see"}));
    let reads = requests(&backend, "GET", HISTORY);
    assert_eq!(reads.len(), 2, "the launch, then /retry's read");
    assert_eq!(
        reads[1].query.as_deref(),
        Some("include_internal=false&include_hidden_anchors=true")
    );
    turn_over(&session, "Second.");
    leave(session);
}

#[test]
fn retry_after_a_background_turn_takes_nothing_back() {
    // A scheduled task ran on the thread after the message: its wakeup is
    // the thread's last user message, hidden from the history unless asked
    // for. Nothing is rewound and nothing is sent.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("First."));
    backend.respond_in_order(
        "GET",
        HISTORY,
        vec![
            history_with(&[]),
            history_with(&[
                json!({"role": "user", "content": "hello", "message_id": "m-hello"}),
                json!({"role": "assistant", "content": "First."}),
                json!({"role": "user", "hidden": true, "content": "", "message_id": "wake-1"}),
                json!({"role": "assistant", "content": "The task ran."}),
            ]),
        ],
    );
    backend.respond("POST", REWIND, Reply::rewound("thread-1", 1, 2));
    let (mut session, _home) = open("attach-retry-later", &backend);
    session.send(b"hello\r");
    turn_over(&session, "First.");
    session.send(b"/retry\r");
    session.wait_for_text(
        "Nothing was removed: something ran in the thread after that message.",
        WAIT,
    );
    assert!(requests(&backend, "POST", REWIND).is_empty());
    assert_eq!(chats(&backend).len(), 1, "nothing sent again");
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
    // The question is drawn once the history named the message, and the
    // rewind waits for its answer.
    session.wait_for_text("Undo the last exchange", WAIT);
    session.wait_for_text(
        "Remove \"Reply with exactly this sentence and...\" and its reply?",
        WAIT,
    );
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
    assert_eq!(body, json!({"to_message_id": FIXTURE_MESSAGE}));
    assert_eq!(
        requests(&backend, "GET", HISTORY).len(),
        3,
        "the launch, the read before the question, the read after it"
    );
    // The rows stay in scrollback.
    assert_eq!(support::reply_rows(&session), 1);
    leave(session);
}
