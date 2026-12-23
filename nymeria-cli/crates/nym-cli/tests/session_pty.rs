//! Launching the interactive session of the real binary in a pseudo-terminal,
//! against the mock backend: connecting, opening a thread, and leaving. The
//! welcome, the history and a status bar until the user leaves, through a
//! resize; and of `PLAN.md` section 6, EB5 (a launch that sends nothing
//! creates nothing), EB6 (a backend that is not there yet is waited for), EB7
//! (an explicit token that is refused ends the launch), EB41 and EB42 (every
//! exit restores the terminal, leaves no footer and ends with the resume
//! hint). Chatting is in `chat_pty.rs`.

#![cfg(unix)]

mod support;

use std::time::Duration;

use nym_testkit::backend::{MockBackend, Reply};
use nym_testkit::corpus;
use nym_testkit::pty::PtySession;
use nym_testkit::script::install_command;
use support::{
    READY, TOKEN, WAIT, after_the_shell_line, assert_restored, fresh_home, home, reply_rows, serve,
    start, start_connected, start_line, writes,
};

#[test]
fn resuming_a_thread_shows_the_welcome_its_history_and_a_status_bar_until_quit() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start_connected("resume", &backend, "-r fixture", 80, 30);
    session.wait_for_text(READY, WAIT);
    {
        let emu = session.emu();
        let screen = emu.screen_text().join("\n");
        drop(emu);
        assert_eq!(
            reply_rows(&session),
            1,
            "the reply is printed once:\n{screen}"
        );
        let emu = session.emu();
        assert!(
            screen.contains("Reply with exactly this sentence"),
            "the user's message is shown:\n{screen}"
        );
        assert!(
            screen
                .lines()
                .any(|line| line.contains("Thread") && line.contains("Fixture notes · thread-1")),
            "the welcome panel names the thread:\n{screen}"
        );
        assert!(
            screen.contains("Owner"),
            "the welcome names the user:\n{screen}"
        );
        assert!(!emu.alt_screen() && !emu.mouse_reporting());
        // The shell's earlier line was not disturbed.
        assert_eq!(emu.count("before the client"), 1);
    }
    // It stays: nothing ends it but the user.
    std::thread::sleep(Duration::from_millis(400));
    assert_eq!(session.emu().count("exit="), 0);

    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    let lines = after_the_shell_line(&session);
    let hint = lines
        .iter()
        .position(|line| line == "Resume with: nym -r thread-1")
        .unwrap_or_else(|| panic!("no resume hint in {lines:#?}"));
    assert_eq!(
        lines[hint + 1],
        "exit=0",
        "the hint is the client's last line: {lines:#?}"
    );
    assert_eq!(
        reply_rows(&session),
        1,
        "the transcript stays in scrollback"
    );

    // EB5: reading a thread writes nothing, and claims nothing.
    assert!(writes(&backend).is_empty(), "{:?}", writes(&backend));
    assert!(backend.requests().iter().all(|r| !r.path.contains("claim")));
}

#[test]
fn a_bare_launch_connects_shows_the_welcome_and_asks_only_who_it_is() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start_connected("bare", &backend, "", 80, 24);
    session.wait_for_text(READY, WAIT);
    assert!(session.emu().screen_text().join("\n").contains("Owner"));
    // The feed and the command catalog are asked for beside the launch: let
    // both reach the backend before leaving, or the list below is short.
    let asked = |path: &str| {
        backend
            .requests()
            .iter()
            .any(|request| request.path == path)
    };
    support::wait_until("the feed and the catalog asked for", || {
        asked("/autonomous/stream") && asked("/commands")
    });
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    // No thread was on screen, so there is nothing to resume.
    assert_eq!(session.emu().count("Resume with"), 0);

    let mut paths: Vec<String> = backend.requests().into_iter().map(|r| r.path).collect();
    // It asks who it is and about the account, then reads the command
    // catalog and listens to the account's feed, in either order; it creates
    // nothing (EB5).
    paths[3..].sort();
    assert_eq!(
        paths,
        [
            "/health",
            "/me",
            "/overview",
            "/autonomous/stream",
            "/commands"
        ]
    );
    assert!(writes(&backend).is_empty(), "{:?}", writes(&backend));
    // This backend is older than `GET /overview`: no counts, no warning.
    let all = session.emu().all_text().join("\n");
    assert_eq!(
        session
            .emu()
            .count("A new thread starts with your first message."),
        1,
        "{all}"
    );
    for absent in ["Thread", "Model", "Todos", "Warning"] {
        assert!(!all.contains(&format!("  {absent} ")), "{absent}: {all}");
    }
}

