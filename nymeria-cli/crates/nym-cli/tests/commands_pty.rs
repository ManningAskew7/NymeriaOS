//! Slash commands and forms with the real binary in a pseudo-terminal,
//! against the mock backend serving the recorded catalogs, exchanges and
//! form results of `conformance/cli/commands/` and `conformance/cli/forms/`.
//! The expected behaviors of the milestone 3 plan (EB): a typed line reaches
//! the server as typed (1), chat-stream commands go as messages (3, 4),
//! a new alias works at once (6), a command runs during a reply (7), the
//! panel (8, 10, 11, 12), results and errors (13, 15), forms (16 to 21), a
//! thread switch (23), the history rule (25), `/help` (26), and what never
//! happens to scrollback or an idle terminal (27); plus the thread a
//! command runs on before the first message, and what leaving says.

mod support;

use std::path::PathBuf;
use std::time::{Duration, Instant};

use nym_testkit::backend::{
    EventScript, LiveStream, MockBackend, RecordedRequest, Reply, corpus_commands_dir,
    corpus_stream,
};
use nym_testkit::emu::Emu;
use nym_testkit::pty::PtySession;
use serde_json::{Value, json};
use support::{
    HEALTH, IDLE_BAR, READY, REPLY, WAIT, after_the_shell_line, fresh_home, home, leave, serve,
    start_connected,
};

const EXECUTE: &str = "/commands/execute";
const CHAT: &str = "/chat";
const DOWN: &[u8] = b"\x1b[B";
const UP: &[u8] = b"\x1b[A";

fn read_json(path: PathBuf) -> Value {
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

fn corpus(name: &str) -> Value {
    read_json(corpus_commands_dir().join(name))
}

/// A recorded exchange's response body.
fn exchange(id: &str) -> Value {
    corpus("exchanges.json")
        .as_array()
        .expect("a list")
        .iter()
        .find(|exchange| exchange["id"] == id)
        .cloned()
        .unwrap_or_else(|| panic!("no exchange {id}"))
}

/// A form fixture's command result.
fn form_result(id: &str) -> Value {
    read_json(
        corpus_commands_dir()
            .join("../forms/fixtures")
            .join(format!("{id}.json")),
    )["response"]
        .clone()
}

fn reply(body: &Value) -> Reply {
    Reply::json(200, body.to_string())
}

fn said(text: &str) -> Value {
    json!({"success": true, "level": "info", "command": "x", "markdown": text})
}

/// The backend of `support::serve`, with the recorded admin catalog.
fn serve_commands(backend: &MockBackend) -> LiveStream {
    let feed = serve(backend);
    backend.respond("GET", "/commands", reply(&corpus("catalog-admin.json")));
    feed
}

fn requests(backend: &MockBackend, method: &str, path: &str) -> Vec<RecordedRequest> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.method == method && request.path == path)
        .collect()
}

fn bodies(backend: &MockBackend, method: &str, path: &str) -> Vec<Value> {
    requests(backend, method, path)
        .iter()
        .map(|request| serde_json::from_slice(&request.body).expect("a JSON body"))
        .collect()
}

/// The lines the server was asked to run, in order.
fn executed(backend: &MockBackend) -> Vec<String> {
    bodies(backend, "POST", EXECUTE)
        .iter()
        .map(|body| body["command"].as_str().expect("a line").to_owned())
        .collect()
}

fn chat_messages(backend: &MockBackend) -> Vec<String> {
    bodies(backend, "POST", CHAT)
        .iter()
        .map(|body| body["message"].as_str().expect("a message").to_owned())
        .collect()
}

fn wait_until(what: &str, ready: impl Fn() -> bool) {
    let deadline = Instant::now() + WAIT;
    while !ready() {
        assert!(Instant::now() < deadline, "timed out waiting for {what}");
        std::thread::sleep(Duration::from_millis(15));
    }
}

/// The composer's rows: the ones between its two rules.
fn composer_of(emu: &Emu) -> String {
    let screen = emu.screen_text();
    let is_rule = |row: &String| {
        let row = row.trim_end();
        row.chars().count() > 10 && row.chars().all(|c| c == '─')
    };
    let bottom = screen
        .iter()
        .rposition(is_rule)
        .expect("the composer's bottom rule");
    let top = screen[..bottom]
        .iter()
        .rposition(|row| row.starts_with('─'))
        .expect("the composer's top rule");
    screen[top + 1..bottom]
        .iter()
        .map(|row| row.trim_end().to_owned())
        .collect::<Vec<_>>()
        .join("\n")
}

