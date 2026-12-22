//! A session without its backend, with the real binary in a pseudo-terminal
//! against mock backends: the hint at one that answers elsewhere on this
//! machine (CN20), `api error` against `disconnected` (SB23), `/help` from
//! the catalog on disk (OC03), a token that dies under a session (SC18),
//! and where a connection came from (CN19).

#![cfg(unix)]

mod support;

use std::path::Path;

use nym_testkit::backend::{LiveStream, MockBackend, Reply};
use nym_testkit::pty::PtySession;
use serde_json::json;
use support::{HEALTH, READY, TOKEN, WAIT, assert_restored, fresh_home, serve, start};

const SAVED: &str = "nym_saved_secret_token";

fn leave(mut session: PtySession) {
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
}

fn save_login(home: &Path, url: &str) {
    let config = json!({
        "version": 1,
        "active_profile": "default",
        "profiles": {"default": {"api_url": url, "api_key": SAVED, "user_id": "default"}},
    });
    std::fs::write(home.join("cli.json"), config.to_string()).expect("write cli.json");
}

/// The screen's text with its line breaks taken out: a sentence that wraps
/// is found whole.
fn flat(session: &PtySession) -> String {
    let all = session.emu().all_text().join(" ");
    all.split_whitespace().collect::<Vec<_>>().join(" ")
}

#[test]
fn a_launch_whose_backend_is_gone_names_one_that_answers_elsewhere_and_login_goes_there() {
    let other = MockBackend::start();
    let _feed = serve(&other);
    other.respond("GET", "/me/tokens", Reply::json(200, "[]"));
    let url = other.base_url().replace("localhost", "127.0.0.1");
    let port = url.rsplit(':').next().expect("a port").to_owned();
    let test = "offline-nearby";
    let home = fresh_home(test);
    save_login(&home, "http://127.0.0.1:1");
    // The install says its backend listens on that port.
    let mut session = start(test, "", &[("API_PORT", &port)], 160, 30);
    session.wait_for_text("A backend answers at", WAIT);
    let shown = flat(&session);
    assert!(
        shown.contains(&format!(
            "A backend answers at {url}. If that is the one you meant, /login {url} connects to it."
        )),
        "{shown}"
    );
    assert!(
        shown.contains("Cannot reach http://127.0.0.1:1 (from the saved login)"),
        "{shown}"
    );
    session.wait_for_text("Waiting for the backend", WAIT);
    assert_eq!(session.emu().count("disconnected"), 1, "nothing answers");
    // It was asked whether it is up and told nothing.
    let asked = other.requests();
    assert_eq!(asked.len(), 1, "{asked:?}");
    assert_eq!(
        (asked[0].method.as_str(), asked[0].path.as_str()),
        ("GET", "/health")
    );
    assert_eq!(asked[0].header("authorization"), None);
    assert!(!format!("{:?}", asked[0]).contains(SAVED));

    // Doing what the hint says connects there.
    session.send(format!("/login {url}\r").as_bytes());
    session.wait_for_text(&format!("Connected to {url} as default."), WAIT);
    session.wait_for_text(READY, WAIT);
    leave(session);
}

#[test]
fn a_launch_that_ends_for_its_address_names_the_other_backend_under_the_error() {
    // The address is this run's own, so the launch does not wait for it.
    let other = MockBackend::start();
    let _feed = serve(&other);
    let url = other.base_url().replace("localhost", "127.0.0.1");
    let port = url.rsplit(':').next().expect("a port").to_owned();
    let test = "offline-exit-hint";
    save_login(&fresh_home(test), "http://127.0.0.1:1");
    let session = start(
        test,
        "--api-url http://127.0.0.1:1",
        &[("API_PORT", &port), ("NYMERIA_CLI_API_KEY", TOKEN)],
        160,
        30,
    );
    session.wait_for_text("exit=1", WAIT);
    assert_restored(&session);
    let after = support::after_the_shell_line(&session);
    let error = after
        .iter()
        .position(|line| {
            line.starts_with("Error: Cannot reach http://127.0.0.1:1 (set by --api-url)")
        })
        .unwrap_or_else(|| panic!("no error in {after:#?}"));
    assert_eq!(
        after[error + 1],
        format!("A backend answers at {url}. If that is the one you meant, pass --api-url {url}."),
        "{after:#?}"
    );
    assert_eq!(after[error + 2], "exit=1");
    let asked = other.requests();
    assert_eq!(asked.len(), 1, "{asked:?}");
    assert_eq!(asked[0].path, "/health");
    assert_eq!(asked[0].header("authorization"), None);
}

#[test]
fn a_backend_that_answers_with_a_failure_reads_api_error_until_it_is_up() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/health",
        Reply::raw(502, "text/html", "<html>Bad Gateway"),
    );
    let test = "offline-api-error";
    let home = fresh_home(test);
    save_login(&home, &backend.base_url());
    let session = start(test, "", &[], 120, 30);
    session.wait_for_text("Waiting for the backend", WAIT);
    session.wait_for_text("api error", WAIT);
    assert_eq!(session.emu().count("disconnected"), 0);
    backend.respond("GET", "/health", Reply::json(200, HEALTH));
    session.wait_for_text(READY, WAIT);
    session.wait_for("the error gone", WAIT, |emu| emu.count("api error") == 0);
    leave(session);
}

