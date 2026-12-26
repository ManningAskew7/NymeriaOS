//! Chatting with the real binary in a pseudo-terminal, against the mock
//! backend (EBn is behavior n of `PLAN.md` section 6): the composer is
//! there before the backend answers and what was typed early goes out in
//! order (EB1, EB3); an idle session writes nothing (EB4); nothing is
//! printed twice across commits, a replay and a resize (EB11, EB19); typing
//! is never blocked (EB21); a stop is asked for once, and an arrow key that
//! arrived in pieces stops nothing (EB22); Ctrl+C at rest clears and never
//! leaves (EB23); a paste is one edit (EB25); a dropped stream is rejoined
//! (EB28) and a turn the backend lost is reported (EB29); the editor gets
//! the whole terminal (EB43); every exit restores it (EB41, EB42); no
//! alternate screen, no mouse (EB8). Then steering: a message sent during a
//! turn goes into it and shows in the queued panel until the turn reads it
//! (Q1, Q2), a stop or Down brings it back once (S1, S3), leaving during a
//! turn asks and the answer can be kept (L1), a signal never asks (L2), and
//! the leaving lines say what is still queued and what came back (L3).

#![cfg(unix)]

mod support;

use std::os::unix::fs::PermissionsExt as _;
use std::path::Path;
use std::time::{Duration, Instant};

use nym_testkit::backend::{EventScript, Gate, LiveStream, MockBackend, QueuedStream, Reply};
use nym_testkit::corpus;
use nym_testkit::pty::PtySession;
use nym_testkit::script::executable;
use serde_json::{Value, json};
use support::{
    IDLE_BAR, READY, WAIT, after_the_shell_line, assert_restored, chat_messages, composer_text,
    fresh_home, home, leave, requests, serve, start_connected, wait_until,
};

const CHAT: &str = "/chat";
const STOP: &str = "/threads/thread-1/stop";
const STATUS: &str = "/threads/thread-1/status";
const ATTACH: &str = "/threads/thread-1/turn/stream";

fn started() -> String {
    json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})
        .to_string()
}

fn text(seq: u64, content: &str) -> String {
    json!({"type": "response", "content": content, "thread_id": "thread-1", "seq": seq}).to_string()
}

fn done(seq: u64) -> String {
    json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": seq}).to_string()
}

/// A whole short turn that says `content`.
fn turn(content: &str) -> Reply {
    Reply::events(
        EventScript::new()
            .payload(Duration::ZERO, started())
            .payload(Duration::ZERO, text(2, content))
            .payload(Duration::ZERO, done(3)),
    )
}

/// A session on the fixture thread, connected and at rest.
fn open(test: &str, backend: &MockBackend) -> PtySession {
    fresh_home(test);
    let session = start_connected(test, backend, "-r thread-1", 80, 30);
    session.wait_for_text(READY, WAIT);
    session
}

#[test]
fn the_composer_is_there_before_the_backend_answers_and_early_messages_go_out_in_order() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, support::HEALTH).delay(Duration::from_millis(1200)),
    );
    backend.respond_in_order(
        "POST",
        CHAT,
        vec![turn("Reply to the first."), turn("Reply to the second.")],
    );
    fresh_home("early");
    let mut session = start_connected("early", &backend, "-r thread-1", 80, 30);
    // Typed at once, while the health check is still out.
    session.wait_for_text("Connecting to", WAIT);
    session.send(b"draft in progress");
    session.wait_for("the draft in the composer", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.contains("› draft in progress"))
    });
    assert!(
        requests(&backend, "GET", "/me").is_empty(),
        "not connected yet"
    );
    session.send(b"\x15first message\rsecond message\r");
    assert!(
        chat_messages(&backend).is_empty(),
        "nothing can be sent yet"
    );

    session.wait_for_text("Reply to the second.", WAIT);
    assert_eq!(chat_messages(&backend), ["first message", "second message"]);
    let all = session.emu().all_text().join("\n");
    let at = |needle: &str| {
        all.find(needle)
            .unwrap_or_else(|| panic!("no {needle:?} in:\n{all}"))
    };
    assert!(at("› first message") < at("Reply to the first."));
    assert!(at("Reply to the first.") < at("› second message"));
    assert!(at("› second message") < at("Reply to the second."));
    leave(session);
}

#[test]
fn a_reply_is_printed_once_and_a_replay_prints_the_same_rows() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "POST",
        CHAT,
        Reply::events(EventScript::from_fixture(corpus::stream("tool-call")).expect("the fixture")),
    );
    let mut session = open("once", &backend);
    session.send(b"run it\r");
    session.wait_for_text("The command printed conformance.", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    let transcript = |session: &PtySession| -> Vec<String> {
        let all = session.emu().all_text();
        let from = all
            .iter()
            .position(|row| row.contains("N Y M E R I A"))
            .expect("the welcome panel");
        let to = all
            .iter()
            .rposition(|row| row.starts_with(IDLE_BAR))
            .expect("the status bar");
        // The panel's latency is the last one measured.
        all[from..to]
            .iter()
            .map(|row| row.split("api ok").next().unwrap_or(row).trim_end())
            .map(str::to_owned)
            .collect()
    };
    let live = transcript(&session);
    {
        let emu = session.emu();
        assert_eq!(emu.count("The command printed conformance."), 1);
        assert_eq!(
            emu.count("bash_execute"),
            1,
            "one tool row:\n{}",
            live.join("\n")
        );
        assert_eq!(emu.count("› run it"), 1);
        assert!(!emu.alt_screen() && !emu.mouse_reporting());
        let raw = String::from_utf8_lossy(emu.raw()).into_owned();
        for forbidden in [
            "\u{1b}[?1049h",
            "\u{1b}[?1047h",
            "\u{1b}[?47h",
            "\u{1b}[?1000h",
            "\u{1b}[?1002h",
            "\u{1b}[?1003h",
            "\u{1b}[?1006h",
            "\u{1b}[?1015h",
        ] {
            assert!(!raw.contains(forbidden), "{forbidden:?} was written");
        }
    }
    // The same rows again, from the transcript's data.
    session.send(b"/redraw\r");
    session.wait_for("the replay", WAIT, |emu| {
        emu.count("before the client") == 0
    });
    session.wait_for_text(IDLE_BAR, WAIT);
    assert_eq!(transcript(&session), live);
    assert_eq!(session.emu().count("The command printed conformance."), 1);
    leave(session);
}

