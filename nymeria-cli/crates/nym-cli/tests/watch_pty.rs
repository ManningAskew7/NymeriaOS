//! Turns this client did not start, and the prompts a turn waits on, with
//! the real binary in a pseudo-terminal against the mock backend (plan-m5
//! behaviors W1, W2, W3, W6, W11, P1, P3, P7 and N1). The turns of W1 to W3
//! are the shared fixtures of `conformance/cli/watch/`, played as the dev
//! stack recorded them: the feed's copies and the attach stream's.

mod support;

use std::path::PathBuf;
use std::time::{Duration, Instant};

use nym_testkit::backend::{
    EventScript, Gate, LiveStream, MockBackend, QueuedStream, RecordedRequest, Reply,
};
use nym_testkit::payloads;
use nym_testkit::pty::PtySession;
use serde_json::{Value, json};
use support::{
    IDLE_BAR, READY, REPLY, WAIT, after_the_shell_line, assert_restored, fresh_home, serve,
    start_connected,
};

const CHAT: &str = "/chat";
const STOP: &str = "/threads/thread-1/stop";
const STATUS: &str = "/threads/thread-1/status";
const ATTACH: &str = "/threads/thread-1/turn/stream";
const RESOLVE: &str = "/hooks/approvals/rec-1/resolve";
/// How a turn whose buffer is gone ends on screen, as an own turn's does
/// (D67 to D70).
const W9_GONE: &str = "Lost connection while this reply was streaming and could not rejoin it.";

/// A scenario of `conformance/cli/watch/`.
fn fixture(id: &str) -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .join("../../../conformance/cli/watch")
        .join(id)
}

/// The payloads of a scenario's `file` (`feed.jsonl`, `attach.jsonl`), in
/// order.
fn recorded(id: &str, file: &str) -> Vec<String> {
    let text = std::fs::read_to_string(fixture(id).join(file)).expect("the fixture");
    text.lines()
        .map(|line| {
            let line: Value = serde_json::from_str(line).expect("a fixture line");
            line["data"].to_string()
        })
        .collect()
}

/// The scenario's attach stream, as the server's turn buffer replays it.
fn attach_stream(id: &str) -> Reply {
    let script = recorded(id, "attach.jsonl")
        .into_iter()
        .fold(EventScript::new(), |script, payload| {
            script.payload(Duration::ZERO, payload)
        });
    Reply::replay(script)
}

fn recorded_status(id: &str) -> Reply {
    Reply::json(
        200,
        std::fs::read_to_string(fixture(id).join("status.json")).expect("the status"),
    )
}

/// The status of a thread nothing runs on.
fn at_rest() -> Reply {
    Reply::json(200, payloads::status("thread-1", None).to_string())
}

fn requests(backend: &MockBackend, method: &str, path: &str) -> Vec<RecordedRequest> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.method == method && request.path == path)
        .collect()
}

fn chat_messages(backend: &MockBackend) -> Vec<String> {
    requests(backend, "POST", CHAT)
        .iter()
        .map(|request| {
            let body: Value = serde_json::from_slice(&request.body).expect("a JSON body");
            body["message"].as_str().expect("a message").to_owned()
        })
        .collect()
}

fn wait_until(what: &str, ready: impl Fn() -> bool) {
    let deadline = Instant::now() + WAIT;
    while !ready() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(15));
    }
}

/// A session on the fixture thread, its history drawn: the thread is open
/// and the watcher at rest.
fn open(test: &str, backend: &MockBackend, columns: u16) -> PtySession {
    fresh_home(test);
    let session = start_connected(test, backend, "-r thread-1", columns, 30);
    session.wait_for_text(READY, WAIT);
    session.wait_for_text(REPLY, WAIT);
    session
}

fn leave(mut session: PtySession) {
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
}

/// The feed is up, and the watcher's one lookup for what may have started
/// between the thread's status read and the feed listening has been made.
fn feed_looked_once(backend: &MockBackend) {
    wait_until("the feed's first lookup", || {
        requests(backend, "GET", STATUS).len() == 2
    });
}