#[test]
fn a_session_whose_backend_goes_behind_a_failing_proxy_reads_api_error() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    let test = "offline-feed-error";
    fresh_home(test);
    let session = support::start_connected(test, &backend, "-r thread-1", 120, 30);
    session.wait_for_text(READY, WAIT);
    let stopped = || Reply::raw(502, "text/html", "<html>Bad Gateway");
    backend.respond("GET", "/autonomous/stream", stopped());
    feed.cut();
    session.wait_for("api error on the bar", WAIT, |emu| {
        let screen = emu.screen_text().join("\n");
        screen.contains("api error") && !screen.contains("disconnected")
    });
    let back = LiveStream::new();
    backend.respond("GET", "/autonomous/stream", Reply::live(&back));
    session.wait_for("the error gone", WAIT, |emu| {
        let screen = emu.screen_text().join("\n");
        screen.contains("| api ") && !screen.contains("api error")
    });
    leave(session);
}

#[test]
fn help_without_a_connection_comes_from_the_catalog_kept_on_disk() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let url = backend.base_url();
    let catalog = json!([
        {"id": "thread.create", "path": ["thread", "create"], "usage": "/thread create [title]",
         "description": "Create a new thread", "category": "Thread", "execution_kind": "command"},
        {"id": "think", "path": ["think"], "usage": "/think [on|off]",
         "description": "Set reasoning", "category": "LLM", "execution_kind": "command"},
    ]);
    backend.respond("GET", "/commands", Reply::json(200, catalog.to_string()));
    let test = "offline-help";
    let home = fresh_home(test);
    let connected = [
        ("NYMERIA_API_URL", url.as_str()),
        ("NYMERIA_CLI_API_KEY", TOKEN),
    ];
    let session = start(test, "", &connected, 120, 40);
    session.wait_for_text(READY, WAIT);
    let kept = home.join("nym_catalog.json");
    session.wait_for("the catalog on disk", WAIT, |_| kept.exists());
    leave(session);

    // The same address with no token: not connected, and the commands are
    // asked of nobody.
    let before = backend.requests().len();
    let mut session = start(test, "", &[("NYMERIA_API_URL", url.as_str())], 120, 40);
    session.wait_for_text("Not signed in to", WAIT);
    session.send(b"/help\r");
    session.wait_for_text("list kept from the last connection", WAIT);
    {
        let emu = session.emu();
        let thread = emu
            .all_text()
            .into_iter()
            .find(|line| line.contains("/copy"));
        let thread = thread.expect("the Thread line");
        assert!(thread.contains("/thread"), "{thread}");
        assert!(emu.count("/think") >= 1);
        assert_eq!(emu.count("Enter sends;"), 0, "the commands, not the keys");
    }
    session.send(b"/help all llm\r");
    session.wait_for_text("Set reasoning", WAIT);
    let asked: Vec<String> = backend.requests()[before..]
        .iter()
        .map(|request| request.path.clone())
        .collect();
    assert_eq!(asked, ["/health"]);
    leave(session);
}

#[test]
fn a_token_that_dies_under_a_session_is_named_as_the_trouble_with_what_to_do() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let url = backend.base_url();
    let refused = || Reply::json(401, r#"{"detail": "Invalid API key"}"#);
    backend.respond("POST", "/commands/execute", refused());
    backend.respond("POST", "/chat", refused());
    let test = "offline-dead-token";
    fresh_home(test);
    let mut session = support::start_connected(test, &backend, "-r thread-1", 160, 40);
    session.wait_for_text(READY, WAIT);
    let said = format!(
        "{url} rejected the token (HTTP 401: Invalid API key): it has probably expired or been \
         revoked. Run /login in nym with a new one"
    );
    session.send(b"/model list\r");
    session.wait_for_text("The command could not be run", WAIT);
    let shown = flat(&session);
    assert!(
        shown.contains(&format!("The command could not be run: {said}")),
        "{shown}"
    );
    // A message says the same.
    session.send(b"hello\r");
    session.wait_for("the message's answer", WAIT, |emu| {
        emu.count("rejected the token") == 2
    });
    assert_eq!(
        flat(&session).matches(&said).count(),
        2,
        "{}",
        flat(&session)
    );

    // `/doctor api` says which token that is, never the token.
    session.send(b"\x15/doctor api\r");
    session.wait_for_text("Token from", WAIT);
    let shown = flat(&session);
    assert!(
        shown.contains("Address from NYMERIA_API_URL Token from NYMERIA_CLI_API_KEY "),
        "{shown}"
    );
    assert!(!shown.contains(TOKEN), "{shown}");
    session.send(b"\x15");
    leave(session);
}