fn composer_text(session: &PtySession) -> String {
    composer_of(&session.emu())
}

/// Escape alone: then long enough that the next key is not its Alt form.
fn escape(session: &mut PtySession) {
    session.send(b"\x1b");
    std::thread::sleep(Duration::from_millis(250));
}

/// A session on the fixture thread, connected and holding the catalog.
fn open(test: &str, backend: &MockBackend) -> PtySession {
    open_with(test, backend, "-r thread-1", 80, 30)
}

fn open_with(
    test: &str,
    backend: &MockBackend,
    arguments: &str,
    columns: u16,
    rows: u16,
) -> PtySession {
    fresh_home(test);
    let mut session = start_connected(test, backend, arguments, columns, rows);
    session.wait_for_text(READY, WAIT);
    // A row only the server's catalog has: the fetch has answered.
    session.send(b"/restart");
    session.wait_for_text("/restart api", WAIT);
    session.send(b"\x15");
    session.wait_for("the panel closed", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .all(|row| !row.contains("/restart api"))
    });
    session
}

/// A short turn on `thread` that says `content`.
fn turn_on(thread: &str, content: &str) -> Reply {
    let payload = |value: Value| value.to_string();
    Reply::events(
        EventScript::new()
            .payload(
                Duration::ZERO,
                payload(json!({"type": "turn_started", "turn_id": "turn-9", "thread_id": thread, "seq": 1})),
            )
            .payload(
                Duration::ZERO,
                payload(json!({"type": "response", "content": content, "thread_id": thread, "seq": 2})),
            )
            .payload(
                Duration::ZERO,
                payload(json!({"type": "done", "thread_id": thread, "model": "model-x", "seq": 3})),
            ),
    )
}

#[test]
fn a_typed_command_reaches_the_server_as_typed_and_its_result_is_printed_once() {
    // EB1, EB13, EB27.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    let quoted = exchange("quoted-spaces");
    backend.respond("POST", EXECUTE, reply(&quoted["response"]["body"]));
    let mut session = open("cmd-typed", &backend);
    session.send(b"/thread rename \"corpus  two  spaces\"\r");
    session.wait_for_text("Renamed to", WAIT);
    // The whole request, as the Python client sends it, the line untouched.
    assert_eq!(
        bodies(&backend, "POST", EXECUTE),
        [quoted["request"]["body"].clone()]
    );
    let echo = "› /thread rename \"corpus  two  spaces\"";
    assert_eq!(session.emu().count(echo), 1);
    // The bar names the thread as the result's hint said.
    session.wait_for("the new title in the bar", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.contains("Ready") && row.contains("corpus"))
    });
    // A replay draws the exchange once more, in place of the first.
    let clears = |emu: &Emu| {
        emu.raw()
            .windows(4)
            .filter(|bytes| bytes == b"\x1b[3J")
            .count()
    };
    let before = clears(&session.emu());
    session.send(b"/redraw\r");
    session.wait_for("the replay", WAIT, |emu| clears(emu) > before);
    session.wait_for_text(IDLE_BAR, WAIT);
    {
        let emu = session.emu();
        assert_eq!(emu.count(echo), 1, "{:#?}", emu.all_text());
    }
    assert_eq!(session.emu().count("Renamed to"), 1);
    leave(session);
}