/// The feed says something changed, and the screen shows it: whatever the
/// feed sent before it was read.
fn feed_read_up_to_here(session: &PtySession, feed: &LiveStream, title: &str) {
    feed.send(
        json!({"type": "thread_updated", "thread_id": "thread-1", "title": title}).to_string(),
    );
    session.wait_for_text(title, WAIT);
}

/// The row of the line holding `text`, from the client's own output on.
fn row_of(lines: &[String], text: &str) -> usize {
    lines
        .iter()
        .position(|line| line.contains(text))
        .unwrap_or_else(|| panic!("no {text:?} in {lines:#?}"))
}

// ----- W1, W2, W3: drawn once ---------------------------------------------------

#[test]
fn w1_a_scheduled_task_that_fires_at_rest_is_drawn_once_behind_its_marker() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    backend.respond_in_order(
        "GET",
        STATUS,
        vec![at_rest(), at_rest(), recorded_status("scheduled-task")],
    );
    let stream_answers = Gate::new();
    backend.respond(
        "GET",
        ATTACH,
        attach_stream("scheduled-task").after(&stream_answers),
    );
    let session = open("watch-w1", &backend, 80);
    feed_looked_once(&backend);
    let mirrored = recorded("scheduled-task", "feed.jsonl");
    feed.send(mirrored[0].clone());
    wait_until("the turn attached", || {
        requests(&backend, "GET", ATTACH).len() == 1
    });
    // The marker stands in while the stream is on the way, and the bar says
    // a turn runs.
    session.wait_for("the marker and a busy bar", WAIT, |emu| {
        emu.count("autonomous") == 1 && emu.count(IDLE_BAR) == 0
    });
    // The feed's copies of the same turn draw nothing.
    for payload in &mirrored[1..] {
        feed.send(payload.clone());
    }
    feed_read_up_to_here(&session, &feed, "After the copies");
    assert_eq!(session.emu().count("Tide Tables"), 0);

    stream_answers.open();
    session.wait_for("the turn drawn and over", WAIT, |emu| {
        emu.count("Tide Tables") == 1 && emu.count(IDLE_BAR) == 1
    });
    {
        let emu = session.emu();
        assert_eq!(
            emu.count("Small printed numbers promise the sea's return,"),
            1
        );
        assert_eq!(emu.count("autonomous"), 1, "one marker");
    }
    let lines = after_the_shell_line(&session);
    assert!(
        row_of(&lines, "autonomous") < row_of(&lines, "Tide Tables"),
        "{lines:#?}"
    );
    assert_eq!(requests(&backend, "GET", ATTACH).len(), 1);
    leave(session);
}

#[test]
fn w2_another_devices_message_is_shown_then_its_turn_is_drawn_live_once() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    backend.respond_in_order(
        "GET",
        STATUS,
        vec![at_rest(), at_rest(), recorded_status("other-device-turn")],
    );
    backend.respond("GET", ATTACH, attach_stream("other-device-turn"));
    let session = open("watch-w2", &backend, 80);
    feed_looked_once(&backend);
    feed.send(recorded("other-device-turn", "feed.jsonl")[0].clone());
    session.wait_for("the turn drawn and over", WAIT, |emu| {
        emu.count("Counting gives your mind") == 1 && emu.count(IDLE_BAR) == 1
    });
    let emu = session.emu();
    assert_eq!(emu.count("Do not use any tools. Write the numbers"), 1);
    drop(emu);
    let lines = after_the_shell_line(&session);
    assert!(
        row_of(&lines, "Do not use any tools. Write the numbers")
            < row_of(&lines, "Counting gives your mind"),
        "the message above its turn: {lines:#?}"
    );
    // At rest again, the status is not read on a timer (D138): once at the
    // open, once when the feed first came up, once for the message.
    std::thread::sleep(Duration::from_millis(1500));
    assert_eq!(requests(&backend, "GET", STATUS).len(), 3);
    leave(session);
}