/// A turn on `thread-1` that holds the thread, and the request a message
/// sent into it gets: the holder's stream, then the queued one's.
fn holder_and_queued(backend: &MockBackend) -> (LiveStream, QueuedStream) {
    let holder = LiveStream::new();
    let queued = QueuedStream::new("thread-1", "prompt-1");
    backend.respond_in_order("POST", CHAT, vec![Reply::live(&holder), queued.reply()]);
    (holder, queued)
}

/// `first` sent, its turn holding the thread and streaming `so_far`.
fn a_turn_streaming(session: &mut PtySession, holder: &LiveStream, first: &str, so_far: &str) {
    session.send(format!("{first}\r").as_bytes());
    holder.send(started());
    holder.send(text(2, so_far));
    session.wait_for_text(so_far.trim(), WAIT);
}

/// `message` submitted during the turn: sent into it at once, listed in the
/// queued panel, and not echoed.
fn sent_into_the_turn(session: &mut PtySession, backend: &MockBackend, message: &str) {
    session.send(format!("{message}\r").as_bytes());
    session.wait_for_text(&format!("queued 1: {message}"), WAIT);
    wait_until("the message sent into the turn", || {
        chat_messages(backend).len() == 2
    });
    assert_eq!(chat_messages(backend)[1], message);
    assert_eq!(
        session.emu().count(&format!("› {message}")),
        0,
        "not echoed while it is queued"
    );
}

#[test]
fn typing_during_a_stream_is_kept_and_a_message_submitted_meanwhile_goes_into_the_turn() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let (holder, queued) = holder_and_queued(&backend);
    let mut session = open("typing", &backend);
    a_turn_streaming(&mut session, &holder, "first", "Alpha arrives. ");

    session.send(b"typed while it streams");
    session.wait_for("the draft", WAIT, |emu| {
        emu.count("› typed while it streams") == 1
    });
    holder.send(text(3, "Beta arrives."));
    session.wait_for_text("Beta arrives.", WAIT);
    assert_eq!(
        composer_text(&session),
        "› typed while it streams",
        "the stream did not disturb it"
    );

    // Submitted (typed again after Ctrl+U), it goes into the running turn
    // and waits in the panel.
    session.send(b"\x15");
    sent_into_the_turn(&mut session, &backend, "typed while it streams");
    // The turn reads it: the panel lets it go, the transcript shows it.
    queued.receipt(1);
    holder.send(queued.injection("typed while it streams", Some(4)));
    queued.injected("typed while it streams");
    session.wait_for("the message in the transcript", WAIT, |emu| {
        emu.count("queued 1:") == 0 && emu.count("typed while it streams") == 1
    });
    holder.send(text(5, "Read it."));
    holder.send(done(6));
    holder.end();
    queued.absorbed();
    session.wait_for_text(IDLE_BAR, WAIT);
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(chat_messages(&backend).len(), 2, "nothing was sent again");
    let emu = session.emu();
    assert_eq!(emu.count("typed while it streams"), 1, "shown once");
    assert_eq!(
        emu.count("queued 1:"),
        0,
        "the panel never reached scrollback"
    );
    drop(emu);
    leave(session);
}

#[test]
fn ctrl_c_asks_for_a_stop_once_and_what_was_sent_into_the_turn_comes_back_once() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let (holder, queued) = holder_and_queued(&backend);
    let answer = Gate::new();
    backend.respond(
        "POST",
        STOP,
        Reply::json(
            200,
            r#"{"ok": true, "status": "stopping",
                "restored_prompts": [{"text": "waiting message", "prompt_id": "prompt-1"}]}"#,
        )
        .after(&answer),
    );
    let mut session = open("stop", &backend);
    a_turn_streaming(&mut session, &holder, "count to a million", "one two three");
    sent_into_the_turn(&mut session, &backend, "waiting message");
    queued.receipt(1);

    // Three presses while the first request is still out: the key typed
    // after them shows only once they were read.
    session.send(b"\x03");
    session.wait_for_text("Stopping...", WAIT);
    session.send(b"\x03\x03x");
    wait_until("the presses read", || composer_text(&session) == "› x");
    session.send(b"\x15");
    wait_until("an empty composer", || composer_text(&session) == "›");
    // Its own stream says the stop returned it, ahead of the stop's answer
    // that says so too: it comes back once, with the answer.
    queued.restored();
    session.wait_for("the row gone", WAIT, |emu| emu.count("queued 1:") == 0);
    assert_eq!(composer_text(&session), "›");
    answer.open();
    session.wait_for_text("Stop requested; 1 queued message returned", WAIT);
    assert_eq!(requests(&backend, "POST", STOP).len(), 1);
    assert_eq!(composer_text(&session), "› waiting message");

    holder.send(
        json!({"type": "error", "content": "Operation was cancelled.", "code": "cancelled",
               "thread_id": "thread-1", "seq": 3})
        .to_string(),
    );
    holder.send(done(4));
    holder.end();
    session.wait_for_text(IDLE_BAR, WAIT);
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(
        chat_messages(&backend),
        ["count to a million", "waiting message"],
        "nothing was sent by itself"
    );
    assert_eq!(composer_text(&session), "› waiting message");
    assert_eq!(session.emu().count("queued 1:"), 0);
    // Ctrl+C now only clears the draft.
    session.send(b"\x03");
    session.wait_for("an empty composer", WAIT, |emu| {
        emu.count("waiting message") == 0
    });
    assert_eq!(requests(&backend, "POST", STOP).len(), 1);
    leave(session);
}

