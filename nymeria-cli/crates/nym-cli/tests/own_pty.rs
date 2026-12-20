//! The client's own look and inspection commands with the real binary in a
//! pseudo-terminal, against the mock backend (milestone 3b, lane A). Ids are
//! the lane's expected behaviors: `/transcript` hands the terminal to a pager
//! and takes it back with nothing left in scrollback (X1), says how to scroll
//! without one (X2), and a signal while the pager runs ends the pager first
//! and restores the terminal (X5); `/copy` reaches the terminal's clipboard
//! (C1); a look change is saved where the Python client reads it and drawn
//! at once (F2, F5). None of them sends anything to the backend (A3).

#![cfg(unix)]

mod support;

use std::os::unix::fs::PermissionsExt as _;
use std::path::{Path, PathBuf};

use std::time::Duration;

use nym_testkit::backend::{LiveStream, MockBackend, Reply};
use nym_testkit::pty::PtySession;
use serde_json::{Value, json};
use support::{IDLE_BAR, READY, REPLY, WAIT, assert_restored, fresh_home, serve};

/// A pager that takes the terminal's own screen, says what it was given in
/// `pager-record` and keeps a copy of the file, then waits: for a line when
/// `PAGER_WAITS` is `line`, else until it is asked to end.
const PAGER: &str = r#"#!/bin/sh
record="$HOME/pager-record"
{
  echo "arguments=$#"
  echo "file=$1"
  stty -a | grep -q ' icanon' && echo 'cooked'
} > "$record"
cp "$1" "$HOME/pager-copy"
printf '\033[?1049h\033[H\033[2J'
echo 'PAGER-IS-OPEN'
if [ "$PAGER_WAITS" = line ]; then
  read answer
else
  trap 'echo "asked to end" >> "$record"; kill $! 2>/dev/null; printf "\033[?1049l"; exit 143' TERM
  sleep 30 &
  wait $!
fi
printf '\033[?1049l'
echo 'closed' >> "$record"
"#;

fn executable(path: &Path, text: &str) {
    std::fs::write(path, text).expect("write the script");
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).expect("chmod");
}

/// A connected session on the fixture thread, with `environment` on top.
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

/// The test home's pager stand-in.
fn pager_in(home: &Path) -> PathBuf {
    let pager = home.join("pager.sh");
    executable(&pager, PAGER);
    pager
}

fn record(home: &Path) -> String {
    std::fs::read_to_string(home.join("pager-record")).unwrap_or_default()
}

/// The transcript file the pager was given.
fn transcript_file(home: &Path) -> PathBuf {
    let record = record(home);
    let line = record
        .lines()
        .find_map(|line| line.strip_prefix("file="))
        .expect("the pager saw a file");
    PathBuf::from(line)
}

#[test]
fn the_transcript_is_paged_and_the_pager_leaves_nothing_in_scrollback() {
    // X1, A3.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("own-pager");
    let pager = pager_in(&home);
    let pager = pager.to_str().expect("a UTF-8 path");
    let mut session = open(
        "own-pager",
        &backend,
        &[("PAGER", pager), ("PAGER_WAITS", "line")],
    );
    let before = session.emu().all_text().len();
    session.send(b"/transcript\r");
    session.wait_for_text("PAGER-IS-OPEN", WAIT);
    assert!(session.emu().alt_screen(), "the pager has its own screen");
    // An interrupt while the pager has the terminal is the pager's business.
    session.signal_children("INT");
    std::thread::sleep(std::time::Duration::from_millis(200));
    session.send(b"q\r");
    session.wait_for("the session back", WAIT, |emu| {
        !emu.alt_screen() && emu.count(IDLE_BAR) == 1
    });

    let seen = record(&home);
    assert!(seen.contains("arguments=1\n"), "{seen}");
    assert!(
        seen.contains("cooked\n"),
        "the pager gets a cooked terminal: {seen}"
    );
    assert!(seen.contains("closed\n"), "{seen}");
    let copy = std::fs::read_to_string(home.join("pager-copy")).expect("the pager's copy");
    assert!(copy.contains(REPLY), "{copy}");
    assert!(
        copy.contains("\x1b["),
        "with the session's colors: {copy:?}"
    );
    assert!(
        !transcript_file(&home).exists(),
        "the transcript file is gone"
    );
    {
        let emu = session.emu();
        let all = emu.all_text().join("\n");
        assert_eq!(emu.count("PAGER-IS-OPEN"), 0, "{all}");
        assert_eq!(emu.count("/transcript"), 0, "nothing printed: {all}");
        assert_eq!(emu.count("exit="), 0, "the session is still there: {all}");
        assert_eq!(emu.all_text().len(), before, "{all}");
        assert!(emu.bracketed_paste(), "the session's modes are on again");
    }
    assert!(support::writes(&backend).is_empty());
    leave(session);
}

