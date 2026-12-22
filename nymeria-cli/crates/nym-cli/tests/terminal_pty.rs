//! What the terminal's own environment decides, with the real binary in a
//! pseudo-terminal: that each variable reaches the session. What each means
//! is `nym-term`'s to test (`caps.rs`).

#![cfg(unix)]

mod support;

use std::collections::BTreeSet;
use std::time::{Duration, Instant};

use nym_testkit::backend::{EventScript, LiveStream, MockBackend, Reply};
use nym_testkit::emu::Emu;
use serde_json::json;
use support::{READY, TOKEN, WAIT, assert_restored, fresh_home, serve, start};

/// What stands before the activity word on the status bar: the spinner.
fn before_the_activity(emu: &Emu) -> Option<String> {
    emu.screen_text()
        .iter()
        .find_map(|row| Some(row.split_once("Formulating")?.0.trim().to_owned()))
}

/// Watches the spinner of a turn that waits, in a session started with
/// `arguments` and `NYMERIA_CLI_ANIMATION` set to `animation`: it turns, or
/// it does not (LF38, on the session itself).
fn spinner(test: &str, arguments: &str, animation: &str, turns: bool) {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let stream = LiveStream::new();
    backend.respond("POST", "/chat", Reply::live(&stream));
    let _ = fresh_home(test);
    let url = backend.base_url();
    let mut session = start(
        test,
        arguments,
        &[
            ("NYMERIA_API_URL", &url),
            ("NYMERIA_CLI_API_KEY", TOKEN),
            ("NYMERIA_CLI_ANIMATION", animation),
        ],
        100,
        24,
    );
    session.wait_for_text(READY, WAIT);
    session.send(b"go\r");
    session.wait_for("a turn that waits", WAIT, |emu| {
        before_the_activity(emu).is_some()
    });
    let started = Instant::now();
    let mut seen = BTreeSet::new();
    // A turning spinner is waited for; a still one is watched for longer
    // than many of its ticks.
    while started.elapsed() < if turns { WAIT } else { Duration::from_secs(2) } {
        seen.extend(before_the_activity(&session.emu()));
        if turns && seen.len() > 3 {
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    assert_eq!(seen.len() > 1, turns, "{test}: {seen:?}");
    session.signal_children("TERM");
    session.wait_for_text("exit=143", WAIT);
    assert_restored(&session);
}

#[test]
fn the_spinner_turns() {
    spinner("spin-default", "-r thread-1", "", true);
}

#[test]
fn the_animation_variable_stops_the_spinner() {
    spinner("spin-variable", "-r thread-1", "0", false);
}

#[test]
fn the_no_animation_flag_stops_the_spinner() {
    spinner("spin-flag", "-r thread-1 --no-animation", "", false);
}

#[test]
fn a_link_shows_its_address_where_gnu_screen_would_drop_the_link() {
    // D178. Screen is started from a terminal that shows links, whose
    // variables it hands on.
    let link = "\u{1b}]8;;https://example.com/notes";
    for (test, term, sty, shown) in [
        ("link-kitty", "xterm-kitty", "", "Read the notes."),
        (
            "link-screen",
            "screen-256color",
            "1234.pts-0.host",
            "Read the notes (https://example.com/notes).",
        ),
    ] {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        let payload = |value: serde_json::Value| value.to_string();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(
                EventScript::new()
                    .payload(
                        Duration::ZERO,
                        payload(json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})),
                    )
                    .payload(
                        Duration::ZERO,
                        payload(json!({"type": "response", "content": "Read [the notes](https://example.com/notes).", "thread_id": "thread-1", "seq": 2})),
                    )
                    .payload(
                        Duration::ZERO,
                        payload(json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 3})),
                    ),
            ),
        );
        let _ = fresh_home(test);
        let url = backend.base_url();
        let mut session = start(
            test,
            "-r thread-1",
            &[
                ("TERM", term),
                ("STY", sty),
                ("KITTY_WINDOW_ID", "1"),
                ("COLORTERM", "truecolor"),
                ("NYMERIA_API_URL", &url),
                ("NYMERIA_CLI_API_KEY", TOKEN),
            ],
            100,
            24,
        );
        session.wait_for_text(READY, WAIT);
        session.send(b"where?\r");
        session.wait_for_text(shown, WAIT);
        support::wait_at_rest(&session);
        session.send(b"\x04");
        session.wait_for_text("exit=0", WAIT);
        assert_restored(&session);
        let raw = String::from_utf8_lossy(session.emu().raw()).into_owned();
        let screen = !sty.is_empty();
        assert_eq!(raw.contains(link), !screen, "{test}");
        // Screen drops 24-bit colors too: there the 256 are used.
        assert_eq!(raw.contains("38;2;"), !screen, "{test}");
        assert!(raw.contains("38;5;"), "{test}");
    }
}
