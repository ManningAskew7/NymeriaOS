//! A saved token goes only to the address it was saved for (D101), with the
//! real binary and two programs on one port: the backend at `127.0.0.1`,
//! which the login was saved for, and a stranger at `[::1]`, which is where
//! `localhost` leads. On a machine where it does not lead there, there is
//! nothing to test.

#![cfg(unix)]

mod support;

use std::path::Path;
use std::process::Command;

use nym_testkit::backend::{LiveStream, MockBackend, Reply};
use serde_json::json;
use support::{HEALTH, NYM, READY, WAIT, fresh_home, leave, serve, start};

const SAVED: &str = "nym_saved_for_127_0_0_1";

fn save_login(home: &Path, url: &str) {
    let config = json!({
        "version": 1,
        "active_profile": "default",
        "profiles": {"default": {"api_url": url, "api_key": SAVED, "user_id": "default"}},
    });
    std::fs::write(home.join("cli.json"), config.to_string()).expect("write cli.json");
}

/// Both programs answer as a backend would, and take any token.
fn pair() -> Option<([MockBackend; 2], [LiveStream; 2])> {
    let (backend, stranger) = MockBackend::start_pair()?;
    let feeds = [serve(&backend), serve(&stranger)];
    for program in [&backend, &stranger] {
        program.respond("GET", "/me/tokens", Reply::json(200, "[]"));
        program.respond(
            "POST",
            "/commands/execute",
            Reply::json(200, r#"{"success": true, "markdown": "Threads"}"#),
        );
    }
    Some(([backend, stranger], feeds))
}

/// The paths asked for with the saved token.
fn told(program: &MockBackend) -> Vec<String> {
    program
        .requests()
        .into_iter()
        .filter(|request| request.header("authorization") == Some(&format!("Bearer {SAVED}")))
        .map(|request| request.path)
        .collect()
}

#[test]
fn a_session_that_finds_a_saved_login_holds_the_address_it_was_saved_for() {
    let Some(([backend, stranger], _feeds)) = pair() else {
        return;
    };
    let url = backend.base_url();
    let port = url.rsplit(':').next().expect("a port");
    let test = "own-address";
    let home = fresh_home(test);
    // Launched with no login, at the default address: who answers there is
    // not ready yet.
    stranger.respond(
        "GET",
        "/health",
        Reply::json(200, r#"{"status": "starting"}"#),
    );
    let mut session = start(test, "", &[("API_PORT", port)], 160, 30);
    session.wait_for_text("is not ready yet", WAIT);
    // Another terminal saves one meanwhile.
    save_login(&home, &url);
    stranger.respond("GET", "/health", Reply::json(200, HEALTH));
    session.wait_for_text(READY, WAIT);

    session.send(b"/doctor api\r");
    session.wait_for_text("Token from", WAIT);
    let shown = session.emu().all_text().join(" ");
    let shown = shown.split_whitespace().collect::<Vec<_>>().join(" ");
    assert!(
        shown.contains(&format!(
            "Backend Address {url} Address from the saved login Token from the saved login"
        )),
        "{shown}"
    );
    // Asked for the other way, it is the same login and the same address.
    for (line, answer) in [
        ("/reconnect".to_owned(), "Reconnected to"),
        (format!("/login http://localhost:{port}"), "Connected to"),
    ] {
        session.send(format!("{line}\r").as_bytes());
        session.wait_for_text(&format!("{answer} {url} as default."), WAIT);
    }
    leave(session);
    assert!(told(&backend).contains(&"/me".to_owned()));
    assert_eq!(told(&stranger), Vec::<String>::new());
}

#[test]
fn a_launch_given_the_address_in_another_spelling_goes_where_the_login_was_saved_for() {
    let Some(([backend, stranger], _feeds)) = pair() else {
        return;
    };
    let url = backend.base_url();
    let home = fresh_home("own-address-list");
    save_login(&home, &url);
    let output = Command::new(NYM)
        .args(["--api-url", &url.replace("127.0.0.1", "localhost"), "list"])
        .env_clear()
        .env("HOME", &home)
        .env("NYMERIA_PROJECT_ROOT", &home)
        .env("NYMERIA_CLI_CONFIG", home.join("cli.json"))
        .env("NYMERIA_CLI_HELPER", "/nonexistent/nymeria")
        .env("NYM_NEARBY_PORT", "1")
        .output()
        .expect("run nym");
    assert!(output.status.success(), "{output:?}");
    assert!(told(&backend).contains(&"/commands/execute".to_owned()));
    assert_eq!(told(&stranger), Vec::<String>::new());
}