#[test]
fn a_bare_launch_shows_the_account_and_a_way_to_begin() {
    // R1: the account's facts and the default model, before any thread is
    // there, and still nothing but reads.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/overview",
        Reply::json(
            200,
            include_str!("../../nym-render/tests/fixtures/account_overview.json"),
        ),
    );
    let session = start_connected("account", &backend, "", 100, 45);
    session.wait_for_text(READY, WAIT);
    let all = session.emu().all_text().join("\n");
    for shown in [
        "Provider   cliproxy Claude",
        "Tools      23 tools",
        "Threads    42 · 1 working now",
        "Todos      4 open · next: Draft supplier scorecard",
        "Triggers   1 on",
        "User       Ada · admin",
        "A new thread starts with your first message.",
    ] {
        assert!(all.contains(shown), "{shown:?} in {all}");
    }
    assert!(!all.contains("  Thread "), "no thread is named: {all}");
    assert!(!all.contains("Context"), "{all}");
    // Once in the panel, once in the bar.
    assert_eq!(session.emu().count("claude-opus-5-5"), 2, "{all}");
    support::leave(session);
    assert!(writes(&backend).is_empty(), "{:?}", writes(&backend));
}

#[test]
fn an_account_that_cannot_be_read_is_a_warning_and_the_session_goes_on() {
    // R2.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/overview",
        Reply::json(500, r#"{"detail": "overview exploded"}"#),
    );
    let mut session = start_connected("account-fails", &backend, "", 100, 45);
    session.wait_for_text(READY, WAIT);
    let all = session.emu().all_text().join("\n");
    assert!(
        all.contains("could not read the account: HTTP 500: overview exploded"),
        "{all}"
    );
    assert!(all.contains("Owner") && !all.contains("Threads"), "{all}");
    session.send(b"a draft");
    session.wait_for_text("a draft", WAIT);
    session.send(b"\x15");
    support::leave(session);
}

#[test]
fn continue_opens_the_most_recent_thread_and_ctrl_c_does_not_leave() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/threads",
        Reply::json(
            200,
            r#"{"threads": [
                {"thread_id": "older", "title": "Older", "updated_at": "2026-01-01T00:00:00+00:00"},
                {"thread_id": "thread-1", "title": "Fixture notes", "updated_at": "2026-01-02T00:00:00+00:00"}
            ]}"#,
        ),
    );
    let mut session = start_connected("continue", &backend, "-c", 80, 30);
    session.wait_for_text(READY, WAIT);
    assert_eq!(reply_rows(&session), 1);
    // Ctrl+C clears the draft and never ends the session.
    session.send(b"a draft");
    session.wait_for_text("a draft", WAIT);
    session.send(b"\x03");
    session.wait_for("the draft is cleared", WAIT, |emu| {
        emu.count("a draft") == 0
    });
    session.send(b"\x03");
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(session.emu().count("exit="), 0);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    assert_eq!(session.emu().count("Resume with: nym -r thread-1"), 1);
}

#[test]
fn a_terminate_signal_restores_the_terminal_and_still_prints_the_hint() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start_connected("terminate", &backend, "-r thread-1", 80, 30);
    session.wait_for_text(READY, WAIT);
    session.signal_children("TERM");
    session.wait_for_text("exit=143", WAIT);
    assert_restored(&session);
    let lines = after_the_shell_line(&session);
    let hint = lines
        .iter()
        .position(|line| line == "Resume with: nym -r thread-1")
        .unwrap_or_else(|| panic!("no resume hint in {lines:#?}"));
    assert_eq!(lines[hint + 1], "exit=143", "{lines:#?}");
    let _ = &mut session;
}

