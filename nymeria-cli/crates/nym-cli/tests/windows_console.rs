//! The real binary in a Windows console (a ConPTY), against the mock
//! backend. The other pseudo-terminal tests start it under `/bin/sh` and are
//! for Unix; these start it from a batch file, on the code page a console
//! opens with on most machines (437), which is not UTF-8.

#![cfg(windows)]

mod support;

use std::path::Path;
use std::time::{Duration, Instant};

use nym_testkit::backend::{EventScript, MockBackend, Reply};
use nym_testkit::corpus;
use nym_testkit::pty::PtySession;
use serde_json::json;
use support::{
    IDLE_BAR, ISOLATION, NYM, READY, REPLY, SHELL_TITLE, TOKEN, WAIT, chat_messages, composer_of,
    composer_text, fresh_home, serve, wait_at_rest,
};

/// Starts `nym <arguments>` connected to `backend` from a batch file that
/// first prints a line of its own, and afterwards the exit status and the
/// console's code page.
fn start(test: &str, backend: &MockBackend, arguments: &str) -> PtySession {
    let home = fresh_home(&format!("windows-{test}"));
    let batch = home.join("start.cmd");
    std::fs::write(
        &batch,
        format!(
            "@echo off\r\nchcp 437 >nul\r\necho before the client\r\n\"{NYM}\" {arguments}\r\n\
             echo exit=%errorlevel%\r\nchcp\r\n"
        ),
    )
    .expect("write the batch file");
    let batch = batch.to_str().expect("a UTF-8 path");
    start_program(&home, backend, "cmd.exe", &["/C", batch])
}

/// Starts `program`, which runs `nym` connected to `backend` with `home`
/// for everything it keeps.
fn start_program(
    home: &Path,
    backend: &MockBackend,
    program: &str,
    arguments: &[&str],
) -> PtySession {
    let text = |path: &Path| path.to_str().expect("a UTF-8 path").to_owned();
    let (home_text, config) = (text(home), text(&home.join("cli.json")));
    let url = backend.base_url();
    let mut environment = vec![
        ("HOME", home_text.as_str()),
        ("USERPROFILE", home_text.as_str()),
        ("NYMERIA_PROJECT_ROOT", home_text.as_str()),
        ("NYMERIA_CLI_CONFIG", config.as_str()),
        ("NYMERIA_API_URL", url.as_str()),
        ("NYMERIA_CLI_API_KEY", TOKEN),
        ("NYM_CLIPBOARD", "terminal"),
    ];
    environment.extend(ISOLATION);
    let mut session = PtySession::spawn(program, arguments, &environment, 100, 30);
    // A console made to take over a terminal's screen first asks where the
    // cursor is, and starts nothing until it is told.
    session.wait_for("the console's question", WAIT, |emu| {
        !emu.replies().is_empty()
    });
    let answers = session.emu().replies().concat();
    session.send(answers.as_bytes());
    session
}

#[test]
fn text_beyond_ascii_is_drawn_as_itself_whatever_the_code_page() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start("text", &backend, "-r thread-1");
    session.wait_for_text(REPLY, WAIT);
    wait_at_rest(&session);
    {
        let emu = session.emu();
        let screen = emu.screen_text();
        let shown = screen.join("\n");
        assert!(
            screen.iter().any(|row| row.trim_end() == "─".repeat(100)),
            "the composer's rule is one full row:\n{shown}"
        );
        assert!(shown.contains('›'), "the prompt mark:\n{shown}");
        assert_eq!(emu.count("Γ"), 0, "UTF-8 read as code page 437:\n{shown}");
    }
    session.send("naïve 日本 🦀".as_bytes());
    session.wait_for("the typed text", WAIT, |emu| emu.count("naïve 日本 🦀") > 0);
    assert_eq!(composer_text(&session), "› naïve 日本 🦀");
}