#[test]
fn down_takes_a_message_sent_into_the_turn_back_and_the_turn_goes_on() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let (holder, queued) = holder_and_queued(&backend);
    backend.respond(
        "DELETE",
        "/threads/thread-1/queue/prompt-1",
        queued.withdrawal(),
    );
    let mut session = open("recall", &backend);
    a_turn_streaming(&mut session, &holder, "first", "working on it");
    sent_into_the_turn(&mut session, &backend, "take me back");
    queued.receipt(1);

    // Down on the empty composer.
    session.send(b"\x1b[B");
    session.wait_for_text("1 queued message returned to the composer.", WAIT);
    session.wait_for("the panel gone", WAIT, |emu| emu.count("queued 1:") == 0);
    assert_eq!(composer_text(&session), "› take me back");
    assert_eq!(
        requests(&backend, "DELETE", "/threads/thread-1/queue/prompt-1").len(),
        1
    );
    // The turn goes on: nothing stopped it.
    holder.send(text(3, " Still mine."));
    session.wait_for_text("Still mine.", WAIT);
    holder.send(done(4));
    holder.end();
    session.wait_for_text(IDLE_BAR, WAIT);
    assert!(requests(&backend, "POST", STOP).is_empty());
    assert_eq!(chat_messages(&backend).len(), 2, "nothing was sent again");
    session.send(b"\x15");
    leave(session);
}

#[test]
fn escape_stops_a_turn_and_an_arrow_key_that_arrived_in_pieces_does_not() {
    // A busy machine can hold the pieces apart for longer than an Escape is
    // held, which is an Escape then: such a try says nothing.
    let mut gaps = Vec::new();
    let told_apart = (0..4).any(|_| {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        let stream = LiveStream::new();
        backend.respond("POST", CHAT, Reply::live(&stream));
        backend.respond(
            "POST",
            STOP,
            Reply::json(
                200,
                r#"{"ok": true, "status": "stopping", "restored_prompts": []}"#,
            ),
        );
        let mut session = open("escape", &backend);
        session.send(b"go\r");
        stream.send(started());
        stream.send(text(2, "working on it"));
        session.wait_for_text("working on it", WAIT);

        // Up, its bytes split by a slow link. Not slept: macOS lets a short
        // sleep run long.
        let sent = Instant::now();
        session.send(b"\x1b");
        while sent.elapsed() < Duration::from_millis(15) {
            std::hint::spin_loop();
        }
        session.send(b"[A");
        gaps.push(sent.elapsed());
        std::thread::sleep(Duration::from_millis(500));
        if !requests(&backend, "POST", STOP).is_empty() {
            return false;
        }
        assert_eq!(composer_text(&session), "›", "and typed nothing");

        session.send(b"\x1b");
        wait_until("the stop request", || {
            requests(&backend, "POST", STOP).len() == 1
        });
        stream.send(done(3));
        stream.end();
        session.wait_for_text(IDLE_BAR, WAIT);
        leave(session);
        true
    });
    assert!(told_apart, "an arrow key stopped the turn: {gaps:?} apart");
}

#[test]
fn ctrl_c_at_rest_clears_the_draft_and_a_paste_is_one_draft_that_enter_sends() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("Got both lines."));
    let mut session = open("paste", &backend);
    session.send(b"something to discard");
    session.wait_for_text("something to discard", WAIT);
    session.send(b"\x03");
    session.wait_for("an empty composer", WAIT, |emu| {
        emu.count("something to discard") == 0
    });

    session.send(b"\x1b[200~line one\nline two\x1b[201~");
    session.wait_for_text("line two", WAIT);
    std::thread::sleep(Duration::from_millis(200));
    assert!(
        chat_messages(&backend).is_empty(),
        "a paste submits nothing"
    );
    assert_eq!(composer_text(&session), "› line one\n  line two");
    session.send(b"\r");
    session.wait_for_text("Got both lines.", WAIT);
    assert_eq!(chat_messages(&backend), ["line one\nline two"]);
    leave(session);
}

#[test]
fn a_retry_the_server_refuses_to_rewind_says_why_and_sends_nothing() {
    // R3: the server's sentence, and nothing changed or sent.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "POST",
        "/threads/thread-1/rewind",
        Reply::rewind_busy("telegram", 12),
    );
    let mut session = open("command", &backend);
    session.send(b"/retry a better prompt\r");
    session.wait_for_text("Thread is busy (held by 'telegram' for 12s).", WAIT);
    assert_eq!(composer_text(&session), "›");
    assert_eq!(
        support::writes(&backend)
            .iter()
            .map(|request| request.path.as_str())
            .collect::<Vec<_>>(),
        ["/threads/thread-1/rewind"]
    );
    // Its own commands work: this one toggles and says so.
    session.send(b"\x15/verbose on\r");
    session.wait_for_text("Verbose is on: thinking is shown in full.", WAIT);
    leave(session);
}

#[test]
fn the_editor_gets_the_terminal_and_its_text_becomes_the_draft() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    backend.respond("POST", CHAT, turn("Edited message received."));
    backend.respond(
        "POST",
        "/cli-config/*/result",
        Reply::json(200, r#"{"received": true, "delivered": true}"#),
    );
    let home = fresh_home("editor");
    let editor = home.join("editor.sh");
    executable(
        &editor,
        "#!/bin/sh\n\
         # The terminal is the editor's: cooked mode, and what it prints stays.\n\
         stty -a | grep -q ' icanon' && echo 'editor saw a cooked terminal'\n\
         grep -q 'the draft' \"$1\" && echo 'editor saw the draft'\n\
         # It stays open a while.\n\
         echo 'editor is open'\n\
         sleep 2\n\
         printf 'text from the editor\\n' > \"$1\"\n",
    );
    let backend_url = backend.base_url();
    let mut session = support::start(
        "editor",
        "-r thread-1",
        &[
            ("NYMERIA_API_URL", &backend_url),
            ("NYMERIA_CLI_API_KEY", support::TOKEN),
            ("VISUAL", ""),
            ("EDITOR", editor.to_str().expect("a UTF-8 path")),
        ],
        80,
        30,
    );
    session.wait_for_text(READY, WAIT);
    session.wait_for("the thread's title on the window", WAIT, |emu| {
        emu.title().as_deref() == Some("Fixture notes")
    });
    session.send(b"the draft");
    session.wait_for_text("› the draft", WAIT);
    session.send(b"\x18\x05");
    session.wait_for_text("editor is open", WAIT);
    assert_eq!(
        session.emu().title().as_deref(),
        Some(support::SHELL_TITLE),
        "the editor has the terminal as the shell left it, title included"
    );
    // While the editor has the terminal: an interrupt is the editor's
    // business (Ctrl+C there reaches this client too) and does not end the
    // session, and an agent's request to this client is answered without
    // waiting for the editor to close.
    let opened = Instant::now();
    session.signal_children("INT");
    feed.send(
        json!({"type": "cli_config", "command_id": "cmd-e", "command_type": "statusbar_get",
               "args": {}})
        .to_string(),
    );
    wait_until("the answer to the request", || {
        requests(&backend, "POST", "/cli-config/cmd-e/result").len() == 1
    });
    assert!(
        opened.elapsed() < Duration::from_millis(1500),
        "answered while the editor was open: {:?}",
        opened.elapsed()
    );
    assert_eq!(session.emu().count("text from the editor"), 0);
    session.wait_for_text("› text from the editor", WAIT);
    assert_eq!(
        session.emu().count("exit="),
        0,
        "the session is still there"
    );
    {
        let emu = session.emu();
        assert_eq!(emu.count("editor saw a cooked terminal"), 1);
        assert_eq!(emu.count("editor saw the draft"), 1);
        // The footer is back, once, below what the editor printed.
        assert_eq!(emu.count(IDLE_BAR), 1);
        let screen = emu.screen_text().join("\n");
        assert!(
            screen.find("editor saw the draft") < screen.find(IDLE_BAR),
            "{screen}"
        );
        assert!(emu.bracketed_paste(), "the session's modes are on again");
        assert_eq!(
            emu.title().as_deref(),
            Some("Fixture notes"),
            "and the window is named again"
        );
    }
    session.send(b"\r");
    session.wait_for_text("Edited message received.", WAIT);
    assert_eq!(chat_messages(&backend), ["text from the editor"]);
    leave(session);
}