#[test]
fn a_command_typed_during_a_reply_runs_at_once_and_lands_after_it() {
    // EB7, and the bar while it is out.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    let stream = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&stream));
    backend.respond(
        "POST",
        EXECUTE,
        reply(&said("STATUS-OUTPUT-LINE")).delay(Duration::from_millis(1500)),
    );
    let mut session = open("cmd-during-turn", &backend);
    session.send(b"tell me a story\r");
    stream.send(
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})
            .to_string(),
    );
    stream.send(
        json!({"type": "response", "content": "First part of the story. ", "thread_id": "thread-1", "seq": 2})
            .to_string(),
    );
    session.wait_for_text("First part", WAIT);
    session.send(b"/status\r");
    session.wait_for_text("Running /status", WAIT);
    // Sent during the turn (the bar says so before the request lands).
    wait_until("the command sent", || executed(&backend) == ["/status"]);
    assert!(
        session.emu().count("STATUS-OUTPUT-LINE") == 0,
        "its answer is held back"
    );
    session.wait_for_text("STATUS-OUTPUT-LINE", WAIT);
    stream.send(
        json!({"type": "response", "content": "Second part came after.", "thread_id": "thread-1", "seq": 3})
            .to_string(),
    );
    stream.send(
        json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 4}).to_string(),
    );
    stream.end();
    session.wait_for_text("Second part came after.", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    {
        let emu = session.emu();
        let rows = emu.all_text();
        let row_of = |needle: &str| {
            rows.iter()
                .position(|row| row.contains(needle))
                .unwrap_or_else(|| panic!("no {needle:?} in {rows:#?}"))
        };
        for needle in [
            "First part",
            "Second part came after.",
            "STATUS-OUTPUT-LINE",
        ] {
            assert_eq!(emu.count(needle), 1, "{needle}: {rows:#?}");
        }
        // The reply went on above the result.
        assert!(row_of("Second part came after.") < row_of("STATUS-OUTPUT-LINE"));
    }
    leave(session);
}

#[test]
fn chat_stream_commands_go_as_messages_and_so_does_a_line_the_server_sends_back() {
    // EB3, EB4.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond_in_order(
        "POST",
        CHAT,
        vec![
            turn_on("thread-1", "Compacted for you."),
            turn_on("thread-1", "Cleared the plan."),
        ],
    );
    let flat = exchange("flat-alias-chat-stream");
    backend.respond("POST", EXECUTE, reply(&flat["response"]["body"]));
    let mut session = open("cmd-chat-stream", &backend);
    session.send(b"/compact\r");
    session.wait_for_text("Compacted for you.", WAIT);
    assert_eq!(chat_messages(&backend), ["/compact"]);
    assert!(executed(&backend).is_empty());
    // A flat alias the catalog does not key: the server says it runs in a
    // turn, and it goes again as chat, once.
    session.send(b"/orchestrate_clear\r");
    session.wait_for_text("Cleared the plan.", WAIT);
    assert_eq!(executed(&backend), ["/orchestrate_clear"]);
    assert_eq!(chat_messages(&backend), ["/compact", "/orchestrate_clear"]);
    leave(session);
}

#[test]
fn the_panel_opens_under_a_slash_and_tab_and_enter_run_its_row() {
    // EB8, EB10.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond("POST", EXECUTE, reply(&said("THREAD-SHOWN")));
    let mut session = open("cmd-panel", &backend);
    session.send(b"/");
    session.wait_for_text("keep typing to filter", WAIT);
    {
        let screen = session.emu().screen_text();
        let row = |command: &str| {
            screen
                .iter()
                .find(|row| row.trim_start().starts_with(command))
                .unwrap_or_else(|| panic!("no {command} row in {screen:#?}"))
                .clone()
        };
        assert!(row("/help").contains("shows"), "{}", row("/help"));
        assert!(row("/model").contains("form"), "{}", row("/model"));
        assert!(row("/clear").contains("asks"), "{}", row("/clear"));
    }
    // The last row names the keys; Enter's word is the selected row's.
    session.wait_for_text("Enter show · Tab complete · ↑↓ move · Esc close", WAIT);
    session.send(b"thread sh");
    session.wait_for_text("/thread show", WAIT);
    session.send(b"\t");
    session.wait_for("Tab writing the row", WAIT, |emu| {
        composer_of(emu).starts_with("› /thread show")
    });
    session.send(b"\r");
    session.wait_for_text("THREAD-SHOWN", WAIT);
    assert_eq!(executed(&backend), ["/thread show"]);
    leave(session);
}

