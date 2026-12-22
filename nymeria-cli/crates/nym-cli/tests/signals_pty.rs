//! A signal ends the process, with the real binary in a pseudo-terminal
//! (D198): a session whose main thread is stuck is ended from outside it,
//! with the signal's status and the terminal put back; a session that is
//! not stuck leaves by its own way out and restores once; an interrupt
//! while another program has the terminal ends nothing, however long ago it
//! was. What a signal does to a turn, a pager or a status script is in
//! `chat_pty.rs`, `own_pty.rs` and `script_pty.rs`.

#![cfg(unix)]

mod support;

use std::path::Path;
use std::time::{Duration, Instant};

use nym_testkit::backend::{LiveStream, MockBackend, Reply};
use nym_testkit::pty::PtySession;
use nym_testkit::script::executable;
use rustix::process::{Pid, test_kill_process};
use serde_json::json;
use support::{
    IDLE_BAR, NYM, READY, SHELL_TITLE, TOKEN, WAIT, after_the_shell_line, assert_restored, block,
    fresh_home, get_stuck, leave, serve, start_line,
};

/// How long a session has to leave by itself (`signals.rs`).
const PATIENCE: Duration = Duration::from_secs(5);

/// A connected session on the fixture thread, at rest. Its process id is in
/// `$HOME/pid`.
fn open(test: &str, backend: &MockBackend, environment: &[(&str, &str)]) -> PtySession {
    let url = backend.base_url();
    let mut all = vec![
        ("NYMERIA_API_URL", url.as_str()),
        ("NYMERIA_CLI_API_KEY", TOKEN),
    ];
    all.extend_from_slice(environment);
    let line = format!("sh -c 'echo $$ > \"$HOME/pid\"; exec {NYM} -r thread-1'");
    let session = start_line(test, &line, &all, 80, 30);
    session.wait_for_text(READY, WAIT);
    support::wait_at_rest(&session);
    session
}

fn pid(home: &Path) -> Pid {
    let text = std::fs::read_to_string(home.join("pid")).expect("the client's process id");
    Pid::from_raw(text.trim().parse().expect("a number")).expect("a process id")
}

/// How often the client wrote `sequence`.
fn written(session: &PtySession, sequence: &str) -> usize {
    String::from_utf8_lossy(session.emu().raw())
        .matches(sequence)
        .count()
}

/// Puts the title and pasting back: once each time the terminal is restored.
const RESTORES: [&str; 2] = ["\x1b[23;0t", "\x1b[?2004l"];

#[test]
fn a_signal_ends_a_session_that_is_stuck_and_the_terminal_is_put_back() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let signals = [("TERM", 143), ("HUP", 129), ("INT", 130), ("QUIT", 131)];
    let mut sessions: Vec<_> = signals
        .iter()
        .map(|(signal, _)| {
            let test = format!("signal-stuck-{signal}");
            let home = fresh_home(&test);
            (open(&test, &backend, &[]), home)
        })
        .collect();
    for (session, home) in &mut sessions {
        get_stuck(session, home);
    }
    let sent = Instant::now();
    for ((session, _), (signal, _)) in sessions.iter().zip(signals) {
        session.signal_children(signal);
    }
    for ((session, _), (signal, status)) in sessions.iter().zip(signals) {
        session.wait_for_text(&format!("exit={status}"), WAIT);
        assert_restored(session);
        for sequence in RESTORES {
            assert_eq!(written(session, sequence), 1, "{signal}: {sequence:?}");
        }
    }
    assert!(sent.elapsed() >= PATIENCE, "it had its time to leave");
}

#[test]
fn a_session_that_is_not_stuck_leaves_by_its_own_way_out_and_restores_once() {
    for (signal, status) in [("TERM", 143), ("HUP", 129), ("INT", 130), ("QUIT", 131)] {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        let test = format!("signal-leaves-{signal}");
        let _ = fresh_home(&test);
        let session = open(&test, &backend, &[]);
        let sent = Instant::now();
        session.signal_children(signal);
        session.wait_for_text(&format!("exit={status}"), WAIT);
        assert!(sent.elapsed() < PATIENCE, "{signal}: {:?}", sent.elapsed());
        assert_restored(&session);
        let lines = after_the_shell_line(&session);
        let left = lines
            .iter()
            .position(|line| line == &format!("exit={status}"))
            .expect("the status");
        assert_eq!(
            lines[left - 1],
            "Resume with: nym -r thread-1",
            "{lines:#?}"
        );
        for sequence in RESTORES {
            assert_eq!(written(&session, sequence), 1, "{signal}: {sequence:?}");
        }
    }
}