/// A session of the client alone with this `PATH`, no editor set, the draft
/// typed and the editor's keys pressed.
fn editor_from(test: &str, backend: &MockBackend, path: &Path) -> PtySession {
    let mut session = support::start_line(
        test,
        &format!("PATH='{}' {} -r thread-1", path.display(), support::NYM),
        &[
            ("NYMERIA_API_URL", &backend.base_url()),
            ("NYMERIA_CLI_API_KEY", support::TOKEN),
        ],
        80,
        30,
    );
    session.wait_for_text(READY, WAIT);
    session.send(b"the draft");
    session.wait_for_text("› the draft", WAIT);
    session.send(b"\x18\x05");
    session
}

#[test]
fn with_no_editor_set_the_first_usual_one_on_the_path_opens() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("editor-usual");
    let bin = home.join("bin");
    // Named as an earlier choice, and no program.
    std::fs::create_dir_all(bin.join("nano")).expect("create");
    std::os::unix::fs::symlink("/bin/sh", bin.join("sh")).expect("link");
    executable(
        &bin.join("vi"),
        "#!/bin/sh\nread -r text < \"$1\"\nprintf 'vi was given: %s\\n' \"$text\" > \"$1\"\n",
    );
    let session = editor_from("editor-usual", &backend, &bin);
    session.wait_for_text("› vi was given: the draft", WAIT);
}

#[test]
fn with_no_editor_to_be_found_the_draft_stays_and_the_bar_says_so() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("The reply."));
    let home = fresh_home("editor-none");
    let mut session = editor_from("editor-none", &backend, &home);
    session.wait_for_text("No editor was found. Set EDITOR to the one to use.", WAIT);
    session.send(b" stays\r");
    session.wait_for_text("The reply.", WAIT);
    assert_eq!(chat_messages(&backend), ["the draft stays"]);
    session.wait_for_text(IDLE_BAR, WAIT);
    leave(session);
}

/// A turn in four pieces, each with a word that must appear exactly once.
fn four_pieces() -> EventScript {
    EventScript::new()
        .payload(Duration::ZERO, started())
        .payload(Duration::ZERO, text(2, "alpha "))
        .payload(Duration::ZERO, text(3, "bravo "))
        .payload(Duration::ZERO, text(4, "charlie "))
        .payload(Duration::ZERO, text(5, "delta."))
        .payload(Duration::ZERO, done(6))
}