#[test]
fn a_command_that_waits_for_input_keeps_its_row_while_the_input_is_typed() {
    // D195: Enter writes the command in and waits; from there to the last
    // character of its arguments the panel says how it is used.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond("POST", EXECUTE, reply(&said("RENAMED")));
    let mut session = open("cmd-input-row", &backend);
    let before = session.emu().raw().len();
    let own_row = |emu: &Emu| {
        emu.screen_text().iter().any(|row| {
            row.contains("/thread rename <title>") && row.contains("Rename the active thread")
        })
    };
    session.send(b"/thread rename\r");
    session.wait_for("the command written in, its row under it", WAIT, |emu| {
        composer_of(emu) == "› /thread rename <title>" && own_row(emu)
    });
    session.send(b"My long trip");
    session.wait_for("the title typed, the row still there", WAIT, |emu| {
        composer_of(emu) == "› /thread rename My long trip" && own_row(emu)
    });
    session.send(b"\r");
    session.wait_for_text("RENAMED", WAIT);
    assert_eq!(executed(&backend), ["/thread rename My long trip"]);
    session.wait_for("the row gone with the draft", WAIT, |emu| !own_row(emu));
    let shown = String::from_utf8_lossy(&session.emu().raw()[before..]).into_owned();
    assert!(!shown.contains("No matching commands"), "{shown}");
    leave(session);
}

#[test]
fn escape_closes_the_panel_and_stops_no_turn() {
    // EB11.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    let stream = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&stream));
    let mut session = open("cmd-escape", &backend);
    session.send(b"work on it\r");
    stream.send(
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})
            .to_string(),
    );
    stream.send(
        json!({"type": "response", "content": "Working on it now.", "thread_id": "thread-1", "seq": 2})
            .to_string(),
    );
    session.wait_for_text("Working on it now.", WAIT);
    session.send(b"/thr");
    session.wait_for_text("/thread branch", WAIT);
    escape(&mut session);
    session.wait_for("the panel closed", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .all(|row| !row.contains("/thread branch"))
    });
    assert_eq!(composer_text(&session), "› /thr");
    assert!(requests(&backend, "POST", "/threads/thread-1/stop").is_empty());
    session.send(b"\x15");
    stream.send(
        json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 3}).to_string(),
    );
    stream.end();
    session.wait_for_text(IDLE_BAR, WAIT);
    leave(session);
}

#[test]
fn a_cached_catalog_opens_the_panel_before_the_backend_answers() {
    // EB12.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, HEALTH).delay(Duration::from_secs(3)),
    );
    backend.respond("GET", "/commands", reply(&corpus("catalog-user.json")));
    let test = "cmd-cache";
    let dir = fresh_home(test);
    let cached = json!({"version": 1, "catalogs": [{
        "api_url": backend.base_url(),
        "user": "default",
        "identity": "default",
        "backend_version": "0.2.0-beta.8",
        "commands": corpus("catalog-admin.json"),
    }]});
    std::fs::write(dir.join("nym_catalog.json"), cached.to_string()).expect("the cache");
    let mut session = start_connected(test, &backend, "-r thread-1", 80, 30);
    session.send(b"/restar");
    session.wait_for(
        "the cached catalog's row before the connection",
        WAIT,
        |emu| {
            let screen = emu.screen_text();
            screen.iter().any(|row| row.contains("/restart api"))
                && !screen.iter().any(|row| row.contains(READY))
        },
    );
    // Connected: the fetched catalog (this user's) replaces it.
    session.wait_for_text(READY, WAIT);
    session.wait_for_text("No matching commands", WAIT);
    session.send(b"\x15");
    let session = leave(session);
    drop(session);
    let saved = read_json(home(test).join("nym_catalog.json"));
    let kept = &saved["catalogs"][0];
    assert_eq!(
        kept["commands"],
        corpus("catalog-user.json"),
        "the fetched one"
    );
    assert_eq!(
        (&kept["user"], &kept["identity"], &kept["backend_version"]),
        (&json!("default"), &json!("default"), &json!("0.2.0-beta.8"))
    );
    assert_eq!(saved["catalogs"].as_array().map(Vec::len), Some(1));
}