#[test]
fn a_signal_while_the_pager_runs_ends_the_pager_first_and_restores_the_terminal() {
    // X5.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("own-pager-signal");
    let pager = pager_in(&home);
    let pager = pager.to_str().expect("a UTF-8 path");
    let mut session = open("own-pager-signal", &backend, &[("PAGER", pager)]);
    session.send(b"/transcript\r");
    session.wait_for_text("PAGER-IS-OPEN", WAIT);
    session.signal_children("TERM");
    session.wait_for_text("exit=143", WAIT);
    assert_restored(&session);
    let seen = record(&home);
    assert!(seen.contains("asked to end\n"), "{seen}");
    assert!(!session.emu().alt_screen());
    assert!(
        !transcript_file(&home).exists(),
        "the transcript file is gone"
    );
    assert!(session.wait_exit(WAIT));
}

/// The words of `stty -a` the shell printed after the client.
fn tty_flags(session: &PtySession) -> Vec<String> {
    session
        .emu()
        .all_text()
        .join(" ")
        .split_whitespace()
        .map(str::to_owned)
        .collect()
}

#[test]
fn a_pager_killed_with_the_terminal_changed_leaves_neither_session_nor_shell_broken() {
    // X1, X5: the pager switches its own screen, mouse and
    // keys on, turns echo and line editing off, and dies by a signal.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("own-pager-killed");
    let pager = home.join("killed.sh");
    executable(
        &pager,
        "#!/bin/sh\nstty -icanon -echo\nprintf '\\033[?1049h\\033[?1000h\\033[?1h\\033[?25l'\necho 'PAGER-IS-OPEN'\nsleep 0.3\nkill -KILL $$\n",
    );
    let pager = pager.to_str().expect("a UTF-8 path");
    let mut session = open("own-pager-killed", &backend, &[("PAGER", pager)]);
    session.send(b"/transcript\r");
    session.wait_for_text("PAGER-IS-OPEN", WAIT);
    session.wait_for("the session on the main screen again", WAIT, |emu| {
        !emu.alt_screen() && emu.count(IDLE_BAR) == 1
    });
    {
        let emu = session.emu();
        assert!(!emu.mouse_reporting(), "the pager's mouse reporting is off");
        assert_eq!(emu.count("PAGER-IS-OPEN"), 0, "its screen is gone");
    }
    // Keys still reach the session as keys.
    session.send(b"still here");
    session.wait_for_text("› still here", WAIT);
    session.send(b"\x15\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    let flags = tty_flags(&session);
    assert!(
        flags.iter().any(|flag| flag == "echo") && !flags.iter().any(|flag| flag == "-echo"),
        "the shell gets its echo back: {flags:?}"
    );
}

#[test]
fn a_pager_that_ignores_the_ask_to_end_is_ended_and_the_terminal_restored() {
    // X5: a signal ends the session; the pager is asked to
    // end, and when it does not, ended.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("own-pager-stubborn");
    let pager = home.join("stubborn.sh");
    executable(
        &pager,
        "#!/bin/sh\ntrap '' TERM\nprintf '\\033[?1049h'\necho 'PAGER-IS-OPEN'\nwhile :; do sleep 0.1; done\n",
    );
    let pager = pager.to_str().expect("a UTF-8 path");
    let mut session = open("own-pager-stubborn", &backend, &[("PAGER", pager)]);
    session.send(b"/transcript\r");
    session.wait_for_text("PAGER-IS-OPEN", WAIT);
    session.signal_children("TERM");
    session.wait_for_text("exit=143", WAIT);
    assert_restored(&session);
    assert!(session.wait_exit(WAIT));
}

#[test]
fn a_pager_that_is_not_there_is_said_and_the_shell_says_nothing() {
    // X2.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    fresh_home("own-pager-missing");
    let mut session = open(
        "own-pager-missing",
        &backend,
        &[("PAGER", "no-such-pager-anywhere -R")],
    );
    session.send(b"/transcript\r");
    session.wait_for_text("was not found", WAIT);
    {
        let emu = session.emu();
        let all = emu.all_text().join("\n");
        assert_eq!(emu.count("no-such-pager-anywhere"), 1, "{all}");
        assert!(!all.contains("sh:"), "nothing from a shell: {all}");
        assert_eq!(emu.count(IDLE_BAR), 1);
    }
    leave(session);
}

/// The turn's length the status bar shows after it ended, in seconds.
fn turn_time(session: &PtySession) -> f64 {
    let screen = session.emu().screen_text();
    screen
        .iter()
        .flat_map(|row| {
            row.split_whitespace()
                .map(str::to_owned)
                .collect::<Vec<_>>()
        })
        .find_map(|word| word.strip_suffix('s')?.parse::<f64>().ok())
        .unwrap_or_else(|| panic!("a turn time on screen: {screen:#?}"))
}

#[test]
fn a_turn_that_ends_while_the_pager_runs_keeps_its_own_length() {
    // X1: the turn's updates are taken while the pager has
    // the terminal, and drawn when the session has it again.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let stream = LiveStream::new();
    backend.respond("POST", "/chat", Reply::live(&stream));
    let home = fresh_home("own-pager-turn");
    let pager = pager_in(&home);
    let pager = pager.to_str().expect("a UTF-8 path");
    let mut session = open(
        "own-pager-turn",
        &backend,
        &[("PAGER", pager), ("PAGER_WAITS", "line")],
    );
    session.send(b"go\r");
    stream.send(
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})
            .to_string(),
    );
    stream.send(
        json!({"type": "response", "content": "Working on it.", "thread_id": "thread-1", "seq": 2})
            .to_string(),
    );
    session.wait_for_text("Working on it.", WAIT);
    session.send(b"/transcript\r");
    session.wait_for_text("PAGER-IS-OPEN", WAIT);
    stream.send(
        json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 3}).to_string(),
    );
    stream.end();
    // Read for a while after the turn ended.
    std::thread::sleep(Duration::from_secs(3));
    session.send(b"q\r");
    session.wait_for("the session back", WAIT, |emu| {
        !emu.alt_screen() && emu.count(IDLE_BAR) == 1
    });
    let took = turn_time(&session);
    assert!(took < 2.0, "the turn took {took}s, not the pager's time");
    leave(session);
}