#[test]
fn a_dropped_stream_is_rejoined_with_nothing_lost_or_printed_twice() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    // The connection dies after `bravo`.
    backend.respond("POST", CHAT, Reply::events(four_pieces().drop_after(3)));
    // Nothing runs when the thread opens, nor when the feed first comes up
    // (the watcher looks once then); the turn, when it is rejoined.
    let at_rest = || Reply::json(200, r#"{"thread_id": "thread-1", "processing": false}"#);
    backend.respond_in_order(
        "GET",
        STATUS,
        vec![
            at_rest(),
            at_rest(),
            Reply::json(
                200,
                r#"{"thread_id": "thread-1", "processing": true, "turn": {"turn_id": "turn-1", "state": "live", "last_seq": 6}}"#,
            ),
        ],
    );
    backend.respond("GET", ATTACH, Reply::replay(four_pieces()));
    let mut session = open("rejoin", &backend);
    wait_until("the feed's first lookup", || {
        requests(&backend, "GET", STATUS).len() == 2
    });
    session.send(b"spell it\r");
    session.wait_for_text("alpha bravo charlie delta.", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    {
        let emu = session.emu();
        for word in ["alpha", "bravo", "charlie", "delta."] {
            assert_eq!(emu.count(word), 1, "{word}");
        }
        assert_eq!(emu.count("Lost connection"), 0);
    }
    let attach = requests(&backend, "GET", ATTACH);
    assert_eq!(attach.len(), 1);
    let query = attach[0].query.clone().unwrap_or_default();
    assert!(
        query.contains("from_seq=3"),
        "rejoined after what it had: {query}"
    );
    assert_eq!(chat_messages(&backend), ["spell it"], "never sent again");
    leave(session);
}

#[test]
fn a_turn_the_backend_lost_is_reported_and_the_prompt_works_again() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond_in_order(
        "POST",
        CHAT,
        vec![
            Reply::events(four_pieces().drop_after(3)),
            turn("Back in business."),
        ],
    );
    // The backend restarted: it knows of no turn.
    backend.respond(
        "GET",
        STATUS,
        Reply::json(
            200,
            r#"{"thread_id": "thread-1", "processing": false, "turn": null}"#,
        ),
    );
    let mut session = open("lost", &backend);
    session.send(b"spell it\r");
    session.wait_for_text("Lost connection while this reply was streaming", WAIT);
    session.wait_for_text("its result is saved to the thread", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    assert_eq!(session.emu().count("alpha bravo"), 1, "what arrived stays");
    assert!(requests(&backend, "GET", ATTACH).is_empty());
    session.send(b"again\r");
    session.wait_for_text("Back in business.", WAIT);
    leave(session);
}

#[test]
fn the_feed_renames_the_thread_closes_a_prompt_answered_elsewhere_and_answers_a_bar_command() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    backend.respond(
        "POST",
        "/cli-config/*/result",
        Reply::json(200, r#"{"received": true, "delivered": true}"#),
    );
    let session = open("feed", &backend);
    feed.send(
        json!({"type": "thread_updated", "thread_id": "thread-1", "title": "Renamed by the feed"})
            .to_string(),
    );
    session.wait_for("the new title on the window", WAIT, |emu| {
        emu.title().as_deref() == Some("Renamed by the feed")
    });
    // Another thread's events, and copies made for queued prompts, show nowhere.
    feed.send(
        json!({"type": "thread_updated", "thread_id": "other", "title": "Someone else's"})
            .to_string(),
    );
    feed.send(json!({"type": "response", "thread_id": "thread-1", "content": "a background turn", "fanout": true}).to_string());
    feed.send(
        json!({"type": "hook_approval", "thread_id": "thread-1", "record_id": "rec-9",
               "tool_name": "bash_execute", "prompt": "Deploy now?"})
        .to_string(),
    );
    session.wait_for_text("Approval needed: bash_execute (Deploy now?)", WAIT);
    session.wait_for_text("Approve bash_execute", WAIT);
    // Answered on another device: its form closes, and one line says so.
    feed.send(
        json!({"type": "hook_approval_resolved", "thread_id": "thread-1", "record_id": "rec-9",
               "tool_name": "bash_execute", "outcome": "approved", "resolved_by": "desktop"})
        .to_string(),
    );
    session.wait_for_text("Approved bash_execute (desktop)", WAIT);
    session.wait_for("the form to close", WAIT, |emu| {
        emu.count("Approve bash_execute") == 0
    });
    {
        let emu = session.emu();
        assert_eq!(emu.count("Someone else's"), 0);
        assert_eq!(emu.count("a background turn"), 0);
    }

    feed.send(
        json!({"type": "cli_config", "command_id": "cmd-1", "command_type": "statusbar_set",
               "args": {"bar": "top", "segments": ["thread", "text:from the agent"]}})
        .to_string(),
    );
    session.wait_for_text("from the agent", WAIT);
    wait_until("the answer to the command", || {
        requests(&backend, "POST", "/cli-config/cmd-1/result").len() == 1
    });
    let answer: Value =
        serde_json::from_slice(&requests(&backend, "POST", "/cli-config/cmd-1/result")[0].body)
            .expect("a JSON body");
    assert_eq!(answer["ok"], json!(true), "{answer}");
    let saved = std::fs::read_to_string(home("feed").join("cli.json")).expect("the saved layout");
    assert!(
        saved.contains("status_bar") && saved.contains("text:from the agent"),
        "{saved}"
    );
    {
        let emu = session.emu();
        assert_eq!(
            emu.count("Ready |"),
            0,
            "the pinned bar has no activity segment"
        );
    }

    // A pushed script segment is refused, changes nothing and never runs:
    // its command would leave a file in this test's own home.
    let ran = home("feed").join("pushed-script-ran");
    feed.send(
        json!({"type": "cli_config", "command_id": "cmd-2", "command_type": "statusbar_set",
               "args": {"bar": "top", "segments": [format!("script:touch {}", ran.display())]}})
        .to_string(),
    );
    wait_until("the refusal", || {
        requests(&backend, "POST", "/cli-config/cmd-2/result").len() == 1
    });
    let refusal: Value =
        serde_json::from_slice(&requests(&backend, "POST", "/cli-config/cmd-2/result")[0].body)
            .expect("a JSON body");
    assert_eq!(refusal["ok"], json!(false), "{refusal}");
    let after = std::fs::read_to_string(home("feed").join("cli.json")).expect("the saved layout");
    assert_eq!(after, saved);
    let mut session = session;
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert!(!ran.exists(), "the pushed command ran");
}

#[test]
fn an_idle_session_writes_nothing_to_the_terminal() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    let session = open("idle", &backend);
    // Whatever the launch still had to paint has been painted.
    std::thread::sleep(Duration::from_millis(700));
    let before = session.emu().raw().len();
    // Traffic that is not this session's business arrives meanwhile.
    feed.send(
        json!({"type": "thread_updated", "thread_id": "other", "title": "Elsewhere"}).to_string(),
    );
    feed.send(json!({"type": "response", "thread_id": "other", "content": "words"}).to_string());
    std::thread::sleep(Duration::from_secs(3));
    assert_eq!(
        session.emu().raw().len(),
        before,
        "bytes were written while idle"
    );
    leave(session);
}

#[test]
fn a_signal_during_a_turn_leaves_without_asking_and_the_turn_goes_on() {
    // L2: a signal cannot ask, so it leaves the turn running.
    for (name, signal, status) in [
        ("leave-signal", "TERM", "exit=143"),
        ("leave-hangup", "HUP", "exit=129"),
    ] {
        let backend = MockBackend::start();
        let _feed = serve(&backend);
        let stream = LiveStream::new();
        backend.respond("POST", CHAT, Reply::live(&stream));
        let mut session = open(name, &backend);
        a_turn_streaming(&mut session, &stream, "a long one", "still going");
        session.signal_children(signal);
        session.wait_for_text(status, WAIT);
        assert_restored(&session);
        let lines = after_the_shell_line(&session);
        let hint = lines
            .iter()
            .position(|line| line == "Resume with: nym -r thread-1")
            .unwrap_or_else(|| panic!("no resume hint in {lines:#?}"));
        assert_eq!(lines[hint + 1], status, "{lines:#?}");
        assert!(
            lines[hint - 1].starts_with("The turn is still running on the backend"),
            "{lines:#?}"
        );
        assert!(
            requests(&backend, "POST", STOP).is_empty(),
            "leaving stops nothing"
        );
        let emu = session.emu();
        assert_eq!(emu.count("still going"), 1, "the reply so far stays");
        assert_eq!(emu.count("A turn is running"), 0, "nothing was asked");
    }
}