#[test]
fn an_alias_made_in_the_session_is_offered_and_runs_at_once() {
    // EB6.
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let admin = corpus("catalog-admin.json");
    let mut with_alias = admin.clone();
    for entry in with_alias.as_array_mut().expect("a list") {
        if entry["name"] == "thread show" {
            entry["user_aliases"] = json!(["/nymnew"]);
        }
    }
    backend.respond_in_order("GET", "/commands", vec![reply(&admin), reply(&with_alias)]);
    backend.respond_in_order(
        "POST",
        EXECUTE,
        vec![
            reply(
                &json!({"success": true, "command": "alias create", "markdown": "Alias /nymnew made."}),
            ),
            reply(&said("NYMNEW-RAN")),
        ],
    );
    let mut session = open("cmd-alias", &backend);
    session.send(b"/alias create nymnew /thread show\r");
    session.wait_for_text("Alias /nymnew made.", WAIT);
    wait_until("the catalog fetched again", || {
        requests(&backend, "GET", "/commands").len() == 2
    });
    session.send(b"/nymne");
    // The panel's row (the result above names the alias too).
    session.wait_for("the alias's row in the panel", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.trim_start().starts_with("/nymnew"))
    });
    session.send(b"\r");
    session.wait_for_text("NYMNEW-RAN", WAIT);
    assert_eq!(
        executed(&backend),
        ["/alias create nymnew /thread show", "/nymnew"]
    );
    leave(session);
}

#[test]
fn an_error_result_and_a_failed_call_are_shown_and_the_session_goes_on() {
    // EB15.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond_in_order(
        "POST",
        EXECUTE,
        vec![
            reply(&form_result("command-error")),
            Reply::json(500, r#"{"detail": "Internal Server Error"}"#),
        ],
    );
    backend.respond("POST", CHAT, turn_on("thread-1", "Still here for you."));
    let mut session = open("cmd-errors", &backend);
    session.send(b"/skills show no-such-skill-nym-m3\r");
    session.wait_for_text("not found", WAIT);
    session.send(b"/status\r");
    session.wait_for_text("could not be run", WAIT);
    session.send(b"hello\r");
    session.wait_for_text("Still here for you.", WAIT);
    // The failed line is in the history, to send again.
    session.send(UP);
    session.send(UP);
    session.wait_for("the failed line recalled", WAIT, |emu| {
        composer_of(emu).starts_with("› /status")
    });
    session.send(b"\x15");
    leave(session);
}

#[test]
fn a_form_filters_submits_its_line_and_closes_on_the_answer() {
    // EB16, EB21.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond_in_order(
        "POST",
        EXECUTE,
        vec![
            reply(&form_result("model-picker")),
            reply(&form_result("hint-model")),
            reply(&form_result("model-picker")),
        ],
    );
    let mut session = open("cmd-form", &backend);
    session.send(b"/model\r");
    session.wait_for_text("Select model", WAIT);
    session.send(b"opus");
    session.wait_for("the list filtered", WAIT, |emu| {
        let screen = emu.screen_text();
        screen
            .iter()
            .any(|row| row.contains("claude-opus-4-1-20250805"))
            && !screen.iter().any(|row| row.contains("claude-3-5-haiku"))
    });
    session.send(DOWN);
    std::thread::sleep(Duration::from_millis(200));
    session.send(b"\r");
    session.wait_for("the form closed by its answer", WAIT, |emu| {
        !emu.screen_text()
            .iter()
            .any(|row| row.contains("Select model"))
    });
    // The filter put the cursor on the first match; Down is the second.
    assert_eq!(
        executed(&backend),
        ["/model", "/model claude-opus-4-20250514 thread"]
    );
    session.wait_for("the model in the bar", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.contains("Ready") && row.contains("claude-sonnet-5-5"))
    });
    // Escape closes the next one and sends nothing.
    session.send(b"/model\r");
    session.wait_for_text("Select model", WAIT);
    escape(&mut session);
    session.wait_for("the picker gone", WAIT, |emu| {
        emu.count("Select model") == 0
    });
    std::thread::sleep(Duration::from_millis(300));
    assert_eq!(executed(&backend).len(), 3);
    assert_eq!(composer_text(&session), "›");
    leave(session);
}