#[test]
fn w3_a_thread_opened_mid_turn_draws_its_history_to_the_turns_message_then_the_turn() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    // History as the server lists it with hidden anchors, the turn's reply
    // already in it; the status a live turn anchored on the hidden wakeup.
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::history_fixture(fixture("scheduled-task")).expect("the history"),
    );
    backend.respond("GET", STATUS, recorded_status("scheduled-task"));
    backend.respond("GET", ATTACH, attach_stream("scheduled-task"));
    fresh_home("watch-w3");
    let session = start_connected("watch-w3", &backend, "-r thread-1", 80, 30);
    session.wait_for("the turn drawn and over", WAIT, |emu| {
        emu.count("Tide Tables") == 1 && emu.count(IDLE_BAR) == 1
    });
    {
        let emu = session.emu();
        // Nothing before the turn is missing...
        assert_eq!(emu.count("This is a test thread named scrubbed-1"), 1);
        assert_eq!(emu.count("Counting gives your mind"), 1);
        // ...and nothing of it is there twice.
        assert_eq!(
            emu.count("Small printed numbers promise the sea's return,"),
            1
        );
        assert_eq!(emu.count("autonomous"), 1);
    }
    let lines = after_the_shell_line(&session);
    assert!(
        row_of(&lines, "Counting gives your mind") < row_of(&lines, "autonomous")
            && row_of(&lines, "autonomous") < row_of(&lines, "Tide Tables"),
        "{lines:#?}"
    );
    assert_eq!(requests(&backend, "GET", ATTACH).len(), 1);
    leave(session);
}

#[test]
fn w11_a_thread_opened_mid_turn_at_launch_is_stopped_on_that_thread_by_ctrl_c() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::json(
            200,
            json!({"thread_id": "thread-1", "messages": [
                {"role": "user", "content": "Earlier question.", "message_id": "m-1"},
                {"role": "assistant", "content": "Earlier answer."},
                {"role": "user", "content": "Asked from the phone.", "message_id": "m-phone"},
            ]})
            .to_string(),
        ),
    );
    let turn = payloads::turn("turn-7", "m-phone", "user", "");
    backend.respond(
        "GET",
        STATUS,
        Reply::json(
            200,
            payloads::status("thread-1", Some(turn.clone())).to_string(),
        ),
    );
    let attached = LiveStream::new();
    backend.respond("GET", ATTACH, Reply::live(&attached));
    backend.respond(
        "POST",
        STOP,
        Reply::json(200, r#"{"ok": true, "status": "stopping"}"#),
    );
    fresh_home("watch-launch-mid-turn");
    let mut session = start_connected("watch-launch-mid-turn", &backend, "-r thread-1", 80, 30);
    attached.send(payloads::turn_attach("thread-1", &turn).to_string());
    attached.send(
        json!({"type": "response", "content": "The phone's answer begins.",
               "thread_id": "thread-1", "seq": 2})
        .to_string(),
    );
    session.wait_for_text("The phone's answer begins.", WAIT);
    assert_eq!(session.emu().count(IDLE_BAR), 0, "the bar says a turn runs");
    session.send(b"\x03");
    session.wait_for_text("Stop requested.", WAIT);
    let stops = requests(&backend, "POST", STOP);
    assert_eq!(stops.len(), 1, "the stop names the open thread");
    attached.send(
        json!({"type": "error", "content": "Operation was cancelled.", "code": "cancelled",
               "thread_id": "thread-1", "seq": 3})
        .to_string(),
    );
    attached.send(json!({"type": "done", "thread_id": "thread-1", "seq": 4}).to_string());
    attached.end();
    session.wait_for_text(IDLE_BAR, WAIT);
    // Live check L4: the stop's word leaves with the turn, in the frame that
    // shows it settled (not once its notice time is up).
    let emu = session.emu();
    assert_eq!(emu.count("Stop requested."), 0);
    assert_eq!(emu.count("The phone's answer begins."), 1);
    drop(emu);
    leave(session);
}

// ----- W6: said, not drawn ---------------------------------------------------------