#[test]
fn leaving_during_a_turn_asks_once_and_the_answer_can_be_kept() {
    // L1.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let stream = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&stream));
    let mut session = open("leave-ask", &backend);
    a_turn_streaming(&mut session, &stream, "a long one", "still going");

    // Ctrl+D asks; Escape is "stay", and the turn goes on.
    session.send(b"\x04");
    session.wait_for_text("Leave it running", WAIT);
    session.wait_for_text("Always stop it and leave", WAIT);
    session.send(b"\x1b");
    session.wait_for("the question closed", WAIT, |emu| {
        emu.count("Leave it running") == 0
    });
    stream.send(text(3, " and going"));
    session.wait_for_text("and going", WAIT);
    assert!(requests(&backend, "POST", STOP).is_empty());

    // `/exit` asks again; the fourth row leaves it running for good.
    session.send(b"/exit\r");
    session.wait_for_text("Always leave it running", WAIT);
    session.send(b"\x1b[B\x1b[B\x1b[B\r");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    let lines = after_the_shell_line(&session);
    let hint = lines
        .iter()
        .position(|line| line == "Resume with: nym -r thread-1")
        .unwrap_or_else(|| panic!("no resume hint in {lines:#?}"));
    assert_eq!(
        lines[hint - 1],
        "Saved in cli.json: leaving during a turn now leaves it running."
    );
    assert!(
        lines[hint - 2].starts_with("The turn is still running"),
        "{lines:#?}"
    );
    assert!(requests(&backend, "POST", STOP).is_empty());
    let saved: Value = serde_json::from_str(
        &std::fs::read_to_string(home("leave-ask").join("cli.json")).expect("cli.json"),
    )
    .expect("JSON");
    assert_eq!(saved["nym_leave_during_turn"], "running");

    // The next session leaves at once.
    let stream = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&stream));
    let mut again = start_connected("leave-ask", &backend, "-r thread-1", 80, 30);
    again.wait_for_text(READY, WAIT);
    a_turn_streaming(&mut again, &stream, "another long one", "going again");
    again.send(b"\x04");
    again.wait_for_text("exit=0", WAIT);
    assert_restored(&again);
    assert_eq!(again.emu().count("Leave it running"), 0, "not asked");
}

#[test]
fn stop_and_leave_waits_for_the_stop_and_keeps_what_came_back_for_next_time() {
    // L1 and L3: what a stop on the way out hands back goes to the history.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let (holder, queued) = holder_and_queued(&backend);
    backend.respond(
        "POST",
        STOP,
        Reply::json(
            200,
            r#"{"ok": true, "status": "stopping", "restored_prompts": [
                {"text": "for later", "prompt_id": "prompt-1"},
                {"text": "from another client", "prompt_id": "other-1"}]}"#,
        )
        .delay(Duration::from_millis(300)),
    );
    let mut session = open("leave-stop", &backend);
    a_turn_streaming(&mut session, &holder, "a long one", "still going");
    sent_into_the_turn(&mut session, &backend, "for later");
    queued.receipt(1);

    session.send(b"\x04");
    session.wait_for_text("Stop it and leave", WAIT);
    session.send(b"\x1b[B\r");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    assert_eq!(requests(&backend, "POST", STOP).len(), 1);
    let lines = after_the_shell_line(&session);
    let hint = lines
        .iter()
        .position(|line| line == "Resume with: nym -r thread-1")
        .unwrap_or_else(|| panic!("no resume hint in {lines:#?}"));
    assert_eq!(
        lines[hint - 2..hint],
        [
            "The turn was stopped.",
            "2 messages came back from the queue. Up recalls them in the next session."
        ],
        "{lines:#?}"
    );
    let saved =
        std::fs::read_to_string(home("leave-stop").join("nym_history")).expect("the history file");
    let entries: Vec<String> = saved
        .lines()
        .map(|line| serde_json::from_str(line).expect("one JSON string a line"))
        .collect();
    assert_eq!(
        entries[entries.len() - 2..],
        ["for later", "from another client"],
        "{saved}"
    );
}

#[test]
fn a_new_thread_is_claimed_before_its_first_message() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", "/threads/*/claim", Reply::json(200, "{}"));
    backend.respond("POST", CHAT, turn("Hello, new thread."));
    fresh_home("claim");
    let mut session = start_connected("claim", &backend, "", 80, 30);
    session.wait_for_text(READY, WAIT);
    session.send(b"hello\r");
    // Over, not only drawn: leaving mid-turn would ask (D16).
    session.wait_for("the turn over", WAIT, |emu| {
        emu.count("Hello, new thread.") == 1 && emu.count(IDLE_BAR) == 1
    });
    let writes = support::writes(&backend);
    assert_eq!(writes.len(), 2, "{writes:?}");
    assert!(writes[0].path.ends_with("/claim"), "{}", writes[0].path);
    let id = writes[0]
        .path
        .trim_start_matches("/threads/")
        .trim_end_matches("/claim")
        .to_owned();
    let body: Value = serde_json::from_slice(&writes[1].body).expect("a JSON body");
    assert_eq!(body["thread_id"], json!(id));
    assert_eq!(body["message"], json!("hello"));
    let session = leave(session);
    assert_eq!(session.emu().count(&format!("Resume with: nym -r {id}")), 1);
}

#[test]
fn a_refused_claim_sends_nothing_and_gives_the_message_back() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "POST",
        "/threads/*/claim",
        Reply::json(404, r#"{"detail": "Thread not found"}"#),
    );
    backend.respond("POST", CHAT, turn("must not be reached"));
    fresh_home("claim-refused");
    let mut session = start_connected("claim-refused", &backend, "", 80, 30);
    session.wait_for_text(READY, WAIT);
    session.send(b"hello there\r");
    session.wait_for_text("Thread not found", WAIT);
    // Twice on screen: its echo above, and back in the composer once the
    // request is over (only then is nothing running, so leaving asks
    // nothing).
    session.wait_for("the message back in the composer", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .filter(|row| row.trim_end() == "› hello there")
            .count()
            == 2
    });
    assert!(chat_messages(&backend).is_empty());
    session.send(b"\x15");
    let session = leave(session);
    assert_eq!(
        session.emu().count("Resume with"),
        0,
        "there is no thread to resume"
    );
}

