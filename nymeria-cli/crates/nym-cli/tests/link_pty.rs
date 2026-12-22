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
use nym_testkit::payloads;
use nym_testkit::script::executable;
use support::{IDLE_BAR, READY, WAIT, fresh_home, leave, serve};

const TYPED: &str = "nym_pty_typed_secret";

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
    session.wait_for_text("type or paste the token above", WAIT);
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
    session.wait_for_text("Not connected. Run /login or /reconnect.", WAIT);
    let all = session.emu().all_text().join("\n");
    assert!(!all.contains(TYPED), "{all}");
    // The kept line goes, then the session.
    session.send(b"\x15");
    leave(session);
}

#[test]
fn a_first_login_takes_over_from_the_launchs_connection_attempt() {
    // L9: the launch is still connecting to one backend when
    // a /login to another starts. The launch's answer, arriving meanwhile,
    // is not taken: no feed, no connection to it.
    let launch = MockBackend::start();
    let _launch_feed = serve(&launch);
    launch.respond(
        "GET",
        "/me",
        Reply::json(200, support::ME).delay(std::time::Duration::from_millis(1500)),
    );
    let other = MockBackend::start();
    let _other_feed = serve(&other);
    other.respond(
        "GET",
        "/me",
        Reply::json(200, support::ME).delay(std::time::Duration::from_millis(3500)),
    );
    other.respond("GET", "/me/tokens", Reply::json(200, "[]"));
    fresh_home("login-takes-over");
    let mut session = support::start_connected("login-takes-over", &launch, "", 100, 30);
    session.wait_for_text("Connecting to", WAIT);
    let url = other.base_url();
    session.send(format!("/login {url}\r").as_bytes());
    session.wait_for_text("type or paste the token above", WAIT);
    session.send(format!("{TYPED}\r").as_bytes());
    session.wait_for_text(&format!("Connected to {url} as default."), WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    // Long enough for anything the launch would still do.
    std::thread::sleep(std::time::Duration::from_millis(500));
    let feeds = |backend: &MockBackend| {
        backend
            .requests()
            .into_iter()
            .filter(|request| request.path == "/autonomous/stream")
            .count()
    };
    assert!(
        launch
            .requests()
            .iter()
            .any(|request| request.path == "/me"),
        "the launch was connecting"
    );
    assert_eq!(feeds(&launch), 0, "the launch's connection was not used");
    assert_eq!(feeds(&other), 1, "the login's feed");
    leave(session);
}

/// D12: whatever makes the first connection, a code block that names a
/// language is printed and so is what follows it. Without the syntax
/// definitions everything from the block on would stay under the composer's
/// edge, out of reach.
#[test]
fn a_thread_prints_past_a_code_block_however_the_session_first_connected() {
    let mut reply = String::from("Before the code.\n\n```python\nfirst_code_line = 1\n```\n\n");
    for number in 0..60 {
        reply.push_str(&format!("after-{number:02}\n\n"));
    }
    let history = payloads::history(
        "thread-1",
        &[payloads::user("hi", "m-1"), payloads::assistant(&reply)],
    );
    for way in ["launch", "login", "reconnect"] {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        backend.respond("GET", "/me/tokens", Reply::json(200, "[]"));
        backend.respond(
            "GET",
            "/threads/thread-1/history",
            Reply::json(200, history.to_string()),
        );
        let test = format!("code-block-{way}");
        let home = fresh_home(&test);
        let url = backend.base_url();
        // No token: only this machine's own sign-in connects by itself.
        let helper = home.join("nymeria");
        if way == "launch" {
            executable(
                &helper,
                "#!/bin/sh\nprintf 'nym_from_this_install_0123456789\\n'\n",
            );
        }
        let environment = [
            ("NYMERIA_API_URL", url.as_str()),
            ("NYMERIA_CLI_HELPER", helper.to_str().expect("a UTF-8 path")),
        ];
        let mut session = support::start(&test, "-r thread-1", &environment, 100, 30);
        if way != "launch" {
            session.wait_for_text("Not signed in", WAIT);
        }
        match way {
            "login" => {
                session.send(format!("/login {url}\r").as_bytes());
                session.wait_for_text("type or paste the token above", WAIT);
                session.send(format!("{TYPED}\r").as_bytes());
            }
            "reconnect" => {
                // Another terminal has signed in meanwhile.
                let login = serde_json::json!({
                    "version": 1,
                    "active_profile": "default",
                    "profiles": {"default": {
                        "api_url": url, "api_key": TYPED, "user_id": "default",
                    }},
                });
                std::fs::write(home.join("cli.json"), login.to_string()).expect("saved");
                session.send(b"/reconnect\r");
            }
            _ => {}
        }
        session.wait_for_text(IDLE_BAR, WAIT);
        session.wait_for("the whole reply", WAIT, |emu| {
            let printed = emu.count("Before the code.") == 1
                && emu.count("first_code_line = 1") == 1
                && (0..60).all(|number| emu.count(&format!("after-{number:02}")) == 1);
            // Printed, not drawn over and over under a count of hidden rows.
            printed && emu.count("rows above") == 0
        });
        leave(session);
    }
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
    session.wait_for_text("(Markdown, ", WAIT);
    let written = std::fs::read_to_string(home.join("notes").join("trip.md")).expect("written");
    assert!(written.starts_with("# Fixture notes\n"), "{written}");
    session.send(b"/export md --output ~/notes/trip.md\r");
    session.wait_for_text("add --force to replace it", WAIT);
    session.send(b"/doctor terminal\r");
    session.wait_for_text("100 columns, 30 rows", WAIT);
    leave(session);
}