#[test]
fn a_resize_keeps_the_history_and_a_bar_that_fits() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start_connected("resize", &backend, "-r thread-1", 100, 30);
    session.wait_for_text(READY, WAIT);
    for (columns, rows) in [(90, 30), (72, 28), (60, 24), (48, 20)] {
        session.resize(columns, rows);
        std::thread::sleep(Duration::from_millis(40));
    }
    // The window held still: the session repaints at the new width, the
    // composer's rules as wide as the window.
    std::thread::sleep(Duration::from_millis(600));
    session.wait_for("a composer 48 columns wide", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|line| line.trim_end() == "─".repeat(48))
    });
    assert!(reply_rows(&session) >= 1);
    {
        let emu = session.emu();
        for line in emu.screen_text() {
            assert!(line.trim_end().chars().count() <= 48, "{line:?}");
        }
    }
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
}

#[test]
fn a_thread_that_does_not_resolve_ends_the_launch_with_the_reason() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start_connected("no-match", &backend, "-r zzz", 80, 24);
    session.wait_for_text("exit=1", WAIT);
    assert_restored(&session);
    assert_eq!(session.emu().count("Error: No thread matching \"zzz\"."), 1);
    assert!(writes(&backend).is_empty());
    let _ = &mut session;
}

#[test]
fn an_explicit_token_the_backend_refuses_ends_the_launch_with_the_servers_reason() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/me",
        Reply::json(401, r#"{"detail": "Invalid API key"}"#),
    );
    let arguments = format!("--api-url {} --api-key nym_wrong_key", backend.base_url());
    let mut session = start("rejected", &arguments, &[], 100, 24);
    session.wait_for_text("exit=1", WAIT);
    assert_restored(&session);
    // Joined without breaks: the terminal wraps the long line.
    let all = session.emu().all_text().join("");
    assert!(all.contains("Error: "), "{all}");
    assert!(all.contains("Invalid API key"), "{all}");
    assert!(all.contains("Check its value."), "{all}");
    // The refused token itself is never shown.
    assert!(!all.contains("nym_wrong_key"), "{all}");
    let _ = &mut session;
}

#[test]
fn a_saved_login_whose_backend_is_down_waits_and_connects_when_it_appears() {
    // A port nothing listens on yet.
    let port = {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind");
        listener.local_addr().expect("address").port()
    };
    let test = "appears";
    std::fs::write(
        fresh_home(test).join("cli.json"),
        format!(
            r#"{{"version": 1, "active_profile": "default", "profiles": {{"default": {{"api_url": "http://127.0.0.1:{port}", "api_key": "{TOKEN}", "user_id": "default"}}}}}}"#
        ),
    )
    .expect("write the saved login");

    let mut session = start(test, "-r thread-1", &[], 90, 30);
    session.wait_for_text("disconnected", WAIT);
    session.wait_for_text("Trying again; you can type meanwhile.", WAIT);
    // Long enough for it to have tried again at least once.
    std::thread::sleep(Duration::from_millis(2600));
    assert_eq!(session.emu().count("exit="), 0, "it did not give up");

    // The backend appears; nobody touches the client.
    let backend = MockBackend::start_on(port);
    let _feed = serve(&backend);
    session.wait_for_text(READY, WAIT);
    assert_eq!(reply_rows(&session), 1);
    {
        let emu = session.emu();
        // Said once, however many times it tried.
        assert_eq!(
            emu.count("Trying again; you can type meanwhile."),
            1,
            "{}",
            emu.all_text().join("\n")
        );
    }
    assert_eq!(
        backend.requests()[0].header("authorization"),
        Some(format!("Bearer {TOKEN}").as_str())
    );
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    assert!(writes(&backend).is_empty());
}

#[test]
fn a_history_that_cannot_be_read_ends_the_launch_with_the_reason() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::json(500, r#"{"detail": "checkpoint store is locked"}"#),
    );
    let mut session = start_connected("no-history", &backend, "-r thread-1", 100, 24);
    session.wait_for_text("exit=1", WAIT);
    assert_restored(&session);
    let all = session.emu().all_text().join("");
    assert!(
        all.contains("Error: Could not open thread thread-1: ")
            && all.contains("checkpoint store is locked"),
        "{all}"
    );
    assert_eq!(session.emu().count("Resume with"), 0);
    let _ = &mut session;
}

