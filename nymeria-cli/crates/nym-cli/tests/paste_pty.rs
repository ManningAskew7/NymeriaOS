//! Pastes and `/copy` with the real binary in a pseudo-terminal, against
//! the mock backend (milestone 6, lane PW): a paste the terminal types out
//! as keys is one edit whose line breaks submit nothing (D139); a large
//! paste is drawn as its label and sent whole (D29); `/copy` on this
//! machine reaches the clipboard through a clipboard program, and over SSH
//! through the terminal only, starting no program (D27).

#![cfg(unix)]

mod support;

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use nym_testkit::backend::{EventScript, MockBackend, Reply};
use nym_testkit::pty::PtySession;
use serde_json::{Value, json};
use support::{IDLE_BAR, READY, REPLY, WAIT, assert_restored, fresh_home, serve};

const CHAT: &str = "/chat";

/// A whole short turn that says `content`.
fn turn(content: &str) -> Reply {
    let thread = "thread-1";
    Reply::events(
        EventScript::new()
            .payload(
                Duration::ZERO,
                json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": thread, "seq": 1})
                    .to_string(),
            )
            .payload(
                Duration::ZERO,
                json!({"type": "response", "content": content, "thread_id": thread, "seq": 2})
                    .to_string(),
            )
            .payload(
                Duration::ZERO,
                json!({"type": "done", "thread_id": thread, "model": "model-x", "seq": 3})
                    .to_string(),
            ),
    )
}

/// The messages of the chat requests so far, in order.
fn chat_messages(backend: &MockBackend) -> Vec<String> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.method == "POST" && request.path == CHAT)
        .map(|request| {
            let body: Value = serde_json::from_slice(&request.body).expect("a JSON body");
            body["message"].as_str().expect("a message").to_owned()
        })
        .collect()
}

/// The composer's rows, between its two rules.
fn composer_text(session: &PtySession) -> String {
    let screen = session.emu().screen_text();
    let is_rule = |row: &String| {
        let row = row.trim_end();
        row.chars().count() > 10 && row.chars().all(|c| c == '─')
    };
    let bottom = screen
        .iter()
        .rposition(is_rule)
        .expect("the composer's bottom rule");
    let top = screen[..bottom]
        .iter()
        .rposition(is_rule)
        .expect("the composer's top rule");
    screen[top + 1..bottom]
        .iter()
        .map(|row| row.trim_end().to_owned())
        .collect::<Vec<_>>()
        .join("\n")
}

/// A session on the fixture thread, connected and at rest.
fn open(test: &str, backend: &MockBackend, environment: &[(&str, &str)]) -> PtySession {
    let url = backend.base_url();
    let mut all = vec![
        ("NYMERIA_API_URL", url.as_str()),
        ("NYMERIA_CLI_API_KEY", support::TOKEN),
    ];
    all.extend_from_slice(environment);
    let session = support::start(test, "-r thread-1", &all, 80, 30);
    session.wait_for_text(READY, WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    session
}

fn leave(mut session: PtySession) {
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
}

fn wait_until(what: &str, ready: impl Fn() -> bool) {
    let deadline = Instant::now() + WAIT;
    while !ready() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

#[test]
fn keys_typed_out_faster_than_typing_are_one_paste_and_its_line_break_sends_nothing() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("Got the paste."));
    fresh_home("paste-burst");
    let mut session = open("paste-burst", &backend, &[("NYM_PASTE_BURST", "on")]);
    // What a terminal without bracketed paste sends: the text with a
    // carriage return for its line break, in one write.
    session.send(b"first line\rsecond line");
    session.wait_for_text("second line", WAIT);
    // Had the line break been Enter, the first line would have left the
    // composer before the second arrived.
    assert_eq!(composer_text(&session), "› first line\n  second line");
    assert!(chat_messages(&backend).is_empty(), "nothing was sent");
    session.send(b"\r");
    session.wait_for_text("Got the paste.", WAIT);
    assert_eq!(chat_messages(&backend), ["first line\nsecond line"]);
    leave(session);
}

