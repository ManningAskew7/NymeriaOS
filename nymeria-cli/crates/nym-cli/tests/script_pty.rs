//! Script status segments with the real binary in a pseudo-terminal,
//! against the mock backend (milestone 5, lane C; the plan's S1, S3, S5,
//! S6): a segment typed with `/statusbar set` or already in `cli.json`
//! shows its command's first line, the command reads the session on its
//! input, one that hangs is killed with what it started while the session
//! goes on, and every way out (quit, Ctrl+D, a signal) kills the commands
//! still running and restores the terminal. The summary line of a turn shows
//! what a command gave when the turn ended, also when it is drawn again
//! (SB33). A panic is the runner's own
//! test (`chat/script_io.rs`): this binary cannot be made to panic.

#![cfg(unix)]

mod support;

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use nym_testkit::backend::{EventScript, LiveStream, MockBackend, Reply};
use nym_testkit::pty::PtySession;
use nym_testkit::script::executable;
use rustix::process::{Pid, test_kill_process};
use serde_json::{Value, json};
use support::{IDLE_BAR, READY, TOKEN, WAIT, assert_restored, fresh_home, get_stuck, serve, start};

/// A command that hangs with a child of its own, and writes the two ids to
/// `$HOME/groups`, a line a run. Both are deaf to the hangup the
/// pseudo-terminal sends its foreground group once the test's shell ends
/// (and to the polite signals), so only the client's kill ends them.
const HANGS: &str =
    "trap '' HUP INT TERM; sleep 30 & printf '%s %s\\n' $$ $! >> \"$HOME/groups\"; wait";

/// A connected session on the fixture thread, in the test's home.
fn open(test: &str, backend: &MockBackend) -> PtySession {
    let url = backend.base_url();
    let session = start(
        test,
        "-r thread-1",
        &[
            ("NYMERIA_API_URL", url.as_str()),
            ("NYMERIA_CLI_API_KEY", TOKEN),
        ],
        100,
        30,
    );
    session.wait_for_text(READY, WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    session
}

/// A fresh home whose `cli.json` shows `commands` under the composer, as
/// the Python client saves them.
fn home_with(test: &str, commands: &[&str]) -> PathBuf {
    let home = fresh_home(test);
    let refs: Vec<String> = commands
        .iter()
        .map(|command| format!("script:{command}"))
        .collect();
    std::fs::write(
        home.join("cli.json"),
        json!({"status_bar": {"under_prompt": refs}}).to_string(),
    )
    .expect("seed cli.json");
    home
}

/// The ids each run of [`HANGS`] wrote, by run.
fn recorded(home: &Path) -> Vec<Vec<i32>> {
    std::fs::read_to_string(home.join("groups"))
        .unwrap_or_default()
        .lines()
        .map(|line| {
            line.split_whitespace()
                .filter_map(|id| id.parse().ok())
                .collect()
        })
        .collect()
}

/// Whether `pid` runs: a zombie, which only waits to be reaped, does not.
/// Signal 0 sends nothing.
fn alive(pid: i32) -> bool {
    let zombie = std::fs::read_to_string(format!("/proc/{pid}/stat"))
        .ok()
        .and_then(|stat| {
            stat.rsplit_once(") ")
                .map(|(_, rest)| rest.starts_with('Z'))
        })
        .unwrap_or(false);
    !zombie && Pid::from_raw(pid).is_some_and(|pid| test_kill_process(pid).is_ok())
}

/// Polls `ready` for [`WAIT`] at most.
fn until(what: &str, ready: impl Fn() -> bool) {
    let deadline = Instant::now() + WAIT;
    while !ready() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(10));
    }
}

/// The shell and child of a run of [`HANGS`] going now.
fn a_run(home: &Path) -> Vec<i32> {
    until("a run of the command", || {
        recorded(home)
            .last()
            .is_some_and(|ids| ids.len() == 2 && ids.iter().all(|pid| alive(*pid)))
    });
    recorded(home).pop().expect("a run")
}