#[test]
fn w6_a_turn_with_no_message_to_place_is_said_and_its_end_told_with_nothing_of_it_drawn() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut turn = payloads::turn("turn-9", "", "user", "");
    turn["user_message_id"] = Value::Null;
    backend.respond(
        "GET",
        STATUS,
        Reply::json(
            200,
            payloads::status("thread-1", Some(turn.clone())).to_string(),
        ),
    );
    let stream_answers = Gate::new();
    backend.respond(
        "GET",
        ATTACH,
        Reply::replay(
            EventScript::new()
                .payload(
                    Duration::ZERO,
                    payloads::turn_attach("thread-1", &turn).to_string(),
                )
                .payload(
                    Duration::ZERO,
                    json!({"type": "response", "content": "words nobody sees",
                           "thread_id": "thread-1", "seq": 3})
                    .to_string(),
                )
                .payload(
                    Duration::ZERO,
                    json!({"type": "done", "thread_id": "thread-1", "seq": 4}).to_string(),
                ),
        )
        .after(&stream_answers),
    );
    let session = open("watch-w6", &backend, 100);
    session.wait_for_text("cannot be shown live: it carries on an earlier turn", WAIT);
    assert_eq!(session.emu().count(IDLE_BAR), 1, "nothing of it on screen");
    stream_answers.open();
    session.wait_for_text("The turn that was not shown has ended.", WAIT);
    let emu = session.emu();
    assert_eq!(emu.count("words nobody sees"), 0);
    assert_eq!(emu.count("cannot be shown live"), 1);
    drop(emu);
    leave(session);
}

// ----- W9: the turn's buffer gone at attach time ------------------------------------

#[test]
fn w9_an_attach_answered_410_ends_the_turn_with_one_line_and_nothing_twice() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    let turn = payloads::turn("turn-7", "m-phone", "user", "");
    backend.respond_in_order(
        "GET",
        STATUS,
        vec![
            at_rest(),
            at_rest(),
            Reply::json(
                200,
                payloads::status("thread-1", Some(turn.clone())).to_string(),
            ),
        ],
    );
    backend.respond(
        "GET",
        ATTACH,
        Reply::json(
            410,
            r#"{"detail": "The turn's buffer no longer replays from there."}"#,
        ),
    );
    let session = open("watch-w9-410", &backend, 100);
    feed_looked_once(&backend);
    feed.send(payloads::message_added("thread-1", "sent from the phone").to_string());
    session.wait_for_text(W9_GONE, WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    std::thread::sleep(Duration::from_millis(300));
    let emu = session.emu();
    assert_eq!(emu.count("sent from the phone"), 1);
    assert_eq!(emu.count(W9_GONE), 1);
    assert_eq!(emu.count("failed after"), 1, "one summary line");
    drop(emu);
    assert_eq!(requests(&backend, "GET", ATTACH).len(), 1, "asked once");
    leave(session);
}

// ----- W11: steering, stopping and leaving -------------------------------------------

/// A turn of another device's on screen: its stream is `attached`.
fn watching(backend: &MockBackend, test: &str, columns: u16) -> (PtySession, LiveStream) {
    let feed = serve(backend);
    let turn = payloads::turn("turn-7", "m-phone", "user", "");
    backend.respond_in_order(
        "GET",
        STATUS,
        vec![
            at_rest(),
            at_rest(),
            Reply::json(
                200,
                payloads::status("thread-1", Some(turn.clone())).to_string(),
            ),
        ],
    );
    let attached = LiveStream::new();
    backend.respond("GET", ATTACH, Reply::live(&attached));
    let session = open(test, backend, columns);
    feed_looked_once(backend);
    feed.send(payloads::message_added("thread-1", "sent from the phone").to_string());
    attached.send(payloads::turn_attach("thread-1", &turn).to_string());
    attached.send(
        json!({"type": "turn_started", "turn_id": "turn-7", "thread_id": "thread-1", "seq": 1})
            .to_string(),
    );
    attached.send(
        json!({"type": "response", "content": "The phone's answer begins.",
               "thread_id": "thread-1", "seq": 2})
        .to_string(),
    );
    session.wait_for_text("The phone's answer begins.", WAIT);
    assert_eq!(session.emu().count("sent from the phone"), 1);
    (session, attached)
}