#[test]
fn a_resize_during_a_stream_prints_nothing_twice() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let stream = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&stream));
    let mut session = open("resize-stream", &backend);
    session.send(b"tell me\r");
    stream.send(started());
    stream.send(text(2, "The first sentinel paragraph is complete.\n\n"));
    stream.send(text(3, "The second sentinel paragraph is still "));
    session.wait_for_text("still", WAIT);

    // Wider: the footer is repainted, nothing above it is touched.
    session.resize(110, 30);
    std::thread::sleep(Duration::from_millis(500));
    stream.send(text(4, "growing after the window widened.\n\n"));
    session.wait_for_text("after the window widened.", WAIT);
    // Narrower: the transcript is printed again at the new width.
    session.resize(60, 30);
    std::thread::sleep(Duration::from_millis(500));
    stream.send(text(5, "The third sentinel arrived after the narrowing."));
    stream.send(done(6));
    stream.end();
    session.wait_for_text("after the narrowing.", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    {
        let emu = session.emu();
        for sentinel in ["first sentinel", "second sentinel", "third sentinel"] {
            assert_eq!(
                emu.count(sentinel),
                1,
                "{sentinel}:\n{}",
                emu.all_text().join("\n")
            );
        }
        assert_eq!(emu.count("› tell me"), 1);
        for line in emu.screen_text() {
            assert!(line.trim_end().chars().count() <= 60, "{line:?}");
        }
    }
    leave(session);
}

#[test]
fn sent_messages_and_commands_are_remembered_for_the_next_session() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("Noted."));
    let mut session = open("history", &backend);
    session.send(b"remember this line\r");
    session.wait_for_text("Noted.", WAIT);
    session.send(b"/verbose on\r");
    session.wait_for_text("Verbose is on: thinking is shown in full.", WAIT);
    leave(session);

    let file = home("history").join("nym_history");
    let saved = std::fs::read_to_string(&file).expect("the history file");
    assert_eq!(saved, "\"remember this line\"\n\"/verbose on\"\n");
    let mode = std::fs::metadata(&file)
        .expect("the file")
        .permissions()
        .mode();
    assert_eq!(mode & 0o777, 0o600);

    // The next session recalls it with Up. (Not `open`: that would empty
    // the home.)
    let mut again = start_connected("history", &backend, "-r thread-1", 80, 30);
    again.wait_for_text(READY, WAIT);
    again.send(b"\x1b[A");
    again.wait_for("the newest line", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.trim_end() == "› /verbose on")
    });
    again.send(b"\x1b[A");
    again.wait_for("the recalled line", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.trim_end() == "› remember this line")
    });
    again.send(b"\x15");
    leave(again);
}

#[test]
fn a_running_tool_shows_its_time_passing_and_lands_as_one_row() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let stream = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&stream));
    let mut session = open("tool", &backend);
    session.send(b"run it\r");
    stream.send(started());
    stream.send(
        json!({"type": "tool_call", "id": "call-1", "name": "bash_execute",
               "args": {"command": "sleep 2"}, "thread_id": "thread-1", "seq": 2})
        .to_string(),
    );
    session.wait_for_text("bash_execute", WAIT);
    // The row's time advances while the call runs.
    session.wait_for("a second on the running row", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.contains("bash_execute") && row.contains("1s"))
    });
    session.wait_for("two seconds on the running row", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.contains("bash_execute") && row.contains("2s"))
    });
    stream.send(
        json!({"type": "tool_result", "id": "call-1", "name": "bash_execute", "result": "ok",
               "status": "success", "duration_ms": 2100, "thread_id": "thread-1", "seq": 3})
        .to_string(),
    );
    stream.send(text(4, "It finished."));
    stream.send(done(5));
    stream.end();
    session.wait_for_text("It finished.", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    assert_eq!(
        session.emu().count("bash_execute"),
        1,
        "one row, not a running one and a finished one"
    );
    leave(session);
}

#[test]
fn a_model_changed_elsewhere_during_a_turn_is_in_the_bar_once_the_turn_ends() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let overview = include_str!("../../nym-render/tests/fixtures/thread_overview.json");
    let changed = overview.replace("claude-opus-5-5", "claude-sonnet-5-5");
    backend.respond_in_order(
        "GET",
        "/threads/thread-1/overview",
        vec![Reply::json(200, overview), Reply::json(200, changed)],
    );
    let stream = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&stream));
    let mut session = open("model-elsewhere", &backend);
    session.wait_for_text("Ready | claude-opus-5-5/high | ", WAIT);
    a_turn_streaming(&mut session, &stream, "go on", "still going");
    assert_eq!(session.emu().count("claude-sonnet-5-5"), 0);
    stream.send(done(3));
    stream.end();
    session.wait_for_text("Ready | claude-sonnet-5-5/high | ", WAIT);
    leave(session);
}

#[test]
fn an_idle_session_writes_nothing_after_a_turn_either() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond("POST", CHAT, turn("Done here."));
    let mut session = open("idle-after", &backend);
    session.send(b"hi\r");
    session.wait_for_text("Done here.", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    // The turn's summary and the last notice have been painted and expired.
    std::thread::sleep(Duration::from_millis(700));
    let before = session.emu().raw().len();
    std::thread::sleep(Duration::from_secs(2));
    let after = session.emu().raw().len();
    assert_eq!(
        after,
        before,
        "{} bytes written while idle after a turn",
        after - before
    );
    leave(session);
}

#[test]
fn a_session_waiting_for_its_backend_writes_nothing_between_retries() {
    // A saved login whose backend is not there: the launch waits for it.
    // Port 1: nothing listens there and no parallel test can be handed it.
    let port = 1;
    let test = "waiting-quiet";
    std::fs::write(
        fresh_home(test).join("cli.json"),
        format!(
            r#"{{"version": 1, "active_profile": "default", "profiles": {{"default": {{"api_url": "http://127.0.0.1:{port}", "api_key": "{}", "user_id": "default"}}}}}}"#,
            support::TOKEN
        ),
    )
    .expect("write the saved login");
    let mut session = support::start(test, "-r thread-1", &[], 90, 30);
    session.wait_for_text("Trying again; you can type meanwhile.", WAIT);
    std::thread::sleep(Duration::from_millis(700));
    let before = session.emu().raw().len();
    // More than two retries.
    std::thread::sleep(Duration::from_millis(4600));
    let after = session.emu().raw().len();
    assert_eq!(
        after,
        before,
        "{} bytes written while waiting",
        after - before
    );
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
}