#[test]
fn secrets_typed_in_a_form_step_or_a_command_line_are_nowhere_on_screen_or_on_disk() {
    // EB17, EB20, EB25.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond_in_order(
        "POST",
        EXECUTE,
        vec![
            reply(&form_result("chain-first-step")),
            reply(&form_result("chain-later-step")),
            reply(&said("Key saved.")),
            reply(&said("THREAD-SHOWN")),
        ],
    );
    let mut session = open("cmd-secrets", &backend);
    session.send(b"/provider setup mistral\r");
    session.wait_for_text("Setup: Mistral AI", WAIT);
    session.send(b"sk-FORM-SECRET-1234567");
    session.wait_for_text("4567", WAIT);
    session.send(b"\r");
    // The chain's next step takes the form's place.
    session.wait_for_text("CLIProxy login", WAIT);
    escape(&mut session);
    session.wait_for("the step gone", WAIT, |emu| {
        emu.count("CLIProxy login") == 0
    });
    session.send(b"/auth set OPENAI_API_KEY sk-LINE-SECRET-7654321\r");
    session.wait_for_text("Key saved.", WAIT);
    session.send(b"/thread show\r");
    session.wait_for_text("THREAD-SHOWN", WAIT);
    // The server gets them: it is the server's to keep.
    assert_eq!(
        executed(&backend),
        [
            "/provider setup mistral",
            "/provider setup key sk-FORM-SECRET-1234567",
            "/auth set OPENAI_API_KEY sk-LINE-SECRET-7654321",
            "/thread show",
        ]
    );
    let session = leave(session);
    // The form's value was masked from its first key: never written.
    let raw = String::from_utf8_lossy(session.emu().raw()).into_owned();
    assert!(!raw.contains("FORM-SECRET"), "drawn in clear");
    // The typed line was the user's draft while typed, then echoed by its
    // command words: nothing of it is left on screen or in scrollback.
    let all = session.emu().all_text().join("\n");
    assert!(!all.contains("SECRET"), "{all}");
    assert!(all.contains("› /auth set"), "{all}");
    let history =
        std::fs::read_to_string(home("cmd-secrets").join("nym_history")).expect("the history file");
    assert!(!history.contains("SECRET"), "{history}");
    assert!(!history.contains("mistral"), "{history}");
    assert!(history.contains("\"/thread show\""), "{history}");
}

#[test]
fn a_confirm_question_sends_the_line_with_yes() {
    // EB18.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond_in_order(
        "POST",
        EXECUTE,
        vec![
            reply(&form_result("confirm-question")),
            reply(&said("History cleared.")),
        ],
    );
    let mut session = open("cmd-confirm", &backend);
    session.send(b"/clear\r");
    session.wait_for_text("cannot be undone", WAIT);
    session.send(b"\r");
    session.wait_for_text("History cleared.", WAIT);
    assert_eq!(executed(&backend), ["/clear", "/clear --yes"]);
    leave(session);
}

#[test]
fn a_form_this_client_cannot_read_shows_the_markdown() {
    // EB19.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond("POST", EXECUTE, reply(&form_result("unusable-version-2")));
    let mut session = open("cmd-unusable", &backend);
    session.send(b"/think\r");
    session.wait_for_text("Set with: /think", WAIT);
    session.wait_for_text(IDLE_BAR, WAIT);
    assert_eq!(composer_text(&session), "›", "no form took the composer");
    leave(session);
}

#[test]
fn a_switch_opens_the_other_thread_and_the_next_message_goes_there() {
    // EB23.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond(
        "GET",
        "/threads/thread-2/history",
        Reply::history_fixture(corpus_stream("resume-stopped")).expect("the history fixture"),
    );
    backend.respond(
        "GET",
        "/threads/thread-2/overview",
        Reply::json(200, r#"{"thread": {"title": "Second thread"}}"#),
    );
    backend.respond("POST", EXECUTE, reply(&form_result("hint-switch-thread")));
    backend.respond("POST", CHAT, turn_on("thread-2", "Answered on thread two."));
    let mut session = open("cmd-switch", &backend);
    session.send(b"/thread switch thread-2\r");
    session.wait_for_text("Count from one to three hundred", WAIT);
    session.wait_for_text("Switched to thread-2", WAIT);
    session.wait_for("the bar naming it", WAIT, |emu| {
        emu.screen_text()
            .iter()
            .any(|row| row.contains("Ready") && row.contains("Second thread"))
    });
    // The screen started again from the new thread.
    {
        let emu = session.emu();
        assert_eq!(emu.count(REPLY), 0, "{:#?}", emu.all_text());
    }
    session.send(b"hello two\r");
    session.wait_for_text("Answered on thread two.", WAIT);
    let sent = bodies(&backend, "POST", CHAT);
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0]["thread_id"], "thread-2");
    let session = leave(session);
    assert_eq!(session.emu().count("Resume with: nym -r thread-2"), 1);
}