#[test]
fn a_script_segment_typed_here_shows_its_first_line_and_reads_the_session() {
    // S1, S6.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("script-typed");
    let mut session = open("script-typed", &backend);
    // What it prints is not in the line typed, so only its output shows it.
    session.send(
        b"/statusbar set under \"script:cat > $HOME/input; printf '%s-%s\\n' FROM SCRIPT; \
          printf '%s-%s\\n' NOT SHOWN\"\r",
    );
    session.wait_for_text("Set under bar to: script:cat", WAIT);
    session.wait_for_text("FROM-SCRIPT", WAIT);
    assert_eq!(session.emu().count("NOT-SHOWN"), 0);
    let saved = std::fs::read_to_string(home.join("cli.json")).expect("the saved layout");
    assert!(saved.contains("script:cat > $HOME/input"), "{saved}");

    let input: Value =
        serde_json::from_str(&std::fs::read_to_string(home.join("input")).expect("its input"))
            .expect("JSON");
    let keys: Vec<&str> = input
        .as_object()
        .expect("an object")
        .keys()
        .map(String::as_str)
        .collect();
    assert_eq!(
        keys,
        [
            "model",
            "workspace",
            "thread",
            "connection",
            "busy",
            "context_stats",
            "session_usage"
        ]
    );
    assert_eq!(
        input["thread"],
        json!({"id": "thread-1", "label": "Fixture notes"})
    );
    // The pseudo-terminal starts the client in its home.
    assert_eq!(
        input["workspace"]["current_dir"],
        json!(home.to_str().expect("UTF-8"))
    );
    assert_eq!(input["connection"]["disconnected"], json!(false));
    assert!(
        input["connection"]["label"]
            .as_str()
            .is_some_and(|label| label.starts_with("api")),
        "{input}"
    );
    assert_eq!(input["busy"], json!(false));
    assert_eq!(
        input["session_usage"],
        json!({"total_input": 0, "total_output": 0, "turn_count": 0})
    );
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
}

#[test]
fn a_script_segment_an_agent_pushes_is_refused_and_never_runs() {
    // S1: only a segment typed here, or already in `cli.json`, runs.
    let backend = MockBackend::start();
    let feed = serve(&backend);
    backend.respond(
        "POST",
        "/cli-config/*/result",
        Reply::json(200, r#"{"received": true, "delivered": true}"#),
    );
    let home = fresh_home("script-pushed");
    let mut session = open("script-pushed", &backend);
    feed.send(
        json!({"type": "cli_config", "command_id": "cmd-1", "command_type": "statusbar_set",
               "args": {"bar": "top", "segments": ["model", "script:printf x > \"$HOME/pushed\""]}})
        .to_string(),
    );
    let answer = || {
        backend
            .requests()
            .into_iter()
            .find(|request| request.method == "POST" && request.path == "/cli-config/cmd-1/result")
    };
    until("the refusal", || answer().is_some());
    let body: Value = serde_json::from_slice(&answer().expect("the answer").body).expect("JSON");
    assert_eq!(body["ok"], json!(false), "{body}");
    // The bars' commands run top bar first: once this one shows, a pushed
    // one would have run.
    session.send(b"/statusbar set under \"script:printf '%s-%s\\n' LOCAL RAN\"\r");
    session.wait_for_text("LOCAL-RAN", WAIT);
    assert!(!home.join("pushed").exists());
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
}

/// The summary lines on screen, each without its turn's length.
fn summary_lines(session: &PtySession) -> Vec<String> {
    session
        .emu()
        .all_text()
        .iter()
        .filter(|row| row.trim_start().starts_with('❋'))
        .filter_map(|row| row.rsplit_once(" · "))
        .map(|(script, _)| script.trim().to_owned())
        .collect()
}

#[test]
fn a_turns_summary_line_keeps_what_the_command_gave_when_the_turn_ended() {
    let test = "script-summary";
    let home = fresh_home(test);
    let value = home.join("value");
    std::fs::write(&value, "VALUE-ONE\n").expect("write");
    let command = "script:cat \"$HOME/value\"";
    std::fs::write(
        home.join("cli.json"),
        json!({"status_bar": {"under_prompt": [command], "turn": [command, "turn_time"]}})
            .to_string(),
    )
    .expect("seed cli.json");
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let reply = [
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1}),
        json!({"type": "response", "content": "Noted.", "thread_id": "thread-1", "seq": 2}),
        json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 3}),
    ]
    .iter()
    .fold(EventScript::new(), |script, event| {
        script.payload(Duration::ZERO, event.to_string())
    });
    backend.respond("POST", "/chat", Reply::events(reply));
    let mut session = open(test, &backend);

    // On hand once the bar under the composer shows it.
    session.wait_for_text("VALUE-ONE", WAIT);
    session.send(b"first\r");
    until("the first summary line", || {
        summary_lines(&session).len() == 1
    });
    assert_eq!(summary_lines(&session), ["❋ VALUE-ONE"]);

    std::fs::write(&value, "VALUE-TWO\n").expect("write");
    session.wait_for_text("VALUE-TWO", WAIT);
    session.send(b"second\r");
    until("the second summary line", || {
        summary_lines(&session).len() == 2
    });
    assert_eq!(summary_lines(&session), ["❋ VALUE-ONE", "❋ VALUE-TWO"]);

    // Drawn again: each turn with its own.
    session.send(b"/redraw\r");
    session.wait_for("the replay", WAIT, |emu| {
        emu.count("before the client") == 0
    });
    session.wait_for_text(IDLE_BAR, WAIT);
    assert_eq!(summary_lines(&session), ["❋ VALUE-ONE", "❋ VALUE-TWO"]);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
}