#[test]
fn an_old_backend_is_shown_with_one_warning_above_the_thread() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, r#"{"status": "ok", "version": "0.1.0"}"#),
    );
    let mut session = start_connected("old-backend", &backend, "-r thread-1", 100, 40);
    session.wait_for_text(READY, WAIT);
    assert_eq!(session.emu().count("The backend runs 0.1.0, older than"), 1);
    assert_eq!(reply_rows(&session), 1);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    // What it said stays in scrollback with the transcript.
    assert_eq!(session.emu().count("The backend runs 0.1.0, older than"), 1);
}

#[test]
fn without_a_login_or_a_way_to_get_one_it_says_how_to_sign_in_and_stays() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start(
        "signed-out",
        "",
        &[("NYMERIA_API_URL", &backend.base_url())],
        100,
        24,
    );
    session.wait_for_text("Not signed in to http://127.0.0.1", WAIT);
    session.wait_for_text("was not found", WAIT);
    session.wait_for_text("disconnected", WAIT);
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(session.emu().count("exit="), 0);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    let asked: Vec<String> = backend.requests().into_iter().map(|r| r.path).collect();
    assert_eq!(asked, ["/health"], "nothing is asked without a token");
}

#[test]
fn without_a_token_a_backend_on_this_machine_is_signed_in_to_through_the_install() {
    use std::os::unix::fs::PermissionsExt as _;
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let test = "local-sign-in";
    let home = fresh_home(test);
    // A stand-in for the install's `nymeria` command.
    let helper = home.join("nymeria");
    install_command(&helper, "echo nym_from_this_install_0123456789");

    let mut session = start(
        test,
        "-r thread-1",
        &[
            ("NYMERIA_API_URL", &backend.base_url()),
            ("NYMERIA_CLI_HELPER", helper.to_str().expect("a UTF-8 path")),
        ],
        100,
        30,
    );
    session.wait_for_text(READY, WAIT);
    assert_eq!(reply_rows(&session), 1);
    {
        let emu = session.emu();
        let all = emu.all_text().join("\n");
        assert_eq!(emu.count("Signed in to the local backend"), 1, "{all}");
        assert!(
            !all.contains("nym_from_this_install"),
            "the token is never shown\n{all}"
        );
    }
    // The token in use is not a setting's: `/doctor` says whose it is.
    session.send(b"/doctor api\r");
    session.wait_for_text("Acting as", WAIT);
    let from = session.emu().all_text();
    let from = from.iter().find(|row| row.contains("Token from"));
    assert!(
        from.is_some_and(|row| row.trim_end().ends_with("this install's sign-in")),
        "{from:?}"
    );
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);

    // Everything after the health check carried the new token.
    let requests = backend.requests();
    assert_eq!(requests[0].path, "/health");
    assert!(requests.len() > 2);
    for request in &requests[1..] {
        assert_eq!(
            request.header("authorization"),
            Some("Bearer nym_from_this_install_0123456789"),
            "{}",
            request.path
        );
    }
    assert!(writes(&backend).is_empty());

    // The command was told which install, which backend and which login
    // file.
    let config = home.join("cli.json");
    let arguments = std::fs::read_to_string(home.join("nymeria.args")).expect("it ran");
    assert_eq!(
        arguments.lines().collect::<Vec<_>>(),
        [
            "--root",
            home.to_str().expect("a UTF-8 path"),
            "cli-token",
            "--api-url",
            backend.base_url().as_str(),
            "--cli-config",
            config.to_str().expect("a UTF-8 path"),
            "--user-id",
            "default",
        ]
    );
    // The login is saved for the next launch, readable by its owner only.
    let saved: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&config).expect("cli.json")).expect("JSON");
    let active = saved["active_profile"].as_str().expect("an active profile");
    assert_eq!(
        saved["profiles"][active]["api_key"],
        "nym_from_this_install_0123456789"
    );
    assert_eq!(
        saved["profiles"][active]["api_url"],
        backend.base_url().as_str()
    );
    let mode = std::fs::metadata(&config)
        .expect("metadata")
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o600);

    // The next launch uses the saved login and does not run the command.
    std::fs::remove_file(home.join("nymeria.args")).expect("remove the record");
    let mut again = start(
        test,
        "-r thread-1",
        &[("NYMERIA_CLI_HELPER", helper.to_str().expect("a UTF-8 path"))],
        100,
        30,
    );
    again.wait_for_text(READY, WAIT);
    assert_eq!(again.emu().count("Signed in to the local backend"), 0);
    again.send(b"\x04");
    again.wait_for_text("exit=0", WAIT);
    assert!(!home.join("nymeria.args").exists());
}