/// The backend of `serve_commands`, with a second thread to switch to and
/// the switch's result.
fn serve_a_second_thread(backend: &MockBackend) {
    backend.respond(
        "GET",
        "/threads/thread-2/history",
        Reply::history_fixture(corpus_stream("resume-stopped")).expect("the history fixture"),
    );
    backend.respond(
        "GET",
        "/threads/thread-2/overview",
        Reply::json(200, r#"{"thread": {"title": "Second thread"}}"#),
    );
    backend.respond("POST", EXECUTE, reply(&form_result("hint-switch-thread")));
}

#[test]
fn a_turn_left_by_a_switch_feeds_nothing_to_the_new_thread() {
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    serve_a_second_thread(&backend);
    let stream = LiveStream::new();
    backend.respond("POST", CHAT, Reply::live(&stream));
    let mut session = open("cmd-switch-streaming", &backend);
    session.send(b"long work\r");
    stream.send(
        json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1})
            .to_string(),
    );
    stream.send(
        json!({"type": "response", "content": "STILL-ON-ONE ", "thread_id": "thread-1", "seq": 2})
            .to_string(),
    );
    session.wait_for_text("STILL-ON-ONE", WAIT);
    session.send(b"/thread switch thread-2\r");
    session.wait_for_text("Switched to thread-2", WAIT);
    session.wait_for_text("keeps running on the backend", WAIT);
    // The turn left goes on, on its own thread.
    stream.send(
        json!({"type": "response", "content": "LATE-FROM-ONE", "thread_id": "thread-1", "seq": 3})
            .to_string(),
    );
    stream.send(
        json!({"type": "done", "thread_id": "thread-1", "model": "model-x", "seq": 4}).to_string(),
    );
    stream.end();
    std::thread::sleep(Duration::from_millis(800));
    session.wait_for_text(IDLE_BAR, WAIT);
    {
        let emu = session.emu();
        assert_eq!(emu.count("LATE-FROM-ONE"), 0, "{:#?}", emu.all_text());
    }
    leave(session);
}

#[test]
fn clear_then_a_switch_shows_the_new_threads_history() {
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    serve_a_second_thread(&backend);
    let mut session = open("cmd-clear-switch", &backend);
    session.wait_for_text(REPLY, WAIT);
    session.send(b"clear\r");
    session.wait_for("the clear", WAIT, |emu| emu.count(REPLY) == 0);
    session.send(b"/thread switch thread-2\r");
    session.wait_for_text("Switched to thread-2", WAIT);
    session.wait_for_text("Count from one to three hundred", WAIT);
    leave(session);
}

#[test]
fn help_lists_the_servers_commands_with_this_clients_own() {
    // EB26.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    let index = "## Nymeria Slash Commands\n\n**Thread:** `/clear`, `/thread`\n\n\
                 Type `/help <command>` for one command's usage.";
    backend.respond("POST", EXECUTE, reply(&said(index)));
    let mut session = open_with("cmd-help", &backend, "-r thread-1", 160, 30);
    session.send(b"/help\r");
    session.wait_for_text("/retry", WAIT);
    session.wait_for_text("/undo", WAIT);
    session.wait_for_text("/cls", WAIT);
    assert_eq!(session.emu().count("later build"), 0);
    // A command of this client's is answered here.
    session.send(b"/help theme\r");
    session.wait_for_text("Customize this terminal's colors", WAIT);
    assert_eq!(executed(&backend), ["/help"]);
    leave(session);
}

#[test]
fn a_command_before_the_first_message_runs_on_the_thread_that_message_claims() {
    // Lane brief item 4.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond("POST", "/threads/*/claim", Reply::json(200, "{}"));
    backend.respond("POST", EXECUTE, reply(&said("MODEL-INFO")));
    let mut session = open_with("cmd-new-thread", &backend, "", 80, 30);
    session.send(b"/model list\r");
    session.wait_for_text("MODEL-INFO", WAIT);
    let command_thread = bodies(&backend, "POST", EXECUTE)[0]["thread_id"]
        .as_str()
        .expect("a thread id")
        .to_owned();
    assert!(
        support::writes(&backend)
            .iter()
            .all(|request| !request.path.ends_with("/claim")),
        "a command claims nothing"
    );
    let id = command_thread.clone();
    backend.respond("POST", CHAT, turn_on(&id, "Hello on the new thread."));
    session.send(b"hello\r");
    session.wait_for_text("Hello on the new thread.", WAIT);
    let claims: Vec<String> = support::writes(&backend)
        .into_iter()
        .filter(|request| request.path.ends_with("/claim"))
        .map(|request| request.path)
        .collect();
    assert_eq!(claims, [format!("/threads/{command_thread}/claim")]);
    assert_eq!(
        bodies(&backend, "POST", CHAT)[0]["thread_id"],
        json!(command_thread)
    );
    leave(session);
}