#[test]
fn a_turn_that_ends_while_an_editor_is_open_keeps_what_the_command_gave_then() {
    let test = "script-editor";
    let home = fresh_home(test);
    let value = home.join("value");
    let runs = home.join("runs");
    std::fs::write(&value, "VALUE-ONE\n").expect("write");
    let command = "script:cat \"$HOME/value\"; echo >> \"$HOME/runs\"";
    std::fs::write(
        home.join("cli.json"),
        json!({"status_bar": {"under_prompt": [command], "turn": [command, "turn_time"]}})
            .to_string(),
    )
    .expect("seed cli.json");
    let editor = home.join("editor.sh");
    executable(
        &editor,
        "#!/bin/sh\necho 'editor is open'\nwhile [ ! -e \"$HOME/close\" ]; do sleep 0.05; done\n",
    );
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let turn = LiveStream::new();
    backend.respond("POST", "/chat", Reply::live(&turn));
    let url = backend.base_url();
    let mut session = start(
        test,
        "-r thread-1",
        &[
            ("NYMERIA_API_URL", url.as_str()),
            ("NYMERIA_CLI_API_KEY", TOKEN),
            ("EDITOR", editor.to_str().expect("UTF-8")),
        ],
        100,
        30,
    );
    session.wait_for_text(READY, WAIT);
    session.wait_for_text("VALUE-ONE", WAIT);
    session.send(b"first\r");
    turn.send(
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})
            .to_string(),
    );
    turn.send(
        json!({"type": "response", "content": "Noted.", "thread_id": "thread-1", "seq": 2})
            .to_string(),
    );
    session.wait_for_text("Noted.", WAIT);
    session.send(b"\x18\x05");
    session.wait_for_text("editor is open", WAIT);
    std::fs::write(&value, "VALUE-TWO\n").expect("write");
    // The second run from here on starts once the first gave its line.
    let ran = || std::fs::read_to_string(&runs).map_or(0, |runs| runs.lines().count());
    let before = ran();
    until("two more runs of the command", || ran() >= before + 2);
    turn.send(
        json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 3}).to_string(),
    );
    turn.end();
    // Nothing outside shows that the client has read the end; closed too
    // soon, the turn only ends after the editor, which is right as well.
    std::thread::sleep(Duration::from_millis(500));
    std::fs::write(home.join("close"), "").expect("write");
    until("the summary line", || summary_lines(&session).len() == 1);
    assert_eq!(summary_lines(&session), ["❋ VALUE-TWO"]);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
}

#[test]
fn a_command_that_hangs_is_killed_with_its_child_and_the_session_goes_on() {
    // S3, at the client's own 4 seconds.
    let home = home_with("script-hangs", &[HANGS]);
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = open("script-hangs", &backend);
    let ids = a_run(&home);
    until("the hung run and its child gone", || {
        ids.iter().all(|pid| !alive(*pid))
    });
    assert_eq!(session.emu().count("exit="), 0, "the session goes on");
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    let all: Vec<i32> = recorded(&home).into_iter().flatten().collect();
    until("every run gone", || all.iter().all(|pid| !alive(*pid)));
}

#[test]
fn every_way_out_kills_the_running_commands_and_restores_the_terminal() {
    // S5; S1 for segments already in `cli.json`.
    for (way, status) in [
        ("ctrl-d", "exit=0"),
        ("exit", "exit=0"),
        ("TERM", "exit=143"),
        ("HUP", "exit=129"),
    ] {
        let test = format!("script-leave-{way}");
        let home = home_with(&test, &["printf 'saved before\\n'", HANGS]);
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        let mut session = open(&test, &backend);
        session.wait_for_text("saved before", WAIT);
        let ids = a_run(&home);
        match way {
            "ctrl-d" => session.send(b"\x04"),
            "exit" => session.send(b"/exit\r"),
            signal => session.signal_children(signal),
        }
        session.wait_for_text(status, WAIT);
        assert_restored(&session);
        until(&format!("{way}: the command and its child gone"), || {
            ids.iter().all(|pid| !alive(*pid))
        });
    }
}

#[test]
fn a_stuck_session_ended_by_a_signal_leaves_no_command_running() {
    // D198: the runner's own time limit is stuck with the session.
    let home = home_with("script-stuck", &[HANGS]);
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = open("script-stuck", &backend);
    // From the run's start: the session is stuck before its time is up.
    let ids = a_run(&home);
    get_stuck(&mut session, &home);
    session.signal_children("TERM");
    session.wait_for_text("exit=143", WAIT);
    assert_restored(&session);
    until("the command and its child gone", || {
        ids.iter().all(|pid| !alive(*pid))
    });
}