#[test]
fn the_welcome_and_the_bar_show_what_the_server_says_about_the_thread() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/threads/thread-1/overview",
        Reply::json(
            200,
            include_str!("../../nym-render/tests/fixtures/thread_overview.json"),
        ),
    );
    let mut session = start_connected("overview", &backend, "-r thread-1", 120, 40);
    session.wait_for_text(READY, WAIT);
    let all = session.emu().all_text().join("\n");
    // The panel: the thread as the server names it, its model and provider.
    assert!(all.contains("Analyst"), "{all}");
    assert!(all.contains("cliproxy Claude"), "{all}");
    // The server's own word for the thread and the user wins over what the
    // thread list and the sign-in said.
    assert!(!all.contains("Fixture notes"), "{all}");
    assert!(all.contains("Ada") && !all.contains("Owner"), "{all}");
    // The model: once in the panel, once in the bar.
    assert_eq!(session.emu().count("claude-opus-5-5"), 2, "{all}");
    // The bar is the row right above the composer's top rule.
    let rows = after_the_shell_line(&session);
    let rule = rows
        .iter()
        .rposition(|row| row.starts_with("─") && row.chars().all(|c| c == '─'))
        .unwrap_or_else(|| panic!("no composer in {rows:#?}"));
    let bar = &rows[rule - 3];
    assert!(
        bar.starts_with("Ready"),
        "{:#?}",
        &rows[rule.saturating_sub(6)..]
    );
    assert!(
        bar.contains("Analyst") && bar.contains("claude-opus-5-5"),
        "{bar}"
    );
    // Reasoning and how full the context is against its compaction point.
    assert!(bar.contains("think high"), "{bar}");
    assert!(
        bar.contains("ctx 50%") && bar.contains("181k/360k"),
        "{bar}"
    );
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
}

#[test]
fn an_overview_that_cannot_be_read_is_a_warning_not_the_end() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/threads/thread-1/overview",
        Reply::json(500, r#"{"detail": "overview exploded"}"#),
    );
    let mut session = start_connected("overview-fails", &backend, "-r thread-1", 100, 30);
    session.wait_for_text(READY, WAIT);
    let all = session.emu().all_text().join("\n");
    assert_eq!(reply_rows(&session), 1, "{all}");
    assert!(all.contains("overview"), "{all}");
    // Still named, from the thread list, and still signed in as someone.
    assert!(all.contains("Fixture notes"), "{all}");
    assert!(all.contains("Owner"), "{all}");
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
}

/// `nym` with its standard streams as the shell line gives them, inside a
/// real terminal session (so a controlling terminal exists, as it does when
/// a person types this).
fn redirected(test: &str, redirection: &str) -> (PtySession, MockBackend) {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let _ = fresh_home(test);
    let session = start(
        test,
        &format!("-r thread-1 {redirection}"),
        &[
            ("NYMERIA_API_URL", &backend.base_url()),
            ("NYMERIA_CLI_API_KEY", TOKEN),
        ],
        100,
        24,
    );
    (session, backend)
}

#[test]
fn the_window_is_named_after_the_thread_and_the_shells_title_comes_back() {
    // TH09. The overview's title tries to end the title sequence and run
    // one of its own.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/threads/thread-1/overview",
        Reply::json(
            200,
            r#"{"thread": {"title": "Fixture\u0007\u001b]0;owned\u0007 notes"}}"#,
        ),
    );
    let mut session = start_connected("title", &backend, "-r thread-1", 100, 24);
    session.wait_for("the thread's title on the window", WAIT, |emu| {
        emu.title().as_deref() == Some("Fixture notes")
    });
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    let titles = session.emu().titles();
    assert!(
        !titles.iter().flatten().any(|title| title.contains("owned")),
        "{titles:?}"
    );

    // A new thread has no title of its own yet: the client's name.
    let session = start_connected("title-new", &backend, "", 100, 24);
    session.wait_for_text(READY, WAIT);
    session.wait_for("the client's name on the window", WAIT, |emu| {
        emu.title().as_deref() == Some("Nymeria")
    });
    session.signal_children("TERM");
    session.wait_for_text("exit=143", WAIT);
    assert_restored(&session);
}