#[test]
fn a_command_that_changed_the_new_thread_leaves_a_resume_line_for_it() {
    // F9: the thread is the server's now, though no message claimed it.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond("POST", EXECUTE, reply(&form_result("hint-thread-label")));
    let mut session = open_with("cmd-resume-new", &backend, "", 80, 30);
    session.send(b"/thread rename scrubbed-1\r");
    session.wait_for_text("Renamed to: scrubbed-1", WAIT);
    let thread = bodies(&backend, "POST", EXECUTE)[0]["thread_id"]
        .as_str()
        .expect("a thread id")
        .to_owned();
    let session = leave(session);
    let lines = after_the_shell_line(&session);
    assert!(
        lines.contains(&format!("Resume with: nym -r {thread}")),
        "{lines:#?}"
    );
}

#[test]
fn an_idle_session_with_a_catalog_writes_nothing() {
    // EB27: the catalog's fetch repaints nothing at rest.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    fresh_home("cmd-idle");
    let session = start_connected("cmd-idle", &backend, "-r thread-1", 80, 30);
    session.wait_for_text(READY, WAIT);
    wait_until("the catalog fetched", || {
        !requests(&backend, "GET", "/commands").is_empty()
    });
    std::thread::sleep(Duration::from_millis(700));
    let before = session.emu().raw().len();
    std::thread::sleep(Duration::from_secs(2));
    assert_eq!(
        session.emu().raw().len(),
        before,
        "bytes were written while idle"
    );
    leave(session);
}

#[test]
fn leaving_while_a_command_is_out_says_so() {
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond(
        "POST",
        EXECUTE,
        reply(&said("too late")).delay(Duration::from_secs(15)),
    );
    let mut session = open("cmd-leave", &backend);
    session.send(b"/status\r");
    session.wait_for_text("Running /status", WAIT);
    session.send(b"/model list\r");
    session.wait_for_text("1 more waiting", WAIT);
    let session = leave(session);
    let lines = after_the_shell_line(&session);
    assert!(
        lines
            .iter()
            .any(|line| line == "/status is still running on the backend; its result is not shown."),
        "{lines:#?}"
    );
    assert!(
        lines
            .iter()
            .any(|line| line == "1 command was typed and not sent."),
        "{lines:#?}"
    );
}

#[test]
fn panels_in_a_short_window_never_reach_scrollback() {
    // EB27.
    let backend = MockBackend::start();
    let _feed = serve_commands(&backend);
    backend.respond("POST", EXECUTE, reply(&form_result("model-picker")));
    let mut session = open_with("cmd-short", &backend, "-r thread-1", 80, 14);
    session.send(b"/");
    session.wait_for_text("keep typing to filter", WAIT);
    escape(&mut session);
    session.send(b"\x15");
    session.wait_for("the panel gone", WAIT, |emu| {
        emu.count("keep typing to filter") == 0
    });
    session.send(b"/model\r");
    // Its option rows and its key row, on screen while it is open.
    session.wait_for_text("anthropic · 1.0M ctx", WAIT);
    session.wait_for_text("Enter apply · Esc cancel", WAIT);
    escape(&mut session);
    session.wait_for("the picker gone", WAIT, |emu| {
        emu.count("Enter apply · Esc cancel") == 0
    });
    {
        let emu = session.emu();
        let all = emu.all_text().join("\n");
        // Gone with the panels, from the screen and from scrollback.
        assert_eq!(emu.count("anthropic · 1.0M ctx"), 0, "{all}");
        assert_eq!(emu.count("Enter apply · Esc cancel"), 0, "{all}");
        assert_eq!(emu.count("/compact"), 0, "{all}");
    }
    leave(session);
}