#[test]
fn w11_a_message_typed_during_a_watched_turn_goes_into_it_and_ctrl_c_asks_one_stop() {
    let backend = MockBackend::start();
    let queued = QueuedStream::new("thread-1", "prompt-1");
    backend.respond("POST", CHAT, queued.reply());
    let answer = Gate::new();
    backend.respond(
        "POST",
        STOP,
        Reply::json(
            200,
            r#"{"ok": true, "status": "stopping",
                "restored_prompts": [{"text": "plain words", "prompt_id": "prompt-1"}]}"#,
        )
        .after(&answer),
    );
    let (mut session, attached) = watching(&backend, "watch-w11-steer", 80);
    assert_eq!(session.emu().count(IDLE_BAR), 0, "the bar says a turn runs");

    // A plain message goes into the turn and waits in the panel.
    session.send(b"plain words\r");
    session.wait_for_text("queued 1: plain words", WAIT);
    wait_until("the message sent", || chat_messages(&backend).len() == 1);
    assert_eq!(chat_messages(&backend), ["plain words"]);
    queued.receipt(1);

    // Ctrl+C asks one stop, however often it is pressed.
    session.send(b"\x03");
    session.wait_for_text("Stopping...", WAIT);
    // Two more while the first is out; the key typed after them shows only
    // once they were read.
    session.send(b"\x03\x03x");
    session.wait_for("the presses read", WAIT, |emu| emu.count("› x") == 1);
    session.send(b"\x15");
    session.wait_for("an empty composer", WAIT, |emu| emu.count("› x") == 0);
    queued.restored();
    session.wait_for("the row gone", WAIT, |emu| emu.count("queued 1:") == 0);
    answer.open();
    session.wait_for_text("Stop requested; 1 queued message returned", WAIT);
    assert_eq!(requests(&backend, "POST", STOP).len(), 1);

    attached.send(
        json!({"type": "error", "content": "Operation was cancelled.", "code": "cancelled",
               "thread_id": "thread-1", "seq": 3})
        .to_string(),
    );
    attached.send(json!({"type": "done", "thread_id": "thread-1", "seq": 4}).to_string());
    attached.end();
    session.wait_for_text(IDLE_BAR, WAIT);
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(
        chat_messages(&backend),
        ["plain words"],
        "nothing sent again"
    );
    assert_eq!(requests(&backend, "POST", STOP).len(), 1);
    assert_eq!(
        session.emu().count("› plain words"),
        1,
        "the message is back in the composer"
    );
    // Cleared, so Ctrl+D leaves.
    session.send(b"\x03");
    session.wait_for("an empty composer", WAIT, |emu| {
        emu.count("› plain words") == 0
    });
    leave(session);
}

#[test]
fn w11_leaving_during_a_watched_turn_never_asks_and_says_the_turn_runs_on() {
    let backend = MockBackend::start();
    let (mut session, _attached) = watching(&backend, "watch-w11-leave", 120);
    // One Ctrl+D: a question would wait for an answer.
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
    let lines = after_the_shell_line(&session);
    let hint = row_of(&lines, "Resume with: nym -r thread-1");
    assert_eq!(
        lines[hint - 1],
        "The turn started elsewhere is still running on the server; its reply will be in the \
         thread.",
        "{lines:#?}"
    );
    assert!(
        requests(&backend, "POST", STOP).is_empty(),
        "nothing stopped"
    );
}

// ----- P1, P3, P7: prompts answered from a form ---------------------------------------