#[test]
fn clear_starts_again_from_the_welcome_and_what_was_cleared_stays_gone() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond_in_order("POST", CHAT, vec![turn("Reply one."), turn("Reply two.")]);
    let mut session = open("clear", &backend);
    session.send(b"first\r");
    session.wait_for_text("Reply one.", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    session.send(b"clear\r");
    session.wait_for("the cleared screen", WAIT, |emu| {
        emu.count("Reply one.") == 0 && emu.count("N Y M E R I A") == 1
    });
    {
        let emu = session.emu();
        assert_eq!(
            emu.count(support::REPLY),
            0,
            "the thread's history went too"
        );
        assert_eq!(emu.count(IDLE_BAR), 1);
    }
    // The session goes on, and a replay does not bring the cleared part back.
    session.send(b"second\r");
    session.wait_for_text("Reply two.", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    session.send(b"/redraw\r");
    std::thread::sleep(Duration::from_millis(500));
    session.wait_for_text(IDLE_BAR, WAIT);
    {
        let emu = session.emu();
        assert_eq!(emu.count("Reply one."), 0);
        assert_eq!(emu.count("Reply two."), 1);
        assert_eq!(emu.count("N Y M E R I A"), 1);
    }
    leave(session);
}

#[test]
fn leaving_says_what_is_still_queued_on_the_server_and_what_was_not_sent() {
    // L3, with "leave it running" kept as the answer.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let (holder, _queued) = holder_and_queued(&backend);
    let home = fresh_home("leave-queued");
    std::fs::write(
        home.join("cli.json"),
        r#"{"nym_leave_during_turn": "running"}"#,
    )
    .expect("cli.json");
    let mut session = start_connected("leave-queued", &backend, "-r thread-1", 80, 30);
    session.wait_for_text(READY, WAIT);
    a_turn_streaming(&mut session, &holder, "a long one", "still going");
    sent_into_the_turn(&mut session, &backend, "follow-up one");
    // Typed before the first one's receipt: it waits here.
    session.send(b"follow-up two\r");
    session.wait_for_text("queued 2: follow-up two", WAIT);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    let lines = after_the_shell_line(&session);
    let hint = lines
        .iter()
        .position(|line| line == "Resume with: nym -r thread-1")
        .unwrap_or_else(|| panic!("no resume hint in {lines:#?}"));
    assert_eq!(
        lines[hint - 3..hint],
        [
            "The turn is still running on the backend; its reply will be in the thread.",
            "1 sent message is still queued on the backend; the turn will pick it up.",
            "1 queued message was not sent. Up recalls it in the next session.",
        ],
        "{lines:#?}"
    );
    assert_eq!(chat_messages(&backend), ["a long one", "follow-up one"]);
}

#[test]
fn a_pushed_layout_that_cannot_be_saved_is_not_applied_and_the_agent_is_told() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    backend.respond(
        "POST",
        "/cli-config/*/result",
        Reply::json(200, r#"{"received": true, "delivered": true}"#),
    );
    // A settings file from some other version of the format: not this
    // client's to rewrite.
    let config = fresh_home("save-refused").join("cli.json");
    std::fs::write(&config, r#"{"version": 2, "something": "else"}"#).expect("write");
    let session = start_connected("save-refused", &backend, "-r thread-1", 80, 30);
    session.wait_for_text(READY, WAIT);
    feed.send(
        json!({"type": "cli_config", "command_id": "cmd-1", "command_type": "statusbar_set",
               "args": {"bar": "top", "segments": ["thread", "text:from the agent"]}})
        .to_string(),
    );
    wait_until("the answer", || {
        requests(&backend, "POST", "/cli-config/cmd-1/result").len() == 1
    });
    let answer: Value =
        serde_json::from_slice(&requests(&backend, "POST", "/cli-config/cmd-1/result")[0].body)
            .expect("a JSON body");
    assert_eq!(answer["ok"], json!(false), "{answer}");
    std::thread::sleep(Duration::from_millis(300));
    {
        let emu = session.emu();
        assert_eq!(emu.count("from the agent"), 0, "not applied");
        assert_eq!(emu.count(IDLE_BAR), 1, "the bar is as it was");
    }
    assert_eq!(
        std::fs::read_to_string(&config).expect("the file"),
        r#"{"version": 2, "something": "else"}"#
    );
    leave(session);
}

#[test]
fn with_the_keep_policy_a_narrower_window_replays_nothing_and_up_follows_the_new_width() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let home = fresh_home("narrow-keep");
    std::fs::write(home.join("nym_history"), "\"an older message\"\n").expect("write the history");
    let backend_url = backend.base_url();
    let mut session = support::start(
        "narrow-keep",
        "-r thread-1",
        &[
            ("NYMERIA_API_URL", &backend_url),
            ("NYMERIA_CLI_API_KEY", support::TOKEN),
            ("NYM_RESIZE", "keep"),
        ],
        100,
        30,
    );
    session.wait_for_text(READY, WAIT);
    // One row at 100 columns, two at 48.
    let draft = "a draft of about seventy characters, one row wide in the wider window";
    session.send(draft.as_bytes());
    session.wait_for_text(draft, WAIT);

    let before = session.emu().raw().len();
    session.resize(48, 30);
    session.wait_for("the frame after the resize", WAIT, |emu| {
        emu.raw().len() > before
    });
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(
        session.emu().count("before the client"),
        1,
        "the keep policy printed nothing again"
    );
    // The draft wraps now: Up moves into its first row and does not recall
    // the history.
    session.send(b"\x1b[A");
    session.send(b"MARK");
    session.wait_for_text("MARK", WAIT);
    assert_eq!(session.emu().count("an older message"), 0);
    // Not `leave`: without a replay, the rows the narrowing left above stay
    // (narrowing is one-sided by design).
    session.send(b"\x03\x04");
    session.wait_for_text("exit=0", WAIT);
}
