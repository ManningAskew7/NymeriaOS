//! What the pseudo-terminal tests of the interactive session share: a mock
//! backend that is up and has one thread, the real binary started under a
//! shell with nothing of this machine's own Nymeria setup in sight, and
//! what a restored terminal looks like.
//!
//! Each test file uses part of this; what it leaves unused is not dead.
#![allow(dead_code)]

use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::{Duration, Instant};

use nym_testkit::backend::{LiveStream, MockBackend, RecordedRequest, Reply};
use nym_testkit::corpus;
use nym_testkit::emu::Emu;
use nym_testkit::pty::PtySession;
use serde_json::Value;

pub const NYM: &str = env!("CARGO_BIN_EXE_nym");
pub const WAIT: Duration = Duration::from_secs(20);
pub const HEALTH: &str = r#"{"status": "ok", "version": "0.2.0-beta.9", "configured": true}"#;
pub const ME: &str =
    r#"{"id": "default", "email": "owner@localhost", "display_name": "Owner", "role": "admin"}"#;
pub const TOKEN: &str = "nym_test_token";
/// On screen once the session is connected: the welcome panel's connection
/// row.
pub const READY: &str = "api ok";
/// The status bar of a session at rest.
pub const IDLE_BAR: &str = "Ready |";
/// The reply in the `resume-plain-reply` fixture's history.
pub const REPLY: &str = "Hello from the resume fixture.";

/// A backend that is up, accepts the token and has one thread with the
/// recorded history of the `resume-plain-reply` fixture. Returns the
/// account's feed, which stays open: send it payloads, or cut it.
pub fn serve(backend: &MockBackend) -> LiveStream {
    let feed = LiveStream::new();
    backend.respond("GET", "/autonomous/stream", Reply::live(&feed));
    backend.respond("GET", "/health", Reply::json(200, HEALTH));
    backend.respond("GET", "/me", Reply::json(200, ME));
    backend.respond(
        "GET",
        "/threads",
        Reply::json(
            200,
            r#"{"threads": [{"thread_id": "thread-1", "title": "Fixture notes", "updated_at": "2026-01-02T00:00:00+00:00"}]}"#,
        ),
    );
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::history_fixture(corpus::stream("resume-plain-reply")).expect("the history fixture"),
    );
    backend.respond(
        "GET",
        "/threads/thread-1/overview",
        Reply::json(200, r#"{"thread": {"title": "Fixture notes"}}"#),
    );
    feed
}

pub fn home(test: &str) -> PathBuf {
    Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!("session-{test}"))
}

/// The test's home, emptied: one directory a test, whatever ran before.
pub fn fresh_home(test: &str) -> PathBuf {
    let dir = home(test);
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("create the test home");
    dir
}

/// What an empty home does not keep `nym` away from: the machine's own
/// `nymeria` command, and a backend of its own on port 8000, which a hint or
/// a failed start looks for (nothing can listen on port 1 here). Every
/// launcher sets these, and a test that wants another value sets it after.
pub const ISOLATION: [(&str, &str); 2] = [
    ("NYMERIA_CLI_HELPER", "/nonexistent/nymeria"),
    ("NYM_NEARBY_PORT", "1"),
];

/// `nym` outside any terminal, with `home` and [`ISOLATION`] for its whole
/// environment.
pub fn command(home: &Path) -> Command {
    let mut command = Command::new(NYM);
    command.env_clear().env("HOME", home).envs(ISOLATION);
    command
}

/// The window title the shell has before the client starts.
pub const SHELL_TITLE: &str = "the shell";

/// Starts `nym <arguments>` under a shell that first names the window
/// ([`SHELL_TITLE`]) and prints a line of its own, and afterwards the exit
/// status and the terminal settings. Nothing of
/// the machine's own Nymeria setup is visible to it: the home and the
/// install root are an empty directory, and `environment` is all it gets.
pub fn start(
    test: &str,
    arguments: &str,
    environment: &[(&str, &str)],
    columns: u16,
    rows: u16,
) -> PtySession {
    start_line(
        test,
        &format!("{NYM} {arguments}"),
        environment,
        columns,
        rows,
    )
}

/// [`start`] with the whole shell line that runs the client.
pub fn start_line(
    test: &str,
    line: &str,
    environment: &[(&str, &str)],
    columns: u16,
    rows: u16,
) -> PtySession {
    let home = home(test);
    std::fs::create_dir_all(&home).expect("create the test home");
    let home_text = home.to_str().expect("a UTF-8 path").to_owned();
    let config = home.join("cli.json");
    let config_text = config.to_str().expect("a UTF-8 path").to_owned();
    let mut all = vec![
        ("HOME", home_text.as_str()),
        ("NYMERIA_PROJECT_ROOT", home_text.as_str()),
        ("NYMERIA_CLI_CONFIG", config_text.as_str()),
        ("NYMERIA_API_URL", ""),
        ("NYMERIA_CLI_API_KEY", ""),
        ("NYMERIA_SERVICE_TOKEN", ""),
        ("NYMERIA_API_KEY", ""),
        ("API_PORT", ""),
        // Never the machine's clipboard: `/copy` goes through the terminal
        // only (on macOS `pbcopy` needs no display), and no display is
        // named. Nor the user's own settings.
        ("NYM_CLIPBOARD", "terminal"),
        ("DISPLAY", ""),
        ("WAYLAND_DISPLAY", ""),
        ("STY", ""),
        ("NYM_PASTE_BURST", ""),
    ];
    all.extend(ISOLATION);
    all.extend_from_slice(environment);
    let script = format!(
        "printf '\\033]0;{SHELL_TITLE}\\007before the client\\n'; {line}; echo \"exit=$?\"; stty -a"
    );
    PtySession::spawn("/bin/sh", &["-c", &script], &all, columns, rows)
}

