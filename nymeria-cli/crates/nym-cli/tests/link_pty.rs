//! Milestone 3b lane B with the real binary in a pseudo-terminal, against
//! the mock backend: a login typed into the masked step connects a session
//! that could not sign itself in, and its token reaches the saved login and
//! nothing else (L3 to L9); `/logout` takes it out again (O1, O2); `/export`
//! writes the thread where it was told (E2, E3); `/doctor terminal` answers
//! from what was detected (D1).

#![cfg(unix)]

mod support;

use std::os::unix::fs::PermissionsExt as _;

use nym_testkit::backend::{MockBackend, Reply};
use nym_testkit::pty::PtySession;
use support::{IDLE_BAR, READY, WAIT, assert_restored, fresh_home, serve};

const TYPED: &str = "nym_pty_typed_secret";

fn leave(mut session: PtySession) {
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
}

/// Every file in `dir` but `cli.json`, as text.
fn other_files(dir: &std::path::Path) -> String {
    std::fs::read_dir(dir)
        .expect("listed")
        .map(|entry| entry.expect("an entry").path())
        .filter(|path| path.file_name().is_some_and(|name| name != "cli.json"))
        .filter_map(|path| std::fs::read_to_string(path).ok())
        .collect::<Vec<_>>()
        .join("\n")
}

#[test]
fn a_typed_token_connects_and_is_kept_only_in_the_saved_login() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("GET", "/me/tokens", Reply::json(200, "[]"));
    let home = fresh_home("login-typed");
    let url = backend.base_url();
    // No token anywhere, and this machine's own sign-in is not there: the
    // launch cannot connect by itself.
    let mut session = support::start("login-typed", "", &[("NYMERIA_API_URL", &url)], 100, 30);
    session.wait_for_text("Not signed in", WAIT);
    session.send(format!("/login {url}\r").as_bytes());
    session.wait_for_text("API token", WAIT);
    session.send(TYPED.as_bytes());
    // Masked while typed: bullets, then the last four, as Python masks.
    let masked = format!(
        "{}{}",
        "\u{2022}".repeat(TYPED.len() - 4),
        &TYPED[TYPED.len() - 4..]
    );
    session.wait_for_text(&masked, WAIT);
    assert_eq!(
        session.emu().count(TYPED),
        0,
        "the typed token is not drawn"
    );
    session.send(b"\r");
    session.wait_for_text(&format!("Connected to {url} as default."), WAIT);
    session.wait_for_text(READY, WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    let all = session.emu().all_text().join("\n");
    assert!(!all.contains(TYPED), "the token is never on screen:\n{all}");

    let config = home.join("cli.json");
    let saved = std::fs::read_to_string(&config).expect("the login is saved");
    assert!(saved.contains(TYPED), "{saved}");
    let mode = std::fs::metadata(&config).unwrap().permissions().mode() & 0o777;
    assert_eq!(mode, 0o600);
    assert!(
        !other_files(&home).contains(TYPED),
        "not in the history file"
    );
    let proven = backend
        .requests()
        .into_iter()
        .filter(|request| request.path == "/me")
        .any(|request| request.header("authorization") == Some(&format!("Bearer {TYPED}")));
    assert!(proven, "the typed token was proven");

    // `/doctor api` names who, never the token.
    session.send(b"/doctor api\r");
    session.wait_for_text("Acting as", WAIT);
    // Up walks the history: the commands, never the token.
    session.send(b"\x1b[A\x1b[A");
    session.wait_for_text(&format!("/login {url}"), WAIT);
    session.send(b"\x15");

    session.send(b"/logout\r");
    session.wait_for_text("Logged out: the saved login for", WAIT);
    let saved = std::fs::read_to_string(&config).expect("still there");
    assert!(!saved.contains(TYPED), "{saved}");
    assert!(saved.contains("\"local_auto_login\": false"), "{saved}");
    session.send(b"hello\r");
    session.wait_for_text("Not connected: /login or /reconnect first.", WAIT);
    let all = session.emu().all_text().join("\n");
    assert!(!all.contains(TYPED), "{all}");
    // The kept line goes, then the session.
    session.send(b"\x15");
    leave(session);
}

#[test]
fn an_export_is_written_where_asked_and_never_over_a_file() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("export-written");
    let url = backend.base_url();
    let session_env = [
        ("NYMERIA_API_URL", url.as_str()),
        ("NYMERIA_CLI_API_KEY", support::TOKEN),
    ];
    let mut session = support::start("export-written", "-r thread-1", &session_env, 100, 30);
    session.wait_for_text(READY, WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    session.send(b"/export md --output ~/notes/trip.md\r");
    session.wait_for_text("(md, ", WAIT);
    let written = std::fs::read_to_string(home.join("notes").join("trip.md")).expect("written");
    assert!(written.starts_with("# Fixture notes\n"), "{written}");
    session.send(b"/export md --output ~/notes/trip.md\r");
    session.wait_for_text("add --force to replace it", WAIT);
    session.send(b"/doctor terminal\r");
    session.wait_for_text("100 columns, 30 rows", WAIT);
    leave(session);
}