#[test]
fn a_signal_ends_a_session_whose_terminal_takes_nothing_more() {
    // The session itself is well, but what it says when it leaves cannot be
    // written.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let turn = LiveStream::new();
    backend.respond("POST", "/chat", Reply::live(&turn));
    let home = fresh_home("signal-stalled");
    let mut session = open("signal-stalled", &backend, &[]);
    session.send(b"go\r");
    turn.send(
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})
            .to_string(),
    );
    turn.send(
        json!({"type": "response", "content": "Here it comes.\n\n", "thread_id": "thread-1", "seq": 2})
            .to_string(),
    );
    session.wait_for_text("Here it comes.", WAIT);
    let client = pid(&home);
    {
        // The test reads the terminal through the emulator: held, it reads
        // nothing.
        let _unread = session.emu();
        let line = "A line of a long reply that fills the terminal's buffer.\n\n";
        turn.send(
            json!({"type": "response", "content": line.repeat(8000), "thread_id": "thread-1", "seq": 3})
                .to_string(),
        );
        std::thread::sleep(Duration::from_secs(1));
        session.signal_children("TERM");
        let sent = Instant::now();
        while test_kill_process(client).is_ok() {
            assert!(sent.elapsed() < WAIT, "the client is still there");
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(sent.elapsed() >= PATIENCE, "the terminal took what it said");
    }
    // The frame the terminal took half of was never ended, and the emulator
    // holds back what follows such a frame: read as it was written.
    session.wait_for("the shell's own lines", WAIT, |emu| {
        let raw = String::from_utf8_lossy(emu.raw());
        raw.rsplit_once("exit=143")
            .is_some_and(|(_, settings)| settings.contains(" icanon"))
    });
}

/// An editor and a pager: takes the terminal's other screen, says so, and
/// ends when `$HOME/close` is there. Deaf to what a terminal sends.
const PROGRAM: &str = r#"#!/bin/sh
trap '' INT QUIT
printf '\033[?1049h\033[H\033[2J'
echo 'PROGRAM-IS-OPEN'
while [ ! -e "$HOME/close" ]; do sleep 0.05; done
printf '\033[?1049l'
"#;

#[test]
fn an_interrupt_while_another_program_has_the_terminal_ends_nothing_later_either() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let sessions: Vec<_> = [
        ("signal-editor", "INT", &b"\x18\x05"[..]),
        ("signal-pager", "QUIT", &b"/transcript\r"[..]),
    ]
    .into_iter()
    .map(|(test, signal, opens)| {
        let home = fresh_home(test);
        let program = home.join("program.sh");
        executable(&program, PROGRAM);
        let program = program.to_str().expect("a UTF-8 path");
        let mut session = open(test, &backend, &[("VISUAL", program), ("PAGER", program)]);
        session.send(opens);
        session.wait_for_text("PROGRAM-IS-OPEN", WAIT);
        session.signal_children(signal);
        std::thread::sleep(Duration::from_millis(300));
        let shown = session.emu().raw().len();
        (session, home, shown)
    })
    .collect();
    std::thread::sleep(PATIENCE + Duration::from_secs(1));
    for (session, home, shown) in sessions {
        {
            let emu = session.emu();
            assert_eq!(emu.raw().len(), shown, "nothing is written meanwhile");
            assert!(emu.alt_screen(), "the program still has its screen");
            assert_eq!(emu.title().as_deref(), Some(SHELL_TITLE));
        }
        std::fs::write(home.join("close"), "").expect("write");
        session.wait_for("the session back", WAIT, |emu| {
            !emu.alt_screen() && emu.count(IDLE_BAR) == 1
        });
        leave(session);
    }
}

#[test]
fn a_session_stuck_while_an_editor_is_open_ends_and_leaves_the_editor_its_terminal() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    let home = fresh_home("signal-editor-stuck");
    let program = home.join("program.sh");
    executable(&program, PROGRAM);
    let program = program.to_str().expect("a UTF-8 path");
    let mut session = open("signal-editor-stuck", &backend, &[("VISUAL", program)]);
    session.send(b"\x18\x05");
    session.wait_for_text("PROGRAM-IS-OPEN", WAIT);
    // An agent's request is answered meanwhile, from a file that never
    // opens.
    block(&home.join("cli.json"));
    feed.send(
        json!({"type": "cli_config", "command_id": "cmd-1", "command_type": "statusbar_get",
               "args": {}})
        .to_string(),
    );
    std::thread::sleep(Duration::from_millis(500));
    assert!(support::writes(&backend).is_empty(), "the session is stuck");
    let shown = session.emu().raw().len();
    let sent = Instant::now();
    session.signal_children("TERM");
    session.wait_for_text("exit=143", WAIT);
    assert!(sent.elapsed() >= PATIENCE, "it had its time to leave");
    let since = String::from_utf8_lossy(&session.emu().raw()[shown..]).into_owned();
    assert!(
        since.starts_with("exit=143"),
        "nothing of the client's on the editor's screen: {since:?}"
    );
    // Its own end puts it back. (Here the shell that ends hangs it up.)
    assert!(
        session.emu().alt_screen(),
        "the editor still has its screen"
    );
}

#[cfg(target_os = "linux")]
#[test]
fn waiting_for_a_signal_never_wakes_an_idle_session() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("signal-idle");
    let session = open("signal-idle", &backend, &[]);
    let tasks = format!("/proc/{}/task", pid(&home).as_raw_nonzero());
    let waiting = std::fs::read_dir(tasks)
        .expect("the client's threads")
        .map(|task| task.expect("a thread").path())
        .find(|task| std::fs::read_to_string(task.join("comm")).unwrap_or_default() == "signals\n")
        .expect("the thread that waits for signals");
    let woken = || {
        let status = std::fs::read_to_string(waiting.join("status")).expect("its status");
        let switches = status
            .lines()
            .filter(|line| line.contains("ctxt_switches"))
            .map(str::to_owned)
            .collect::<Vec<_>>();
        assert_eq!(switches.len(), 2, "{status}");
        switches
    };
    let before = woken();
    std::thread::sleep(PATIENCE + Duration::from_secs(1));
    assert_eq!(woken(), before);
    leave(session);
}