#[test]
fn p1_p3_an_approval_opens_a_form_that_ignores_an_early_enter_and_sends_the_row_chosen() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    backend.respond(
        "POST",
        RESOLVE,
        Reply::json(200, r#"{"record_id": "rec-1", "approved": false}"#),
    );
    let mut session = open("prompt-p1", &backend, 80);
    // The form cannot open before the feed's event is sent: a key read
    // less than the guard after this was read within it.
    let sent_at = Instant::now();
    feed.send(
        payloads::hook_approval("thread-1", "rec-1", "bash_execute", "rm -rf build").to_string(),
    );
    session.wait_for_text("Approve tool call bash_execute?  (1/2)", WAIT);
    {
        let emu = session.emu();
        assert_eq!(emu.count("Approve bash_execute"), 1, "the approve row");
        assert!(emu.count("rm -rf build") >= 1, "the arguments preview");
        assert_eq!(emu.count("Deny"), 1, "the deny row");
    }
    // Enter at once, then Down: the cursor moving says the Enter was read,
    // within the guard, and it sent nothing.
    session.send(b"\r\x1b[B");
    session.wait_for("the Enter read", WAIT, |emu| {
        emu.count("Approve tool call bash_execute?  (2/2)") == 1
            || !requests(&backend, "POST", RESOLVE).is_empty()
    });
    let answered = !requests(&backend, "POST", RESOLVE).is_empty();
    if answered {
        // A box too loaded to read the Enter within the guard: only then
        // may it have sent the row under the cursor.
        assert!(
            sent_at.elapsed() >= Duration::from_millis(750),
            "an Enter read within the guard sent an answer"
        );
        leave(session);
        return;
    }

    // Past the guard, Enter sends the row under the cursor.
    std::thread::sleep(Duration::from_millis(800));
    session.send(b"\r");
    session.wait_for_text("Denied bash_execute", WAIT);
    let sent = requests(&backend, "POST", RESOLVE);
    assert_eq!(sent.len(), 1);
    let body: Value = serde_json::from_slice(&sent[0].body).expect("a JSON body");
    assert_eq!(body["approved"], json!(false), "{body}");
    session.wait_for("the form closed", WAIT, |emu| {
        emu.count("Approve tool call bash_execute?") == 0
    });
    // The feed's word of the same end prints no second line.
    feed.send(
        payloads::hook_approval_resolved("thread-1", "rec-1", "bash_execute", "denied").to_string(),
    );
    feed_read_up_to_here(&session, &feed, "After the answer");
    assert_eq!(session.emu().count("Denied bash_execute"), 1);
    leave(session);
}

#[test]
fn p7_a_prompt_waiting_when_the_thread_opens_gets_a_form_and_one_elsewhere_a_notice() {
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/hooks/approvals",
        Reply::json(
            200,
            json!({"approvals": [
                payloads::hook_approval("thread-9", "rec-2", "web_fetch", "https://example.test"),
                payloads::hook_approval("thread-1", "rec-1", "bash_execute", "make deploy"),
            ]})
            .to_string(),
        ),
    );
    backend.respond(
        "GET",
        "/llm/fallback-approvals",
        Reply::json(200, r#"{"approvals": []}"#),
    );
    let session = open("prompt-p7", &backend, 120);
    session.wait_for_text("Approve tool call bash_execute?  (1/2)", WAIT);
    session.wait_for_text("Approval needed: web_fetch (thread thread-9)", WAIT);
    assert_eq!(session.emu().count("Approve tool call web_fetch"), 0);
    leave(session);
}

// ----- N1: notices on the feed ----------------------------------------------------------

fn auth_prompt(thread: &str, prompt_id: &str, seq: Option<u64>) -> String {
    let mut payload = json!({"type": "auth_prompt", "thread_id": thread, "task_id": "",
        "prompt_id": prompt_id, "event_id": "e-1", "display_name": "GitHub",
        "request_code": "gh-7", "connect_url": "https://example.test/connect"});
    if let Some(seq) = seq {
        payload["seq"] = Value::from(seq);
    }
    payload.to_string()
}

#[test]
fn n1_a_credential_request_is_shown_once_from_the_feed_and_its_turn_and_not_for_another_thread() {
    let backend = MockBackend::start();
    let feed = serve(&backend);
    let holder = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&holder));
    let mut session = open("notice-n1", &backend, 120);
    session.send(b"use my account\r");
    holder.send(
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})
            .to_string(),
    );
    feed.send(auth_prompt("thread-1", "p-1", None));
    session.wait_for_text("Credential needed: GitHub.", WAIT);
    // The turn's own copy of it.
    holder.send(auth_prompt("thread-1", "p-1", Some(2)));
    holder.send(
        json!({"type": "response", "content": "Carrying on once it is connected.",
               "thread_id": "thread-1", "seq": 3})
        .to_string(),
    );
    session.wait_for_text("Carrying on once it is connected.", WAIT);
    // Another thread's request is not this one's.
    feed.send(auth_prompt("thread-2", "p-2", None));
    feed_read_up_to_here(&session, &feed, "After the requests");
    holder.send(json!({"type": "done", "thread_id": "thread-1", "seq": 4}).to_string());
    holder.end();
    session.wait_for_text(IDLE_BAR, WAIT);
    assert_eq!(session.emu().count("Credential needed: GitHub."), 1);
    leave(session);
}