#[test]
fn a_thread_the_overview_has_no_title_for_keeps_the_listed_one() {
    // What the server sends when it could not read the thread's part of the
    // overview (its defaults, and the part named as failed), and a title
    // with nothing in it to show.
    for (test, overview) in [
        (
            "title-failed-part",
            r#"{"thread": {"thread_id": "thread-1", "title": "New Chat", "title_source": "default"},
                "section_errors": {"thread": "timed out"}}"#,
        ),
        (
            "title-nothing-shows",
            r#"{"thread": {"title": "\u200b\u001b[31m"}}"#,
        ),
    ] {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        backend.respond(
            "GET",
            "/threads/thread-1/overview",
            Reply::json(200, overview),
        );
        let mut session = start_connected(test, &backend, "-r thread-1", 100, 24);
        session.wait_for("the listed title on the bar and the window", WAIT, |emu| {
            emu.title().as_deref() == Some("Fixture notes")
                && emu
                    .screen_text()
                    .iter()
                    .any(|row| row.starts_with("Ready | Fixture notes"))
        });
        session.send(b"\x04");
        session.wait_for_text("exit=0", WAIT);
        assert_restored(&session);
    }
}

#[test]
fn a_terminal_that_prints_title_sequences_is_never_sent_one() {
    // TH09: the Linux console and Emacs's term show them as text.
    for (test, term) in [("title-linux", "linux"), ("title-eterm", "eterm-color")] {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        let url = backend.base_url();
        let mut session = start(
            test,
            "-r thread-1",
            &[
                ("TERM", term),
                ("NYMERIA_API_URL", &url),
                ("NYMERIA_CLI_API_KEY", TOKEN),
            ],
            100,
            24,
        );
        session.wait_for_text(READY, WAIT);
        session.send(b"\x04");
        session.wait_for_text("exit=0", WAIT);
        assert_restored(&session);
        let emu = session.emu();
        assert_eq!(
            emu.titles(),
            vec![Some(support::SHELL_TITLE.to_owned())],
            "{test}: only the shell's own"
        );
        let raw = String::from_utf8_lossy(emu.raw());
        assert!(
            !raw.contains("\x1b[22;0t") && !raw.contains("\x1b[23;0t"),
            "{test}: no title stack either"
        );
    }
}

#[test]
fn a_dumb_or_unset_terminal_is_refused_before_anything_is_drawn() {
    // The shell line decides: an empty TERM and none at all are two things.
    let unset = "Error: TERM is not set, so the interactive session cannot be drawn here. Try \
                 `TERM=xterm-256color nym`, or `nym -m TEXT` to send one message.";
    let dumb = "Error: TERM is dumb, so the interactive session cannot be drawn here. `nym -m \
                TEXT` sends one message and `nym list` lists the threads.";
    for (test, environment, says) in [
        ("term-dumb", "TERM=dumb", dumb),
        ("term-unset", "-u TERM", unset),
        ("term-empty", "TERM=", unset),
    ] {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        let _ = fresh_home(test);
        let url = backend.base_url();
        let session = start_line(
            test,
            &format!("env {environment} {} -r thread-1", support::NYM),
            &[("NYMERIA_API_URL", &url), ("NYMERIA_CLI_API_KEY", TOKEN)],
            100,
            24,
        );
        // A usage error: the launch asked for what this terminal cannot do.
        session.wait_for_text("exit=2", WAIT);
        let emu = session.emu();
        let said = emu.copy_text();
        assert!(said.contains(says), "{test}: {said}");
        let raw = emu.raw();
        let find = |needle: &[u8]| {
            raw.windows(needle.len())
                .position(|window| window == needle)
                .expect("in the output")
        };
        let client = &raw[find(b"before the client") + 17..find(b"exit=2")];
        assert!(
            !client.contains(&0x1b),
            "{test}: nothing drawn, no mode switched: {:?}",
            String::from_utf8_lossy(client)
        );
        assert!(backend.requests().is_empty(), "{test}: nothing asked");
    }
}