#[test]
fn without_a_pager_the_session_says_where_the_transcript_is() {
    // X2: no `$PAGER` and no `less` on the path (only what the shell
    // around the client needs).
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("own-no-pager");
    let bin = home.join("bin");
    std::fs::create_dir_all(&bin).expect("a bin directory");
    let stty = ["/bin/stty", "/usr/bin/stty"]
        .into_iter()
        .find(|path| Path::new(path).exists())
        .expect("stty");
    std::os::unix::fs::symlink(stty, bin.join("stty")).expect("link stty");
    let path = bin.to_str().expect("a UTF-8 path");
    let mut session = open("own-no-pager", &backend, &[("PAGER", ""), ("PATH", path)]);
    session.send(b"/transcript\r");
    session.wait_for_text("No pager to show the transcript in", WAIT);
    {
        let emu = session.emu();
        assert!(!emu.alt_screen());
        assert_eq!(emu.count(IDLE_BAR), 1);
        assert_eq!(emu.count("scrollback above"), 1);
    }
    leave(session);
}

#[test]
fn copy_puts_the_reply_on_the_terminals_clipboard_and_says_how_much() {
    // C1, A3.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    fresh_home("own-copy");
    let mut session = open("own-copy", &backend, &[]);
    session.send(b"/copy\r");
    let chars = REPLY.chars().count();
    session.wait_for_text(&format!("({chars} chars)"), WAIT);
    {
        let emu = session.emu();
        assert_eq!(emu.clipboard_writes(), [REPLY]);
        assert_eq!(emu.count("52;c"), 0);
    }
    assert!(support::writes(&backend).is_empty());
    leave(session);
}

/// The cell color the emulator reports for pure red.
fn red() -> String {
    let mut emu = nym_testkit::emu::Emu::new(4, 1);
    emu.feed(b"\x1b[38;2;255;0;0mx");
    emu.cell_colors(0, 0).0
}

#[test]
fn a_look_change_is_saved_for_both_clients_and_drawn_at_once() {
    // F2, F5, T2.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("own-theme");
    let config = home.join("cli.json");
    std::fs::write(
        &config,
        json!({"version": 1, "profiles": {"keep": {"api_url": "http://x"}}, "later": true})
            .to_string(),
    )
    .expect("seed cli.json");
    let mut session = open("own-theme", &backend, &[("COLORTERM", "truecolor")]);
    session.send(b"/theme set prompt #ff0000\r");
    session.wait_for_text("Set prompt to #FF0000. Saved", WAIT);
    let saved: Value =
        serde_json::from_str(&std::fs::read_to_string(&config).expect("cli.json")).expect("JSON");
    assert_eq!(
        saved,
        json!({"version": 1, "profiles": {"keep": {"api_url": "http://x"}}, "later": true,
               "theme": {"prompt": "#FF0000"}})
    );
    let mode = std::fs::metadata(&config)
        .expect("cli.json")
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o600);
    {
        let emu = session.emu();
        let screen = emu.screen_text();
        let prompt = screen
            .iter()
            .rposition(|row| row.starts_with('›'))
            .expect("the composer's prompt");
        assert_eq!(
            emu.cell_colors(prompt, 0).0,
            red(),
            "the prompt is red at once"
        );
    }
    assert!(support::writes(&backend).is_empty());
    leave(session);
}