#[test]
fn a_session_draws_its_welcome_and_leaves_the_console_as_it_was() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start("leave", &backend, "");
    session.wait_for_text(READY, WAIT);
    wait_at_rest(&session);
    assert!(session.emu().count("⣿") > 0, "the welcome panel's picture");
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    session.wait_for_text(": 437", WAIT);
    let emu = session.emu();
    let all = emu.all_text().join("\n");
    assert!(emu.cursor_visible() && emu.autowrap(), "{all}");
    assert_eq!(emu.count(IDLE_BAR), 0, "the status bar is erased:\n{all}");
    assert_eq!(emu.count("before the client"), 1, "{all}");
    assert!(chat_messages(&backend).is_empty());
}

/// A whole short turn that says `content`.
fn turn(content: &str) -> Reply {
    let event = |value: serde_json::Value| (Duration::ZERO, value.to_string());
    let events = [
        event(
            json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1}),
        ),
        event(json!({"type": "response", "content": content, "thread_id": "thread-1", "seq": 2})),
        event(json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 3})),
    ];
    Reply::events(
        events
            .into_iter()
            .fold(EventScript::new(), |script, (after, payload)| {
                script.payload(after, payload)
            }),
    )
}

#[test]
fn a_paste_of_several_lines_sends_nothing_and_then_goes_out_whole() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", "/chat", turn("Got the paste."));
    let mut session = start("paste", &backend, "-r thread-1");
    session.wait_for_text(READY, WAIT);
    wait_at_rest(&session);
    // What Windows Terminal types for a paste: carriage returns, whatever
    // line breaks the text had. The console passes on a symbol no key
    // makes as an Alt code.
    session.send("first line\r\rthird – línea “𝑥” → 日本 🦀…\r  indented".as_bytes());
    session.wait_for_text("indented", WAIT);
    assert_eq!(
        composer_text(&session),
        "› first line\n\n  third – línea “𝑥” → 日本 🦀…\n    indented"
    );
    assert!(chat_messages(&backend).is_empty(), "nothing was sent");
    session.send(b"\r");
    session.wait_for_text("Got the paste.", WAIT);
    assert_eq!(
        chat_messages(&backend),
        ["first line\n\nthird – línea “𝑥” → 日本 🦀…\n  indented"]
    );
}

#[test]
fn a_long_paste_is_one_label_and_goes_out_whole() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", "/chat", turn("Read it all."));
    let mut session = start("long-paste", &backend, "-r thread-1");
    session.wait_for_text(READY, WAIT);
    wait_at_rest(&session);
    let lines: Vec<String> = (1..=120)
        .map(|line| format!("line {line:03} {}", "x".repeat(50)))
        .collect();
    session.send(lines.join("\r").as_bytes());
    session.wait_for_text("120 lines]", WAIT);
    assert!(chat_messages(&backend).is_empty(), "nothing was sent");
    session.send(b"\r");
    session.wait_for_text("Read it all.", WAIT);
    assert_eq!(chat_messages(&backend), [lines.join("\n")]);
}

#[test]
fn ctrl_c_clears_the_draft_and_does_not_end_the_session() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start("ctrl-c", &backend, "-r thread-1");
    session.wait_for_text(READY, WAIT);
    wait_at_rest(&session);
    session.send(b"a draft");
    session.wait_for_text("a draft", WAIT);
    session.send(b"\x03");
    session.wait_for("the draft is cleared", WAIT, |emu| {
        emu.count("a draft") == 0
    });
    session.send(b"\x03");
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(session.emu().count("exit="), 0);
    session.send(b"still here");
    session.wait_for_text("still here", WAIT);
}

#[test]
fn a_resized_window_gets_a_composer_as_wide_as_it_is() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start("resize", &backend, "-r thread-1");
    session.wait_for_text(READY, WAIT);
    wait_at_rest(&session);
    for (columns, rows) in [(90, 30), (72, 28), (60, 24)] {
        session.resize(columns, rows);
        std::thread::sleep(Duration::from_millis(40));
    }
    session.wait_for("a composer 60 columns wide", WAIT, |emu| {
        let screen = emu.screen_text();
        let rules = screen.iter().filter(|row| row.trim_end() == "─".repeat(60));
        rules.count() >= 2 && screen.iter().any(|row| row.contains(IDLE_BAR))
    });
    assert!(session.emu().count(REPLY) >= 1);
}