pub fn start_connected(
    test: &str,
    backend: &MockBackend,
    arguments: &str,
    columns: u16,
    rows: u16,
) -> PtySession {
    start(
        test,
        arguments,
        &[
            ("NYMERIA_API_URL", &backend.base_url()),
            ("NYMERIA_CLI_API_KEY", TOKEN),
        ],
        columns,
        rows,
    )
}

/// Waits until no turn runs. A reply's last words are on screen before its
/// turn has ended, and a key pressed then is pressed during the turn: Ctrl+D
/// asks before it leaves, a message joins the turn. Text in a reply is
/// therefore never the sign for the next key.
pub fn wait_at_rest(session: &PtySession) {
    session.wait_for("a session at rest", WAIT, |emu| {
        emu.screen_text().iter().any(|row| row.contains(IDLE_BAR))
    });
}

/// Puts a pipe with nobody at its other end in a file's place: a program
/// that opens it waits there for good.
pub fn block(file: &Path) {
    let _ = std::fs::remove_file(file);
    let made = Command::new("mkfifo")
        .arg(file)
        .status()
        .expect("run mkfifo");
    assert!(made.success(), "mkfifo {}", file.display());
}

/// Gets the main thread of a session at rest stuck for good, where no
/// signal reaches it: the next line entered is added to the history file of
/// its `home`, and that never opens ([`block`]). (One real cause, a terminal
/// closed as a key arrives, cannot be had on demand.)
pub fn get_stuck(session: &mut PtySession, home: &Path) {
    wait_at_rest(session);
    block(&home.join("nym_history"));
    // Stuck before the line is shown sent; what is typed after it is not
    // seen either.
    session.send(b"/help\rnot seen");
    std::thread::sleep(Duration::from_millis(500));
    assert_eq!(session.emu().count("not seen"), 0, "the session is stuck");
}

/// Leaves a session at rest with Ctrl+D and looks at what it left.
pub fn leave(mut session: PtySession) -> PtySession {
    wait_at_rest(&session);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    session
}

/// The terminal is back as the shell needs it, the window title the
/// shell's again, and nothing of the footer is left anywhere.
pub fn assert_restored(session: &PtySession) {
    session.wait_for_text("icanon", WAIT);
    let emu = session.emu();
    assert!(emu.cursor_visible() && emu.autowrap() && !emu.bracketed_paste());
    assert_eq!(
        emu.title().as_deref(),
        Some(SHELL_TITLE),
        "the window title is put back: {:?}",
        emu.titles()
    );
    assert!(!emu.alt_screen() && !emu.mouse_reporting());
    let all = emu.all_text().join("\n");
    assert!(all.contains(" icanon") && !all.contains("-icanon"), "{all}");
    assert_eq!(emu.count(IDLE_BAR), 0, "the status bar is erased:\n{all}");
    assert_eq!(
        emu.count("Connecting to"),
        0,
        "the status bar is erased:\n{all}"
    );
}

/// The lines from the client's own output on: what follows the shell's
/// first line.
pub fn after_the_shell_line(session: &PtySession) -> Vec<String> {
    let all = session.emu().all_text();
    let start = all
        .iter()
        .position(|line| line.contains("before the client"))
        .expect("the shell's line is still there");
    all[start + 1..]
        .iter()
        .map(|line| line.trim_end().to_owned())
        .collect()
}

/// How many rows hold the assistant's reply and nothing else. (The user's
/// message quotes the same sentence, so counting the text would depend on
/// where that message wraps.)
pub fn reply_rows(session: &PtySession) -> usize {
    session
        .emu()
        .all_text()
        .iter()
        .filter(|line| line.trim() == REPLY)
        .count()
}

/// Polls `ready` for [`WAIT`] at most.
pub fn wait_until(what: &str, ready: impl Fn() -> bool) {
    let deadline = Instant::now() + WAIT;
    while !ready() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// The composer's rows: the ones between its two rules. An open form's
/// title stands on the upper one.
pub fn composer_of(emu: &Emu) -> String {
    let screen = emu.screen_text();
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
        .rposition(|row| row.starts_with('─'))
        .expect("the composer's top rule");
    screen[top + 1..bottom]
        .iter()
        .map(|row| row.trim_end().to_owned())
        .collect::<Vec<_>>()
        .join("\n")
}

/// [`composer_of`] what the session shows now.
pub fn composer_text(session: &PtySession) -> String {
    composer_of(&session.emu())
}

/// The requests for `path` so far, in order.
pub fn requests(backend: &MockBackend, method: &str, path: &str) -> Vec<RecordedRequest> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.method == method && request.path == path)
        .collect()
}

/// The JSON bodies of [`requests`].
pub fn bodies(backend: &MockBackend, method: &str, path: &str) -> Vec<Value> {
    requests(backend, method, path)
        .iter()
        .map(|request| serde_json::from_slice(&request.body).expect("a JSON body"))
        .collect()
}

/// The messages of the chat requests so far, in order.
pub fn chat_messages(backend: &MockBackend) -> Vec<String> {
    bodies(backend, "POST", "/chat")
        .iter()
        .map(|body| body["message"].as_str().expect("a message").to_owned())
        .collect()
}

pub fn writes(backend: &MockBackend) -> Vec<RecordedRequest> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.method != "GET")
        .collect()
}