#[test]
fn a_large_bracketed_paste_shows_its_label_and_reaches_the_backend_whole() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("Read it all."));
    fresh_home("paste-large");
    let mut session = open("paste-large", &backend, &[]);
    let pasted: Vec<String> = (1..=20)
        .map(|line| format!("line {line:02} {}", "x".repeat(51)))
        .collect();
    let pasted = pasted.join("\n");
    assert_eq!(pasted.chars().count(), 1_199);
    let mut bytes = b"\x1b[200~".to_vec();
    bytes.extend_from_slice(pasted.as_bytes());
    bytes.extend_from_slice(b"\x1b[201~");
    session.send(&bytes);
    session.wait_for_text("[pasted text #1:", WAIT);
    assert_eq!(
        composer_text(&session),
        "› [pasted text #1: 1,199 chars, 20 lines]"
    );
    assert_eq!(session.emu().count("line 07"), 0, "the text is not drawn");
    session.send(b"\r");
    session.wait_for_text("Read it all.", WAIT);
    assert_eq!(chat_messages(&backend), [pasted]);
    leave(session);
}

/// The clipboard program this platform tries, and the arguments it is
/// given: on macOS `pbcopy`, elsewhere `xclip` (with a display named).
const PROGRAM: (&str, &str) = if cfg!(target_os = "macos") {
    ("pbcopy", "")
} else {
    ("xclip", "-selection clipboard")
};

/// A `bin` directory in the test home holding `stty` (the shell around the
/// client runs it) and a stand-in for this platform's clipboard program
/// that keeps what it is given in `copied` and its arguments in `args`.
/// The path to put on PATH.
fn stand_in_program(home: &Path) -> PathBuf {
    use std::os::unix::fs::PermissionsExt as _;
    let bin = home.join("bin");
    std::fs::create_dir_all(&bin).expect("a bin directory");
    let stty = ["/bin/stty", "/usr/bin/stty"]
        .into_iter()
        .find(|path| Path::new(path).exists())
        .expect("stty");
    std::os::unix::fs::symlink(stty, bin.join("stty")).expect("link stty");
    let program = bin.join(PROGRAM.0);
    let script = format!(
        "#!/bin/sh\necho \"$@\" > '{args}'\n/bin/cat > '{copied}'\n",
        args = home.join("args").display(),
        copied = home.join("copied").display(),
    );
    std::fs::write(&program, script).expect("write the stand-in");
    std::fs::set_permissions(&program, std::fs::Permissions::from_mode(0o755)).expect("mode");
    bin
}

#[test]
fn copy_on_this_machine_goes_through_a_clipboard_program() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("paste-copy-native");
    let bin = stand_in_program(&home);
    let path = bin.to_str().expect("a UTF-8 path");
    let local = [
        ("PATH", path),
        ("DISPLAY", ":99"),
        ("SSH_CONNECTION", ""),
        ("SSH_CLIENT", ""),
        ("SSH_TTY", ""),
        // The tests' own setting is the terminal route only.
        ("NYM_CLIPBOARD", ""),
    ];
    let mut session = open("paste-copy-native", &backend, &local);
    session.send(b"/copy\r");
    let chars = REPLY.chars().count();
    session.wait_for_text(
        &format!(
            "Copied response to the clipboard with {} ({chars} chars)",
            PROGRAM.0
        ),
        WAIT,
    );
    let copied = std::fs::read_to_string(home.join("copied")).expect("the stand-in ran");
    assert_eq!(copied, REPLY);
    let args = std::fs::read_to_string(home.join("args")).expect("its arguments");
    assert_eq!(args.trim(), PROGRAM.1);
    assert!(
        session.emu().clipboard_writes().is_empty(),
        "nothing through the terminal"
    );
    assert!(support::writes(&backend).is_empty());
    leave(session);
}

#[test]
fn copy_over_ssh_goes_through_the_terminal_and_starts_no_program() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("paste-copy-ssh");
    let bin = stand_in_program(&home);
    let path = bin.to_str().expect("a UTF-8 path");
    let remote = [
        ("PATH", path),
        ("DISPLAY", ":99"),
        ("SSH_CONNECTION", "10.0.0.1 50000 10.0.0.2 22"),
        ("NYM_CLIPBOARD", "native"),
    ];
    let mut session = open("paste-copy-ssh", &backend, &remote);
    session.send(b"/copy\r");
    session.wait_for_text("Sent response to the terminal's clipboard", WAIT);
    wait_until("the clipboard write", || {
        !session.emu().clipboard_writes().is_empty()
    });
    assert_eq!(session.emu().clipboard_writes(), [REPLY]);
    assert!(
        !home.join("args").exists(),
        "no program was started, though one was asked for"
    );
    leave(session);
}