fn wait_for_title(session: &PtySession, title: &str) {
    session.wait_for(&format!("the window named {title}"), WAIT, |emu| {
        emu.title().as_deref() == Some(title)
    });
}

#[test]
fn the_window_is_named_after_the_open_thread_through_a_rename_and_a_switch() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    backend.respond(
        "GET",
        "/commands",
        Reply::json(200, corpus::json("commands/catalog-admin.json").to_string()),
    );
    backend.respond(
        "GET",
        "/threads/thread-2/history",
        Reply::history_fixture(corpus::stream("resume-plain-reply")).expect("the history fixture"),
    );
    backend.respond(
        "GET",
        "/threads/thread-2/overview",
        Reply::json(200, r#"{"thread": {"title": "Zweiter – 二"}}"#),
    );
    let switched = corpus::json("forms/fixtures/hint-switch-thread.json")["response"].clone();
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(200, switched.to_string()),
    );
    let mut session = start("title", &backend, "-r thread-1");
    wait_for_title(&session, "Fixture notes");
    feed.send(
        json!({"type": "thread_updated", "thread_id": "thread-1", "title": "Renamed"}).to_string(),
    );
    wait_for_title(&session, "Renamed");
    wait_at_rest(&session);
    session.send(b"/thread switch thread-2");
    // Enter on its own: together they would be a paste (D139).
    session.wait_for("the command typed", WAIT, |emu| {
        composer_of(emu) == "› /thread switch thread-2"
    });
    session.send(b"\r");
    wait_for_title(&session, "Zweiter – 二");
    wait_at_rest(&session);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    let emu = session.emu();
    let left = emu.title().expect("the console names its window");
    assert!(
        !left.is_empty() && !left.contains("Zweiter"),
        "the title the console started with: {:?}",
        emu.titles()
    );
}

#[test]
fn a_new_thread_shows_the_clients_name_and_the_shell_gets_its_own_title_back() {
    let powershell = format!("$Host.UI.RawUI.WindowTitle = '{SHELL_TITLE}'");
    let cmd = format!("title {SHELL_TITLE}");
    let shells: [(&str, &str, &[&str], String); 2] = [
        (
            "powershell",
            "powershell.exe",
            &["-NoLogo", "-NoProfile", "-NoExit", "-Command", &powershell],
            format!("& '{NYM}'\r"),
        ),
        (
            "cmd",
            "cmd.exe",
            &["/Q", "/K", &cmd],
            format!("\"{NYM}\"\r"),
        ),
    ];
    for (name, program, arguments, line) in shells {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        let home = fresh_home(&format!("windows-title-{name}"));
        let mut session = start_program(&home, &backend, program, arguments);
        wait_for_title(&session, SHELL_TITLE);
        session.send(line.as_bytes());
        session.wait_for_text(READY, WAIT);
        wait_for_title(&session, "Nymeria");
        wait_at_rest(&session);
        session.send(b"\x04");
        wait_for_title(&session, SHELL_TITLE);
    }
}

#[test]
fn a_typed_key_is_on_screen_well_before_the_next_one() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start("typing", &backend, "-r thread-1");
    session.wait_for_text(READY, WAIT);
    wait_at_rest(&session);
    let mut typed = "› ".to_owned();
    let mut took = Vec::new();
    for key in "zqxjkvbzqxjkvbzqxjkv".chars() {
        typed.push(key);
        let pressed = Instant::now();
        session.send(key.to_string().as_bytes());
        while composer_of(&session.emu()) != typed {
            assert!(pressed.elapsed() < WAIT, "{typed} never shown");
            std::thread::sleep(Duration::from_millis(1));
        }
        took.push(pressed.elapsed());
        std::thread::sleep(Duration::from_millis(60));
    }
    // It is held 8 ms (D139). The system's own timers tick every 16 ms and
    // made that 17 to 35.
    took.sort();
    assert!(took[took.len() / 2] < Duration::from_millis(20), "{took:?}");
}