#[test]
fn a_launch_without_a_terminal_says_that_whatever_term_is() {
    // A scheduled job or a service: no stream is a terminal, and TERM is
    // often not set either, which is not what is wrong.
    let backend = MockBackend::start();
    let home = fresh_home("no-terminal");
    for term in [None, Some(""), Some("dumb"), Some("xterm-256color")] {
        let mut command = support::command(&home);
        command
            .env("NYMERIA_API_URL", backend.base_url())
            .stdin(std::process::Stdio::null());
        if let Some(term) = term {
            command.env("TERM", term);
        }
        let output = command.output().expect("run nym");
        assert_eq!(
            (
                output.status.code(),
                String::from_utf8_lossy(&output.stderr).as_ref(),
                output.stdout.len()
            ),
            (
                Some(1),
                "Error: The interactive session needs a terminal on standard input and output. \
                 `nym -m TEXT` sends one message without one.\n",
                0
            ),
            "TERM {term:?}"
        );
    }
    assert!(backend.requests().is_empty(), "nothing asked");
}

#[test]
fn with_its_output_sent_to_a_file_it_says_so_and_draws_nothing_there() {
    let test = "to-a-file";
    let (session, backend) = redirected(test, "> \"$HOME/out.txt\"");
    session.wait_for_text("exit=1", WAIT);
    let all = session.emu().all_text().join("\n");
    assert!(
        all.contains("Error: The interactive session needs a terminal") && all.contains("-m"),
        "{all}"
    );
    assert_restored(&session);
    // Nothing was drawn into the file and nothing was asked of the backend.
    let written = std::fs::read(home(test).join("out.txt")).expect("the file the shell made");
    assert!(
        written.is_empty(),
        "{:?}",
        String::from_utf8_lossy(&written)
    );
    assert!(backend.requests().is_empty());
}

#[test]
fn with_its_output_piped_or_its_input_not_a_terminal_it_says_so() {
    for (test, redirection) in [("to-a-pipe", "| cat"), ("from-nothing", "< /dev/null")] {
        let (session, backend) = redirected(test, redirection);
        // The status after a pipe is the pipe's last command's; the message
        // is what matters.
        session.wait_for_text("The interactive session needs a terminal", WAIT);
        session.wait_for_text("exit=", WAIT);
        assert_restored(&session);
        assert!(backend.requests().is_empty(), "{test}");
    }
}

#[test]
fn quitting_before_the_thread_has_loaded_still_says_how_to_come_back() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::history_fixture(corpus::stream("resume-plain-reply"))
            .expect("the history fixture")
            .delay(Duration::from_secs(20)),
    );
    let mut session = start_connected("early-quit", &backend, "-r 'Fixture notes'", 100, 24);
    // Connected and waiting for the history.
    session.wait_for("the history request", WAIT, |_| {
        backend
            .requests()
            .iter()
            .any(|r| r.path.ends_with("/history"))
    });
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    let rows = after_the_shell_line(&session);
    let filled: Vec<&String> = rows.iter().filter(|row| !row.is_empty()).collect();
    // The reference as it was typed, quoted for the shell.
    assert!(
        filled
            .iter()
            .any(|row| row.as_str() == "Resume with: nym -r 'Fixture notes'"),
        "{rows:?}"
    );
    assert_restored(&session);
}
#[test]
fn the_welcome_names_the_backend_address_also_on_this_machine() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start_connected("address", &backend, "-r thread-1", 110, 40);
    session.wait_for_text(READY, WAIT);
    let all = session.emu().all_text().join("\n");
    // Several backends can run on one machine: the panel says which, and
    // how quickly it answered.
    let rows = session.emu().all_text();
    let row = rows
        .iter()
        .find(|row| row.contains(&format!("{} ·", backend.base_url())))
        .unwrap_or_else(|| panic!("no backend row\n{all}"));
    let after = row
        .split("api ok ")
        .nth(1)
        .unwrap_or_else(|| panic!("{row}"));
    let figure = after.split("ms").next().unwrap_or_default();
    assert!(
        !figure.is_empty() && figure.bytes().all(|b| b.is_ascii_digit()),
        "{row}"
    );
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
}
