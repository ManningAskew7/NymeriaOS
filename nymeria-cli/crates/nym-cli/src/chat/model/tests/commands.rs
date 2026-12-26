//! Slash commands in the session, as the model decides them, against the
//! recorded catalogs, exchanges, secret vectors and form fixtures of the
//! conformance corpus. Keys and results go in; effects, transcript entries
//! and the composer come out.

use std::sync::LazyLock;
use std::sync::atomic::{AtomicUsize, Ordering};

use nym_core::command::{Catalog, Route, route};
use nym_core::state::{CommandExchange, CommandLevel};
use nym_protocol::CommandOutcome;
use nym_testkit::corpus;

use super::*;

pub(super) fn form_fixture(id: &str) -> Value {
    corpus::json(format!("forms/fixtures/{id}.json"))
}

/// The recorded catalog an exchange names: `admin`, `user` or `none`.
pub(super) fn catalog(kind: &str) -> Catalog {
    /// Taken by nearly every test here, and by one of them 250 times.
    static ADMIN: LazyLock<Catalog> = LazyLock::new(|| Catalog::new(&entries("admin")));
    match kind {
        "admin" => ADMIN.clone(),
        _ => Catalog::new(&entries(kind)),
    }
}

/// The recorded catalog entries of an `admin` or a `user` account.
pub(super) fn entries(kind: &str) -> Vec<Value> {
    match kind {
        "admin" | "user" => corpus::json(format!("commands/catalog-{kind}.json"))
            .as_array()
            .cloned()
            .expect("a list"),
        _ => Vec::new(),
    }
}

/// A session on the fixture thread holding the recorded admin catalog.
pub(super) fn admin() -> Chat {
    let mut chat = ready();
    chat.catalog = catalog("admin");
    chat
}

/// The same with no thread open: the one to be is `0000abcd`.
fn admin_unopened() -> Chat {
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    chat.catalog = catalog("admin");
    chat
}

fn outcome(body: &Value) -> CommandOutcome {
    serde_json::from_value(body.clone()).expect("a command result")
}

pub(super) fn executes(effects: &[Effect]) -> Vec<(&str, &str)> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Execute { line, thread_id } => Some((line.as_str(), thread_id.as_str())),
            _ => None,
        })
        .collect()
}

pub(super) fn lines_run(effects: &[Effect]) -> Vec<&str> {
    executes(effects)
        .into_iter()
        .map(|(line, _)| line)
        .collect()
}

pub(super) fn exchanges(chat: &Chat) -> Vec<&CommandExchange> {
    chat.session
        .transcript
        .iter()
        .filter_map(|entry| match entry {
            Entry::Command(exchange) => Some(exchange),
            _ => None,
        })
        .collect()
}

/// The line put in the composer and submitted as it is, past the slash
/// panel (whose Enter has tests of its own).
pub(super) fn run(chat: &mut Chat, line: &str, now: Duration) -> Vec<Effect> {
    chat.composer.load(line);
    chat.submit(line, now)
}

pub(super) fn key(chat: &mut Chat, code: KeyCode, now: Duration) -> Vec<Effect> {
    chat.key(Key::plain(code), now)
}

/// Escape, released once its wait for a following key is over.
pub(super) fn escape(chat: &mut Chat, now: Duration) -> Vec<Effect> {
    let mut effects = key(chat, KeyCode::Escape, now);
    effects.extend(chat.tick(now + Duration::from_millis(60)));
    effects
}

pub(super) fn typed(chat: &mut Chat, text: &str, now: Duration) -> Vec<Effect> {
    let mut effects = Vec::new();
    for character in text.chars() {
        effects.extend(chat.key(Key::char(character), now));
    }
    effects
}

pub(super) fn answer(chat: &mut Chat, body: &Value, now: Duration) -> Vec<Effect> {
    chat.command_done(Ok(outcome(body)), now)
}

pub(super) fn said(text: &str) -> Value {
    json!({"success": true, "level": "info", "markdown": text, "command": "x"})
}

// ----- routing: what leaves the client, and how ---------------------------

#[test]
fn every_recorded_exchange_leaves_the_client_by_its_route_and_as_typed() {
    // The recorded exchanges, typed into the session.
    let exchanges = corpus::json("commands/exchanges.json");
    for exchange in exchanges.as_array().expect("a list") {
        let id = exchange["id"].as_str().expect("an id");
        let typed = exchange["typed"].as_str().expect("the typed line");
        let mut chat = ready();
        chat.catalog = catalog(exchange["catalog"].as_str().expect("a catalog"));
        let effects = run(&mut chat, typed, at(1));
        let request = &exchange["request"];
        match exchange["route"].as_str().expect("a route") {
            "forward" => {
                // Not recorded for a spelling the server was not asked.
                let line = request["body"]["command"].as_str().unwrap_or(typed);
                assert_eq!(executes(&effects), [(line, THREAD)], "{id}");
                assert_eq!(line, typed.trim(), "{id}: byte for byte");
            }
            "chat_stream" => {
                let message = request["body"]["message"].as_str().expect("the message");
                assert_eq!(sends(&effects).len(), 1, "{id}: {effects:?}");
                assert_eq!(sends(&effects)[0].message, message, "{id}");
                assert!(executes(&effects).is_empty(), "{id}");
            }
            "stop" => {
                assert_eq!(stops(&effects), 1, "{id}");
                assert!(executes(&effects).is_empty() && sends(&effects).is_empty());
            }
            "owned" if id == "owned-help" => {
                // `/h think` asks for a server command's card: forwarded.
                assert_eq!(executes(&effects), [(typed, THREAD)], "{id}");
            }
            "owned" => {
                // Run here: nothing leaves, and the command takes the line
                // (`/theme set accent ...` answers that there is no such
                // slot).
                assert!(executes(&effects).is_empty() && sends(&effects).is_empty());
                assert!(
                    matches!(route(typed, &chat.catalog), Route::Owned { .. }),
                    "{id}: not routed as the client's own"
                );
                assert_eq!(chat.composer.text(), "", "{id}");
            }
            "message" => {
                assert_eq!(sends(&effects).len(), 1, "{id}");
                assert_eq!(sends(&effects)[0].message, typed, "{id}");
            }
            other => panic!("{id}: an unknown route {other}"),
        }
    }
}

/// Every spelling the recorded admin catalog lists, its commands and their
/// aliases, with whether it is a chat-stream command's own name.
fn admin_spellings() -> Vec<(String, bool)> {
    let entries = corpus::json("commands/catalog-admin.json");
    let mut spellings = Vec::new();
    for entry in entries.as_array().expect("a list") {
        let chat_stream = entry["execution_kind"] == "chat_stream";
        let name = entry["name"].as_str().expect("a name");
        spellings.push((format!("/{name}"), chat_stream));
        for alias in entry["aliases"].as_array().into_iter().flatten() {
            // A flat alias of a chat-stream command is not keyed as one
            // (D79): the server's answer sends it on.
            spellings.push((alias.as_str().expect("an alias").to_owned(), false));
        }
    }
    spellings
}

#[test]
fn every_spelling_of_the_admin_catalog_typed_reaches_the_server_or_the_chat_as_typed() {
    let spellings = admin_spellings();
    assert!(spellings.len() > 250, "{}", spellings.len());
    for (spelling, chat_stream) in spellings {
        let mut chat = admin();
        let mut effects = typed(&mut chat, &spelling, at(1));
        effects.extend(key(&mut chat, KeyCode::Enter, at(2)));
        if !chat.composer.text().is_empty() {
            // The panel wrote in a command that needs arguments, and
            // waits: Enter again sends it bare.
            assert_eq!(chat.composer.text(), format!("{spelling} "), "{spelling}");
            effects.extend(key(&mut chat, KeyCode::Enter, at(3)));
        }
        let warned = chat
            .notice(at(4))
            .is_some_and(|notice| notice.level != NoticeLevel::Info);
        assert!(!warned, "{spelling}: {:?}", chat.notice(at(4)));
        let out: Vec<String> = executes(&effects)
            .into_iter()
            .map(|(line, _)| line.to_owned())
            .chain(
                sends(&effects)
                    .iter()
                    .map(|request| request.message.clone()),
            )
            .collect();
        if spelling == "/stop" {
            assert_eq!(stops(&effects), 1);
            assert!(out.is_empty());
            continue;
        }
        assert_eq!(
            out,
            std::slice::from_ref(&spelling),
            "{spelling}: {effects:?}"
        );
        if chat_stream {
            // A chat-stream command goes as a message, never as a command.
            assert_eq!(sends(&effects).len(), 1, "{spelling}");
        }
    }
}

#[test]
fn a_chat_stream_command_typed_during_a_turn_waits_for_it_like_a_message() {
    let mut chat = admin();
    submit(&mut chat, "long work", at(10));
    let effects = run(&mut chat, "/compact", at(20));
    assert!(sends(&effects).is_empty() && executes(&effects).is_empty());
    assert_eq!(chat.steering.count(), 1);
    let effects = complete_turn(&mut chat, at(30));
    assert_eq!(sends(&effects).len(), 1);
    assert_eq!(sends(&effects)[0].message, "/compact");
}

#[test]
fn a_line_the_server_says_runs_in_a_turn_is_sent_again_as_chat_once() {
    // No catalog yet, so `/continue` was forwarded.
    let exchange = corpus::json("commands/exchanges.json")
        .as_array()
        .expect("a list")
        .iter()
        .find(|exchange| exchange["id"] == "stale-chat-stream")
        .cloned()
        .expect("the fixture");
    let mut chat = ready();
    let effects = run(&mut chat, "/continue", at(1));
    assert_eq!(lines_run(&effects), ["/continue"]);
    let effects = answer(&mut chat, &exchange["response"]["body"], at(2));
    assert_eq!(sends(&effects).len(), 1, "{effects:?}");
    assert_eq!(sends(&effects)[0].message, "/continue");
    assert!(
        exchanges(&chat).is_empty(),
        "the turn says it, not an entry"
    );
    // A line that may carry a secret is never made a chat message: the
    // thread's history would keep it.
    let mut chat = ready();
    run(&mut chat, "/nosuch TYPED-SECRET-VALUE", at(1));
    let effects = answer(&mut chat, &exchange["response"]["body"], at(2));
    assert!(sends(&effects).is_empty(), "{effects:?}");
    assert_eq!(exchanges(&chat).len(), 1);
    assert!(!format!("{:?}", chat.session.transcript).contains("TYPED-SECRET-VALUE"));
}

// ----- commands in flight -------------------------------------------------

#[test]
fn a_command_typed_during_a_turn_runs_at_once_and_lands_after_the_reply() {
    let mut chat = admin();
    submit(&mut chat, "write a story", at(10));
    chat.turn(reply("Once upon"), at(20));
    let effects = run(&mut chat, "/thread show", at(30));
    assert_eq!(executes(&effects), [("/thread show", THREAD)]);
    answer(&mut chat, &said("Thread: thread-1"), at(40));
    chat.turn(reply(" a time."), at(50));
    let kinds: Vec<&str> = chat
        .session
        .transcript
        .iter()
        .map(|entry| match entry {
            Entry::User(_) => "user",
            Entry::Assistant(_) => "reply",
            Entry::Command(_) => "command",
            _ => "other",
        })
        .collect();
    assert_eq!(kinds, ["user", "reply", "command"]);
    // The reply went on above the result, whole.
    let Some(Entry::Assistant(message)) = chat.session.transcript.get(1) else {
        panic!("no reply");
    };
    assert_eq!(
        message.steps,
        [nym_core::state::Step::Text("Once upon a time.".to_owned())]
    );
    assert!(chat.busy.is_some(), "the turn runs on");
}

#[test]
fn commands_run_one_at_a_time_in_the_order_typed_and_the_bar_names_the_one_out() {
    let mut chat = admin();
    assert_eq!(
        lines_run(&run(&mut chat, "/thread rename my private title", at(1))),
        ["/thread rename my private title"]
    );
    assert!(lines_run(&run(&mut chat, "/status", at(2))).is_empty());
    assert!(lines_run(&run(&mut chat, "/model list", at(3))).is_empty());
    // The command's words, never its arguments.
    assert_eq!(
        notice_text(&chat, at(4)),
        "Running /thread rename (2 more waiting)..."
    );
    assert_eq!(chat.command_running(), Some("/thread rename"));
    assert_eq!(chat.commands_waiting(), 2);
    let effects = answer(&mut chat, &said("Renamed."), at(5));
    assert_eq!(lines_run(&effects), ["/status"]);
    assert_eq!(
        notice_text(&chat, at(6)),
        "Running /status (1 more waiting)..."
    );
    let effects = answer(&mut chat, &said("All good."), at(7));
    assert_eq!(lines_run(&effects), ["/model list"]);
    let effects = answer(&mut chat, &said("Models."), at(8));
    assert!(lines_run(&effects).is_empty());
    assert_eq!(notice_text(&chat, at(9)), "");
    let echoed: Vec<&str> = exchanges(&chat)
        .iter()
        .map(|exchange| exchange.line.as_str())
        .collect();
    assert_eq!(
        echoed,
        ["/thread rename my private title", "/status", "/model list"]
    );
}

#[test]
fn escape_or_ctrl_c_with_only_a_command_out_says_it_cannot_be_stopped() {
    let mut chat = admin();
    run(&mut chat, "/status", at(1));
    let effects = escape(&mut chat, at(10));
    assert_eq!(stops(&effects), 0);
    assert_eq!(
        notice_text(&chat, at(100)),
        "/status cannot be stopped: the backend finishes it."
    );
    let effects = chat.key(Key::ctrl('c'), at(200));
    assert_eq!(stops(&effects), 0);
    assert!(notice_text(&chat, at(201)).contains("cannot be stopped"));
    assert_eq!(chat.command_running(), Some("/status"));
    // With a turn running, the keys stop the turn as before.
    submit(&mut chat, "work", at(300));
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(310))), 1);
}

#[test]
fn a_command_whose_call_failed_is_an_error_entry_and_the_next_one_runs() {
    let mut chat = admin();
    run(&mut chat, "/status", at(1));
    run(&mut chat, "/model list", at(2));
    let effects = chat.command_done(Err("connection refused".to_owned()), at(3));
    assert_eq!(lines_run(&effects), ["/model list"]);
    let failed = exchanges(&chat)[0];
    assert_eq!(failed.line, "/status");
    assert_eq!(failed.level, CommandLevel::Error);
    assert!(
        failed.output.contains("connection refused"),
        "{}",
        failed.output
    );
    // Up brings the line back.
    answer(&mut chat, &said("Models."), at(4));
    key(&mut chat, KeyCode::Up, at(5));
    key(&mut chat, KeyCode::Up, at(6));
    assert_eq!(chat.composer.text(), "/status");
}

#[test]
fn an_error_result_shows_as_an_error_and_the_session_goes_on() {
    let fixture = form_fixture("command-error");
    let mut chat = admin();
    run(&mut chat, "/skills show no-such-skill-nym-m3", at(1));
    answer(&mut chat, &fixture["response"], at(2));
    let shown = exchanges(&chat)[0];
    assert_eq!(shown.level, CommandLevel::Error);
    assert!(shown.output.contains("not found"));
    assert_eq!(sends(&submit(&mut chat, "and now this", at(3))).len(), 1);
    // A failure the server left at the info level is still a failure.
    run(&mut chat, "/status", at(4));
    answer(
        &mut chat,
        &json!({"success": false, "markdown": "Refused."}),
        at(5),
    );
    assert_eq!(exchanges(&chat)[1].level, CommandLevel::Error);
}

#[test]
fn an_empty_result_says_done_or_that_there_was_no_output() {
    let mut chat = admin();
    run(&mut chat, "/status", at(1));
    answer(
        &mut chat,
        &json!({"success": true, "markdown": "  "}),
        at(2),
    );
    run(&mut chat, "/status", at(3));
    answer(&mut chat, &json!({"success": false, "markdown": ""}), at(4));
    let outputs: Vec<&str> = exchanges(&chat)
        .iter()
        .map(|exchange| exchange.output.as_str())
        .collect();
    assert_eq!(outputs, ["Done.", "Command returned no output."]);
}

#[test]
fn a_command_typed_before_the_connection_runs_once_connected_or_comes_back() {
    let mut chat = chat();
    let effects = run(&mut chat, "/thread show", at(1));
    assert!(executes(&effects).is_empty(), "not connected yet");
    let effects = chat.connected(connection(Some(opened(""))), at(2));
    assert!(effects.contains(&Effect::FetchCatalog));
    assert_eq!(executes(&effects), [("/thread show", THREAD)]);

    let mut chat = chat_with_draft("/thread show");
    assert!(chat.stuck("The token was refused.", false, at(0)).is_some());
    assert_eq!(chat.composer.text(), "/thread show");
    // Stuck, nothing is accepted, and the text stays.
    let effects = run(&mut chat, "/status", at(3));
    assert!(effects.is_empty());
    assert_eq!(chat.composer.text(), "/status");
}

fn chat_with_draft(line: &str) -> Chat {
    let mut chat = chat();
    run(&mut chat, line, at(1));
    chat
}

// ----- the thread a command runs on ---------------------------------------

static NEW_IDS: AtomicUsize = AtomicUsize::new(0);

fn counted_id() -> String {
    format!("new{:04}", NEW_IDS.fetch_add(1, Ordering::SeqCst))
}

#[test]
fn a_command_before_the_first_message_runs_on_the_thread_that_message_will_claim() {
    let mut chat = Chat::new(
        "http://backend.test",
        History::default(),
        crate::look::Appearance::default(),
        true,
        counted_id,
    );
    chat.connected(connection(None), at(0));
    let effects = run(&mut chat, "/model", at(1));
    let [(_, command_thread)] = executes(&effects)[..] else {
        panic!("one command: {effects:?}");
    };
    let command_thread = command_thread.to_owned();
    assert!(command_thread.starts_with("new"));
    answer(&mut chat, &said("Model: x"), at(2));
    let effects = run(&mut chat, "/status", at(3));
    assert_eq!(executes(&effects)[0].1, command_thread, "the same id again");
    answer(&mut chat, &said("ok"), at(4));
    // The first message claims that thread: what the commands set is
    // where the conversation is.
    let effects = submit(&mut chat, "hello", at(5));
    let request = sends(&effects)[0];
    assert_eq!(request.thread_id, command_thread);
    assert!(request.claim_first);
    chat.turn(TurnUpdate::Claimed, at(6));
    complete_turn(&mut chat, at(7));
    let effects = run(&mut chat, "/status", at(8));
    assert_eq!(executes(&effects)[0].1, command_thread);
}

/// The overview of a thread that was written to, or not, as the server says.
fn overview_of(model: &str, exists: Option<bool>) -> Overview {
    let mut read = json!({"thread": {"title": "New Chat"}, "llm": {"model": model}});
    if let Some(exists) = exists {
        read["thread"]["exists"] = json!(exists);
    }
    serde_json::from_value(read).expect("an overview")
}

fn unstarted(thread: Option<Overview>, account: Option<Overview>) -> Unstarted {
    let account = account.map(Ok);
    Unstarted { thread, account }
}

/// The number of the read a result asked for.
fn read_asked(effects: &[Effect]) -> Option<u64> {
    effects.iter().find_map(|effect| match effect {
        Effect::ReadUnstarted { thread_id, number } => {
            assert_eq!(thread_id, "0000abcd", "the thread to be");
            Some(*number)
        }
        _ => None,
    })
}

/// The server says whether a command made the thread to be: a hint in its
/// result does not (`/think high` sends one for the default as well).
#[test]
fn before_the_first_message_a_command_has_the_facts_read_again() {
    let mut chat = admin_unopened();
    run(&mut chat, "/think high", at(1));
    let effects = answer(
        &mut chat,
        &form_fixture("hint-reasoning")["response"],
        at(2),
    );
    let number = read_asked(&effects).expect("read again");
    let none = unstarted(
        Some(overview_of("default", Some(false))),
        Some(overview_of("default", None)),
    );
    assert!(chat.reasoning_hint.is_some());
    assert!(chat.unstarted_read("0000abcd", number, none));
    assert_eq!(chat.reasoning_hint, None, "the answer is newer");
    assert_eq!(chat.resume_thread(), None, "nothing to resume");
    assert_eq!(chat.overview, None);
    assert_eq!(chat.account, Some(Ok(overview_of("default", None))));

    run(&mut chat, "/model m thread", at(3));
    let effects = answer(&mut chat, &said("Model for this thread set to m."), at(4));
    let number = read_asked(&effects).expect("read again");
    let written = overview_of("m", Some(true));
    assert!(chat.unstarted_read("0000abcd", number, unstarted(Some(written.clone()), None)));
    assert_eq!(chat.resume_thread(), Some("0000abcd"));
    assert_eq!(chat.overview, Some(Ok(written.clone())));

    // A read that failed takes nothing away.
    run(&mut chat, "/status", at(5));
    let number = read_asked(&answer(&mut chat, &said("ok"), at(6))).expect("read again");
    let failed = Unstarted {
        thread: None,
        account: Some(Err("HTTP 500".to_owned())),
    };
    chat.model_hint = Some("hinted".to_owned());
    assert!(!chat.unstarted_read("0000abcd", number, failed));
    assert_eq!(chat.model_hint.as_deref(), Some("hinted"));
    assert_eq!(chat.overview, Some(Ok(written)));
    assert_eq!(chat.account, Some(Ok(overview_of("default", None))));
    assert_eq!(chat.resume_thread(), Some("0000abcd"));
}

/// A backend too old to say whether the thread exists: a hint's word stands.
#[test]
fn an_older_backend_leaves_it_to_the_hint_whether_the_thread_is_there() {
    for (response, there) in [
        (form_fixture("hint-model")["response"].clone(), true),
        (said("ok"), false),
    ] {
        let mut chat = admin_unopened();
        run(&mut chat, "/model m thread", at(1));
        let number = read_asked(&answer(&mut chat, &response, at(2))).expect("read again");
        let read = unstarted(Some(overview_of("m", None)), None);
        assert_eq!(chat.unstarted_read("0000abcd", number, read), there);
        assert_eq!(chat.resume_thread().is_some(), there);
    }
}

/// The minute's poll was on its way when a command changed what it reads.
#[test]
fn a_poll_asked_for_before_a_command_does_not_undo_what_the_command_read() {
    let mut chat = admin_unopened();
    let Some(Effect::Poll { thread_id, number }) = chat.tick(at(60_000)).pop() else {
        panic!("a poll was due");
    };
    run(&mut chat, "/model new global", at(60_001));
    let read = read_asked(&answer(&mut chat, &said("ok"), at(60_002))).expect("read again");
    let new = Some(overview_of("new", None));
    assert!(chat.unstarted_read("0000abcd", read, unstarted(None, new)));
    let old = Some(overview_of("old", None));
    assert!(!chat.polled(thread_id.as_deref(), number, None, old));
    assert_eq!(chat.account, Some(Ok(overview_of("new", None))));
}

/// Reads cross: only the last command's counts, and none once the first
/// message has made the thread.
#[test]
fn a_read_overtaken_by_a_later_one_or_by_the_first_message_says_nothing() {
    let mut chat = admin_unopened();
    let ask = |chat: &mut Chat, line: &str, ms: u64| {
        run(chat, line, at(ms));
        read_asked(&answer(chat, &said("ok"), at(ms + 1))).expect("read again")
    };
    let before = ask(&mut chat, "/help", 1);
    let after = ask(&mut chat, "/model m global", 3);
    let account = |model: &str| unstarted(None, Some(overview_of(model, None)));
    assert!(chat.unstarted_read("0000abcd", after, account("m")));
    assert!(!chat.unstarted_read("0000abcd", before, account("old")));
    assert_eq!(chat.account, Some(Ok(overview_of("m", None))));

    let late = ask(&mut chat, "/status", 5);
    submit(&mut chat, "hello", at(7));
    let effects = chat.turn(TurnUpdate::Claimed, at(8));
    assert_eq!(
        effects,
        [Effect::RefreshOverview {
            thread_id: "0000abcd".to_owned(),
            context: false,
        }],
        "the panel is about the thread from now on"
    );
    let read = unstarted(
        Some(overview_of("m", Some(false))),
        Some(overview_of("m", None)),
    );
    assert!(!chat.unstarted_read("0000abcd", late, read));
    assert_eq!(chat.resume_thread(), Some("0000abcd"));
}

#[test]
fn nothing_is_read_again_for_a_command_that_failed_or_left_or_on_an_open_thread() {
    let mut chat = admin_unopened();
    run(&mut chat, "/model nope thread", at(1));
    let failed = answer(
        &mut chat,
        &json!({"success": false, "markdown": "no"}),
        at(2),
    );
    assert_eq!(read_asked(&failed), None);
    run(&mut chat, "/thread switch thread-2", at(3));
    let left = answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(4),
    );
    assert_eq!(read_asked(&left), None);
    let mut chat = admin();
    run(&mut chat, "/model m global", at(1));
    assert_eq!(read_asked(&answer(&mut chat, &said("ok"), at(2))), None);
}

/// Few commands hint at what they changed (`/model x global` does not): what
/// the bar shows is read again after any that worked.
#[test]
fn the_bar_is_read_again_after_a_command_that_worked() {
    let polls = |chat: &mut Chat, now: u64| matches!(chat.tick(at(now))[..], [Effect::Poll { .. }]);
    let mut chat = admin();
    run(&mut chat, "/model m global", at(1));
    assert_eq!(answer(&mut chat, &said("ok"), at(2)), vec![]);
    assert_eq!(chat.deadline(at(2)), Some(at(2)));
    assert!(polls(&mut chat, 2));
    assert!(!polls(&mut chat, 3), "once");
    run(&mut chat, "/model nope", at(4));
    let failed = json!({"success": false, "markdown": "no"});
    answer(&mut chat, &failed, at(5));
    assert!(!polls(&mut chat, 6));
}

// ----- state hints --------------------------------------------------------

#[test]
fn a_model_reasoning_or_label_hint_is_the_new_value_at_once() {
    let mut chat = admin();
    run(&mut chat, "/model claude-sonnet-5-5", at(1));
    answer(&mut chat, &form_fixture("hint-model")["response"], at(2));
    assert_eq!(chat.model_hint.as_deref(), Some("claude-sonnet-5-5"));
    run(&mut chat, "/think high", at(3));
    answer(
        &mut chat,
        &form_fixture("hint-reasoning")["response"],
        at(4),
    );
    assert_eq!(chat.reasoning_hint, Some(Some("think high".to_owned())));
    run(&mut chat, "/thread rename scrubbed-1", at(5));
    answer(
        &mut chat,
        &form_fixture("hint-thread-label")["response"],
        at(6),
    );
    assert_eq!(chat.title.as_deref(), Some("scrubbed-1"));
    // Off is said as off.
    run(&mut chat, "/think off", at(7));
    answer(
        &mut chat,
        &json!({"success": true, "data": {"state": {"reasoning": {"enabled": false}}}}),
        at(8),
    );
    assert_eq!(chat.reasoning_hint, Some(None));
    // A failed command's hints are not applied.
    run(&mut chat, "/model x", at(9));
    answer(
        &mut chat,
        &json!({"success": false, "data": {"state": {"model": "x"}}}),
        at(10),
    );
    assert_eq!(chat.model_hint.as_deref(), Some("claude-sonnet-5-5"));
}

#[test]
fn a_refresh_hint_reads_the_overview_again_once() {
    let mut chat = admin();
    chat.session.context_stats = json!({"used": 1}).as_object().cloned().unwrap_or_default();
    run(&mut chat, "/prune", at(1));
    let effects = answer(
        &mut chat,
        &json!({"success": true, "data": {"state": {
            "thread_metadata_updated": true, "thread_context_updated": true}}}),
        at(2),
    );
    let refreshes: Vec<&Effect> = effects
        .iter()
        .filter(|effect| matches!(effect, Effect::RefreshOverview { .. }))
        .collect();
    assert_eq!(
        refreshes,
        [&Effect::RefreshOverview {
            thread_id: THREAD.to_owned(),
            context: true
        }]
    );
    assert!(chat.overview_refreshed(THREAD, true, Ok(Overview::default())));
    assert!(chat.session.context_stats.is_empty(), "the overview's now");
    // An overview of a thread no longer open changes nothing.
    assert!(!chat.overview_refreshed("other", true, Ok(Overview::default())));
}

pub(super) fn opened_thread(id: &str, title: &str) -> Opened {
    Opened {
        thread: ThreadRef {
            id: id.to_owned(),
            title: title.to_owned(),
            updated_at: String::new(),
            created_at: String::new(),
        },
        history: json!([]),
        status: None,
        overview: Err("not asked".to_owned()),
    }
}

#[test]
fn a_switch_hint_opens_the_thread_and_the_next_message_goes_there() {
    // With a turn running on the server and a message waiting
    // behind it.
    let switch = form_fixture("hint-switch-thread");
    let mut chat = admin();
    submit(&mut chat, "long work", at(10));
    chat.turn(TurnUpdate::Sent, at(11));
    submit(&mut chat, "for later", at(20));
    run(&mut chat, "/thread switch thread-2", at(30));
    let effects = answer(&mut chat, &switch["response"], at(40));
    assert_eq!(
        effects,
        [Effect::OpenThread {
            thread_id: "thread-2".to_owned()
        }]
    );
    // What waited stays listed while the thread loads, and nothing starts.
    assert_eq!(queued(&chat), ["for later"]);
    // Typed while it loads: it could only go into the old turn, so it stays
    // in the composer, and the bar says why (D95).
    assert_eq!(acts(submit(&mut chat, "hello two", at(45))), vec![]);
    assert_eq!(chat.composer.text(), "hello two");
    assert_eq!(
        notice_text(&chat, at(46)),
        "Not sent: the thread is still opening. Try again."
    );
    let old = chat
        .busy
        .as_ref()
        .map(|busy| busy.id)
        .expect("the old turn");
    let effects = chat.thread_opened(Ok(opened_thread("thread-2", "")), at(50));
    assert!(effects.contains(&Effect::Release(old)), "{effects:?}");
    assert!(effects.contains(&Effect::NewThread), "{effects:?}");
    assert!(sends(&effects).is_empty(), "{effects:?}");
    // What waited for the old thread is the user's again, below the draft.
    assert_eq!(chat.composer.text(), "hello two\n---\nfor later");
    assert_eq!(chat.steering.count(), 0);
    // The next message goes to the new thread.
    chat.composer.load("");
    let effects = submit(&mut chat, "hello two", at(55));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0].thread_id, "thread-2");
    assert_eq!(sent[0].message, "hello two");
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.id.as_str()),
        Some("thread-2")
    );
    // The bar names it with the label the result gave.
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.title.as_str()),
        Some("thread-2")
    );
    // The new thread's transcript says what happened.
    let shown = exchanges(&chat);
    assert!(shown[0].output.contains("Switched to thread-2"));
    assert!(
        notices(&chat)
            .iter()
            .any(|text| text.contains("keeps running on the backend")),
        "{:?}",
        notices(&chat)
    );
}

#[test]
fn a_switch_that_cannot_load_keeps_the_thread_and_says_why() {
    let switch = form_fixture("hint-switch-thread");
    let mut chat = admin();
    run(&mut chat, "/thread switch thread-2", at(1));
    answer(&mut chat, &switch["response"], at(2));
    // A message waits in the composer while the thread loads (D95).
    assert_eq!(acts(submit(&mut chat, "typed meanwhile", at(3))), vec![]);
    assert_eq!(chat.composer.text(), "typed meanwhile");
    run(&mut chat, "/status", at(4));
    let effects = chat.thread_opened(Err("Cannot open thread 'thread-2': gone".to_owned()), at(5));
    assert!(!effects.contains(&Effect::NewThread));
    // The command that waited for the load runs now, on the old thread.
    assert_eq!(executes(&effects), [("/status", THREAD)]);
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.id.as_str()),
        Some(THREAD)
    );
    let last = exchanges(&chat).pop().expect("an entry");
    assert_eq!(last.level, CommandLevel::Error);
    assert!(last.output.contains("gone"), "{}", last.output);
    assert!(sends(&effects).is_empty());
    assert_eq!(chat.steering.count(), 0, "nothing was queued for either");
}

// ----- the catalog --------------------------------------------------------

#[test]
fn a_cached_catalog_works_before_the_connection_and_the_fetched_one_replaces_it() {
    let mut chat = chat();
    chat.use_cached_catalog(&entries("admin"), "default", "1.0.0");
    typed(&mut chat, "/restart", at(1));
    let rows = |chat: &mut Chat| {
        chat.slash_panel()
            .map(|view| {
                view.rows
                    .into_iter()
                    .map(|row| row.command)
                    .collect::<Vec<_>>()
            })
            .unwrap_or_default()
    };
    assert!(rows(&mut chat).contains(&"/restart".to_owned()));
    let mut connected = connection(Some(opened("")));
    connected.identity.id = "default".to_owned();
    chat.connected(connected, at(2));
    assert!(
        rows(&mut chat).contains(&"/restart".to_owned()),
        "same user and version"
    );
    // The fetched catalog replaces it, and a panel that is open repaints.
    assert_eq!(
        chat.catalog_fetched(Ok(entries("user")), at(3)),
        (vec![Effect::SaveCatalog(entries("user"))], true)
    );
    assert!(!rows(&mut chat).contains(&"/restart".to_owned()));
}

#[test]
fn a_cached_catalog_of_another_user_or_backend_version_is_dropped() {
    for (user, version) in [("someone-else", "1.0.0"), ("default", "0.9.0")] {
        let mut chat = chat();
        chat.use_cached_catalog(&entries("admin"), user, version);
        let mut connected = connection(None);
        connected.identity.id = "default".to_owned();
        chat.connected(connected, at(1));
        assert_eq!(chat.catalog, Catalog::default(), "{user} {version}");
    }
}

#[test]
fn a_fetched_catalog_repaints_only_an_open_panel() {
    let mut chat = ready();
    let saved = vec![Effect::SaveCatalog(entries("admin"))];
    assert_eq!(
        chat.catalog_fetched(Ok(entries("admin")), at(1)),
        (saved.clone(), false)
    );
    typed(&mut chat, "hello", at(1));
    assert_eq!(
        chat.catalog_fetched(Ok(entries("admin")), at(2)),
        (saved, false)
    );
}

#[test]
fn an_alias_command_fetches_the_catalog_again_and_its_alias_routes_at_once() {
    let mut chat = admin();
    run(&mut chat, "/alias create nymnew /thread show", at(1));
    let created = json!({"success": true, "command": "alias create", "markdown": "Created."});
    let effects = answer(&mut chat, &created, at(2));
    assert_eq!(effects, [Effect::FetchCatalog]);
    // A second change while the fetch is out asks again after it.
    run(&mut chat, "/alias delete nymold", at(3));
    let deleted = json!({"success": true, "command": "alias delete", "markdown": "Deleted."});
    assert_eq!(answer(&mut chat, &deleted, at(4)), []);
    let mut entries = entries("admin");
    for entry in &mut entries {
        if entry["name"] == "thread show" {
            entry["user_aliases"] = json!(["/nymnew"]);
        }
    }
    assert_eq!(
        chat.catalog_fetched(Ok(entries.clone()), at(5)),
        (
            vec![Effect::SaveCatalog(entries), Effect::FetchCatalog],
            false
        )
    );
    typed(&mut chat, "/nymne", at(5));
    let view = chat.slash_panel().expect("the panel");
    assert_eq!(view.rows[0].command, "/nymnew");
    // A fetch that failed keeps the catalog held.
    assert_eq!(
        chat.catalog_fetched(Err("refused".to_owned()), at(6)),
        (vec![], false)
    );
    assert!(
        chat.slash_panel()
            .is_some_and(|view| view.rows[0].command == "/nymnew")
    );
}

#[test]
fn a_non_admin_catalog_lists_only_what_that_account_may_run() {
    let commands = |kind: &str| {
        let mut chat = ready();
        chat.catalog = catalog(kind);
        typed(&mut chat, "/", at(1));
        let view = chat.slash_panel().expect("the panel");
        view.rows
            .into_iter()
            .map(|row| row.command)
            .collect::<Vec<_>>()
    };
    let admin = commands("admin");
    let user = commands("user");
    assert!(admin.contains(&"/restart".to_owned()));
    assert!(!user.contains(&"/restart".to_owned()));
    assert!(user.iter().all(|row| admin.contains(row)), "{user:?}");
}

// ----- the slash panel ----------------------------------------------------

#[test]
fn slash_opens_the_panel_with_help_first_and_typing_narrows_it() {
    let mut chat = admin();
    assert!(chat.slash_panel().is_none());
    typed(&mut chat, "/", at(1));
    let view = chat.slash_panel().expect("the panel");
    assert_eq!(view.rows[0].command, "/help");
    let all = view.rows.len();
    typed(&mut chat, "thr", at(2));
    let view = chat.slash_panel().expect("the panel");
    assert!(view.rows.len() < all);
    assert!(view.rows.iter().all(|row| row.command.starts_with("/thr")));
    // An exact spelling leads.
    typed(&mut chat, "ead show", at(3));
    let view = chat.slash_panel().expect("the panel");
    assert_eq!(view.rows[0].command, "/thread show");
    assert_eq!(view.selected, 0);
}

#[test]
fn the_rows_say_what_enter_does_in_words() {
    let mut chat = admin();
    typed(&mut chat, "/", at(1));
    let view = chat.slash_panel().expect("the panel");
    let tag = |command: &str| {
        let row = view
            .rows
            .iter()
            .find(|row| row.command == command)
            .unwrap_or_else(|| panic!("no {command}"));
        (row.marker.as_str(), row.description.clone())
    };
    assert_eq!(tag("/model").0, "form");
    assert_eq!(tag("/hooks").0, "form", "a menu opens a form too");
    assert_eq!(tag("/done").0, "args");
    assert_eq!(tag("/clear").0, "asks");
    assert_eq!(tag("/status").0, "shows");
    assert_eq!(tag("/cls").0, "runs");
    assert_eq!(tag("/retry").0, "runs");
    assert_eq!(tag("/undo").0, "asks");
    // Every command of this client's runs here: none is marked unbuilt.
    assert!(
        view.rows
            .iter()
            .all(|row| !row.description.contains("(later build)")),
        "{:?}",
        view.rows
    );
}

#[test]
fn tab_writes_the_selected_row_and_enter_runs_the_spelling_or_the_selected_row() {
    let mut chat = admin();
    typed(&mut chat, "/thread sh", at(1));
    assert_eq!(chat.key(Key::plain(KeyCode::Tab), at(2)), []);
    assert_eq!(chat.composer.text(), "/thread show");
    // Enter on an exact spelling runs what was typed, as typed.
    chat.composer.load("");
    typed(&mut chat, "/Status", at(3));
    assert_eq!(
        lines_run(&key(&mut chat, KeyCode::Enter, at(4))),
        ["/Status"]
    );
    answer(&mut chat, &said("ok"), at(5));
    // Else the selected row: Down picks the second.
    typed(&mut chat, "/model ", at(6));
    let second = chat.slash_panel().expect("the panel").rows[1]
        .command
        .clone();
    assert_eq!(second, "/model list");
    key(&mut chat, KeyCode::Down, at(7));
    let effects = key(&mut chat, KeyCode::Enter, at(8));
    assert_eq!(lines_run(&effects), [second.as_str()]);
    assert_eq!(remembered(&effects), [second.as_str()]);
}

#[test]
fn escape_closes_the_panel_keeps_the_text_and_stops_no_turn() {
    let mut chat = admin();
    submit(&mut chat, "long work", at(10));
    typed(&mut chat, "/th", at(20));
    assert!(chat.slash_panel().is_some());
    let effects = escape(&mut chat, at(30));
    assert_eq!(stops(&effects), 0);
    assert!(chat.slash_panel().is_none());
    assert_eq!(chat.composer.text(), "/th");
    // Typing opens it again; with it closed, Escape stops the turn.
    typed(&mut chat, "r", at(40));
    assert!(chat.slash_panel().is_some());
    escape(&mut chat, at(50));
    assert_eq!(stops(&escape(&mut chat, at(60))), 1);
}

#[test]
fn a_key_right_after_escape_is_still_its_alt_form_with_the_panel_open() {
    let mut chat = admin();
    typed(&mut chat, "/thread show", at(1));
    // Alt+Enter: a new line in the draft, not a run and not a close.
    key(&mut chat, KeyCode::Escape, at(10));
    let effects = key(&mut chat, KeyCode::Enter, at(12));
    assert!(executes(&effects).is_empty());
    assert_eq!(chat.composer.text(), "/thread show\n");
}

#[test]
fn up_and_down_move_the_panel_selection_and_leave_queued_messages_alone() {
    let mut chat = admin();
    submit(&mut chat, "long work", at(1));
    submit(&mut chat, "waiting", at(2));
    typed(&mut chat, "/sta", at(3));
    key(&mut chat, KeyCode::Down, at(4));
    assert_eq!(chat.slash_panel().expect("the panel").selected, 1);
    key(&mut chat, KeyCode::Up, at(5));
    assert_eq!(chat.slash_panel().expect("the panel").selected, 0);
    assert_eq!(chat.steering.count(), 1, "Down did not take the queue back");
    assert_eq!(chat.composer.text(), "/sta");
    // Also when nothing matches: the open panel has the key.
    typed(&mut chat, "zzz", at(6));
    assert!(chat.slash_panel().is_some_and(|view| view.rows.is_empty()));
    key(&mut chat, KeyCode::Down, at(7));
    assert_eq!(chat.steering.count(), 1);
    assert_eq!(chat.composer.text(), "/stazzz");
}

#[test]
fn a_usage_hint_follows_an_exact_spelling_and_no_key_takes_it() {
    let mut chat = admin();
    typed(&mut chat, "/thread rename", at(1));
    assert!(!chat.usage_hint().is_empty());
    assert!(!chat.context().suggest, "no history ghost beside it");
    key(&mut chat, KeyCode::Right, at(2));
    key(&mut chat, KeyCode::End, at(3));
    assert_eq!(chat.composer.text(), "/thread rename");
    key(&mut chat, KeyCode::Left, at(4));
    assert_eq!(chat.usage_hint(), "", "only with the caret at the end");
}

// ----- the history rule ---------------------------------------------------

#[test]
fn the_secret_vectors_decide_what_the_session_remembers() {
    let vectors = corpus::json("commands/secrets.json");
    for vector in vectors["vectors"].as_array().expect("a list") {
        let line = vector["line"].as_str().expect("a line");
        if line.trim().is_empty() || line.trim() == "/" {
            continue;
        }
        let secret = vector["secret"].as_bool().expect("a verdict");
        let mut chat = ready();
        chat.catalog = catalog(vector["catalog"].as_str().expect("a catalog"));
        let effects = run(&mut chat, line, at(1));
        let kept = !remembered(&effects).is_empty();
        // A command this build does not run is not taken at all.
        let taken = !effects.is_empty() || chat.composer.text().is_empty();
        if taken {
            assert_eq!(kept, !secret, "{line:?}: {effects:?}");
        }
        if secret && !executes(&effects).is_empty() {
            // Forwarded: the bar and the echo name the command only. (A
            // chat message is the user's message, shown as sent.)
            let bar = notice_text(&chat, at(2));
            answer(&mut chat, &said("ok"), at(3));
            let shown = format!("{bar} {:?}", chat.session.transcript);
            assert!(!shown.contains("TYPED-SECRET-VALUE"), "{line:?}: {shown}");
        }
    }
}

#[test]
fn a_line_that_may_carry_a_secret_is_sent_whole_and_echoed_by_its_words() {
    let mut chat = admin();
    let effects = run(&mut chat, "/auth set OPENAI_API_KEY sk-not-real-123", at(1));
    assert_eq!(
        lines_run(&effects),
        ["/auth set OPENAI_API_KEY sk-not-real-123"]
    );
    assert!(remembered(&effects).is_empty());
    assert_eq!(notice_text(&chat, at(2)), "Running /auth set...");
    answer(&mut chat, &said("Saved."), at(3));
    assert_eq!(exchanges(&chat)[0].line, "/auth set");
    key(&mut chat, KeyCode::Up, at(4));
    assert_eq!(chat.composer.text(), "", "nothing to recall");
}

// ----- /help --------------------------------------------------------------

#[test]
fn help_listings_are_the_servers_with_this_clients_commands_added() {
    let index =
        "## Nymeria Slash Commands\n\n**Thread:** `/clear`, `/thread`\n\nType `/help <command>`.";
    for line in ["/help", "/help all", "/h"] {
        let mut chat = admin();
        assert_eq!(lines_run(&run(&mut chat, line, at(1))), [line]);
        answer(&mut chat, &said(index), at(2));
        let output = &exchanges(&chat)[0].output;
        assert!(output.contains("`/cls`"), "{line}: {output}");
        for command in ["`/retry`", "`/undo`", "`/export`", "`/copy`"] {
            assert!(output.contains(command), "{line}: {command} in {output}");
        }
        assert!(!output.contains("later build"), "{line}: {output}");
    }
    // The server's card for one of its commands is shown as it is.
    let mut chat = admin();
    assert_eq!(
        lines_run(&run(&mut chat, "/help think", at(1))),
        ["/help think"]
    );
    answer(&mut chat, &said("## /think\n\nReasoning."), at(2));
    assert_eq!(exchanges(&chat)[0].output, "## /think\n\nReasoning.");
}

#[test]
fn help_for_this_clients_own_command_is_answered_here() {
    let mut chat = admin();
    let effects = run(&mut chat, "/help retry", at(1));
    assert!(executes(&effects).is_empty());
    let card = &exchanges(&chat)[0];
    assert_eq!(card.line, "/help retry");
    assert!(card.output.starts_with("## /retry"), "{}", card.output);
    assert!(
        card.output.ends_with("nym runs this one itself."),
        "{}",
        card.output
    );
    for built in [
        "undo",
        "theme",
        "toolicon",
        "statusbar",
        "details",
        "transcript",
        "copy",
        "login",
        "logout",
        "reconnect",
        "account switch",
        "export",
        "import",
        "artifacts open",
        "artifacts download",
        "doctor terminal",
        "doctor api",
    ] {
        run(&mut chat, &format!("/help {built}"), at(1));
        let card = &exchanges(&chat).last().expect("a card").output;
        assert!(
            card.ends_with("nym runs this one itself."),
            "{built}: {card}"
        );
    }
    let effects = run(&mut chat, "/h /exit", at(2));
    assert!(executes(&effects).is_empty());
    assert!(
        exchanges(&chat)[1]
            .output
            .ends_with("nym runs this one itself.")
    );
}

// ----- forms --------------------------------------------------------------

/// A session whose command `line` was answered with the fixture's result.
fn with_form(id: &str) -> (Chat, Value) {
    let fixture = form_fixture(id);
    let line = fixture["request"]["line"].as_str().unwrap_or("/example");
    let mut chat = admin();
    run(&mut chat, line, at(1));
    answer(&mut chat, &fixture["response"], at(2));
    (chat, fixture)
}

/// The value under `key`, or the Rust client's own (a deviation).
fn rusty<'a>(object: &'a Value, key: &str) -> &'a Value {
    object
        .get("rust")
        .and_then(|rust| rust.get(key))
        .unwrap_or(&object[key])
}

#[test]
fn every_recorded_form_session_typed_into_the_session_sends_its_line() {
    // The fixtures' panel actions as keys.
    let mut sessions = 0;
    for (id, fixture) in corpus::json_files("forms/fixtures") {
        for session in fixture["sessions"].as_array().into_iter().flatten() {
            sessions += 1;
            let (mut chat, _) = with_form(&id);
            assert!(chat.form().is_some(), "{id}: a form opens");
            let mut effects = Vec::new();
            for (index, step) in session["steps"]
                .as_array()
                .expect("steps")
                .iter()
                .enumerate()
            {
                let delta = step["delta"].as_i64().unwrap_or(0);
                let now = at(10 + index as u64);
                match step["do"].as_str().expect("an action") {
                    "type" => {
                        effects.extend(chat.key(Key::ctrl('u'), now));
                        effects.extend(chat.key(Key::ctrl('k'), now));
                        let text = step["text"].as_str().expect("text").to_owned();
                        effects.extend(chat.key(Key::Paste(text), now));
                    }
                    "move" => {
                        let code = if delta < 0 {
                            KeyCode::Up
                        } else {
                            KeyCode::Down
                        };
                        for _ in 0..delta.unsigned_abs() {
                            effects.extend(key(&mut chat, code, now));
                        }
                    }
                    "toggle" => effects.extend(chat.key(Key::char(' '), now)),
                    "tab" => {
                        let code = if delta < 0 {
                            KeyCode::BackTab
                        } else {
                            KeyCode::Tab
                        };
                        for _ in 0..delta.unsigned_abs() {
                            effects.extend(key(&mut chat, code, now));
                        }
                        if let Some(draft) = step["draft"].as_str() {
                            assert_eq!(chat.composer.text(), draft, "{id}: step {index}");
                        }
                    }
                    other => panic!("{id}: an unknown action {other}"),
                }
                let view = rusty(step, "view");
                let form = chat.form().expect("still open");
                assert_eq!(json!(form.active_tab()), view["tab"], "{id}: step {index}");
                assert_eq!(json!(form.input_text()), view["text"], "{id}: step {index}");
            }
            effects.extend(key(&mut chat, KeyCode::Enter, at(100)));
            match rusty(session, "dispatch").as_str() {
                Some(line) => {
                    assert_eq!(
                        lines_run(&effects),
                        [line],
                        "{id}: {}",
                        session["description"]
                    );
                    assert!(chat.form().is_some_and(nym_core::form::Form::is_busy));
                }
                None => {
                    assert!(lines_run(&effects).is_empty(), "{id}");
                    assert!(chat.form().is_none(), "{id}: a quiet close");
                }
            }
            assert!(
                remembered(&effects).is_empty(),
                "{id}: a form remembers nothing"
            );
        }
    }
    assert!(sessions > 30, "{sessions}");
}

#[test]
fn a_form_puts_the_chat_draft_aside_and_its_answer_closes_it() {
    let fixture = form_fixture("model-picker");
    let mut chat = admin();
    run(&mut chat, "/model", at(1));
    // Typed while the command was out.
    typed(&mut chat, "half a thought", at(2));
    answer(&mut chat, &fixture["response"], at(3));
    assert_eq!(chat.composer.text(), "", "the composer is the form's");
    assert!(!chat.context().history, "a form step has no history");
    assert!(chat.slash_panel().is_none());
    typed(&mut chat, "opus", at(4));
    let effects = key(&mut chat, KeyCode::Enter, at(5));
    let [line] = lines_run(&effects)[..] else {
        panic!("{effects:?}");
    };
    assert!(line.starts_with("/model claude-opus"), "{line}");
    // The step is echoed; its answer closes the form, the draft is back.
    answer(&mut chat, &form_fixture("hint-model")["response"], at(6));
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), "half a thought");
    assert_eq!(exchanges(&chat).last().map(|e| e.line.as_str()), Some(line));
}

#[test]
fn escape_or_ctrl_g_closes_a_form_and_sends_nothing() {
    for close in [None, Some('g')] {
        let (mut chat, _) = with_form("model-picker");
        typed(&mut chat, "opus", at(3));
        let effects = match close {
            None => escape(&mut chat, at(4)),
            Some(letter) => chat.key(Key::ctrl(letter), at(4)),
        };
        assert!(executes(&effects).is_empty() && stops(&effects) == 0);
        assert!(chat.form().is_none());
        assert_eq!(chat.composer.text(), "");
        let note = &exchanges(&chat).last().expect("the note").notes;
        assert_eq!(note, &["Closed. Nothing was sent.".to_owned()], "{close:?}");
    }
}

/// Keys pressed in an open form, before it is closed.
type Presses = fn(&mut Chat);

#[test]
fn a_menu_or_a_picker_only_looked_at_closes_without_a_word() {
    let looks: [(&str, Presses); 4] = [
        ("nothing pressed", |_| {}),
        ("only moved", |chat| {
            for code in [KeyCode::Down, KeyCode::Down, KeyCode::Right, KeyCode::Up] {
                key(chat, code, at(3));
            }
        }),
        ("typed and taken back", |chat| {
            typed(chat, "a ", at(3));
            key(chat, KeyCode::Backspace, at(3));
            key(chat, KeyCode::Backspace, at(3));
        }),
        ("ticked and unticked", |chat| {
            typed(chat, "  ", at(3));
        }),
    ];
    for (id, tries) in [
        ("family-menu", &looks[..2]),
        ("model-picker", &looks[..3]),
        ("scope-picker", &looks[..3]),
        ("checkbox-form", &[looks[0], looks[1], looks[3]]),
        ("chain-text-step", &looks[..1]),
        ("confirm-question", &looks[..1]),
    ] {
        for (what, presses) in tries {
            let (mut chat, _) = with_form(id);
            let before = chat.session.transcript.len();
            presses(&mut chat);
            assert!(chat.form().is_some(), "{id}, {what}: still open");
            let effects = escape(&mut chat, at(4));
            assert!(executes(&effects).is_empty(), "{id}, {what}: {effects:?}");
            assert!(chat.form().is_none());
            assert_eq!(chat.session.transcript.len(), before, "{id}, {what}");
            assert_eq!(chat.notice(at(5)), None, "{id}, {what}");
        }
    }
}

#[test]
fn a_form_begun_and_closed_says_that_nothing_was_sent() {
    let begins: [(&str, Presses); 3] = [
        ("checkbox-form", |chat| {
            typed(chat, " ", at(3));
        }),
        ("chain-text-step", |chat| {
            typed(chat, "mistral-large", at(3));
        }),
        // Typed on one tab, closed from another.
        ("scope-picker", |chat| {
            typed(chat, "web", at(3));
            key(chat, KeyCode::Right, at(3));
        }),
    ];
    for (id, presses) in begins {
        let (mut chat, _) = with_form(id);
        presses(&mut chat);
        assert!(executes(&escape(&mut chat, at(4))).is_empty(), "{id}");
        let last = exchanges(&chat).pop().expect("a line");
        assert_eq!(last.notes, ["Closed. Nothing was sent."], "{id}");
        assert_eq!((last.line.as_str(), last.output.as_str()), ("", ""));
    }
}

#[test]
fn a_form_waiting_on_its_step_is_frozen_and_closing_it_says_the_step_goes_on() {
    let (mut chat, _) = with_form("model-picker");
    key(&mut chat, KeyCode::Enter, at(3));
    let form = chat.form().expect("open").clone();
    assert!(form.is_busy());
    typed(&mut chat, "xyz", at(4));
    key(&mut chat, KeyCode::Down, at(5));
    assert!(lines_run(&key(&mut chat, KeyCode::Enter, at(6))).is_empty());
    assert_eq!(chat.form(), Some(&form), "nothing changed it");
    assert_eq!(chat.composer.text(), "");
    escape(&mut chat, at(7));
    assert!(chat.form().is_none());
    assert_eq!(
        exchanges(&chat).last().expect("the note").notes,
        ["Closed. The step already sent finishes on the backend."]
    );
    // Its answer lands as output and opens nothing.
    answer(&mut chat, &form_fixture("model-picker")["response"], at(8));
    assert!(chat.form().is_none());
}

#[test]
fn a_step_dismissed_before_it_was_sent_is_never_sent() {
    let (mut chat, _) = with_form("confirm-question");
    // Another command is out when Enter is pressed: the step waits.
    run(&mut chat, "/status", at(3));
    key(&mut chat, KeyCode::Enter, at(4));
    assert_eq!(chat.commands_waiting(), 1);
    // The form says so, and what Escape then does to it.
    let view = chat.form_view().expect("the form");
    assert!(view.busy);
    assert_eq!(view.waiting_for.as_deref(), Some("/status"));
    escape(&mut chat, at(5));
    assert_eq!(chat.commands_waiting(), 0);
    assert!(lines_run(&answer(&mut chat, &said("ok"), at(6))).is_empty());
    assert_eq!(exchanges(&chat)[1].notes, ["Closed. Nothing was sent."]);
}

/// A step says that it was sent once it was, and not before.
#[test]
fn a_step_says_what_it_waits_for_until_it_is_sent() {
    let mut chat = admin();
    run(&mut chat, "/model", at(1));
    run(&mut chat, "/tools list all", at(2));
    let effects = answer(
        &mut chat,
        &form_fixture("chain-text-step")["response"],
        at(3),
    );
    assert_eq!(lines_run(&effects), ["/tools list all"]);
    let waits_for = |chat: &Chat| {
        let view = chat.form_view().expect("the form");
        (view.busy, view.waiting_for)
    };
    typed(&mut chat, "mistral", at(4));
    assert_eq!(waits_for(&chat), (false, None), "not submitted yet");
    assert!(lines_run(&key(&mut chat, KeyCode::Enter, at(5))).is_empty());
    // The command's words, without what was given to it.
    assert_eq!(waits_for(&chat), (true, Some("/tools list".to_owned())));
    let effects = answer(&mut chat, &said("the tools"), at(6));
    assert_eq!(lines_run(&effects).len(), 1, "{effects:?}");
    assert_eq!(waits_for(&chat), (true, None), "on its way");
}

#[test]
fn a_confirm_question_sends_the_line_with_yes() {
    let (mut chat, _) = with_form("confirm-question");
    assert_eq!(chat.form().map(nym_core::form::Form::title), Some("/clear"));
    assert_eq!(
        lines_run(&key(&mut chat, KeyCode::Enter, at(3))),
        ["/clear --yes"]
    );
    // Typed with `--yes`, it is the server's to run without asking.
    let mut chat = admin();
    assert_eq!(
        lines_run(&run(&mut chat, "/clear --yes", at(1))),
        ["/clear --yes"]
    );
}

#[test]
fn a_chains_next_step_replaces_the_form_and_its_notes_are_the_output() {
    let mut chat = admin();
    typed(&mut chat, "my draft", at(0));
    chat.composer.load("my draft");
    run(&mut chat, "/provider setup mistral", at(1));
    typed(&mut chat, "kept aside", at(1));
    answer(
        &mut chat,
        &form_fixture("chain-first-step")["response"],
        at(2),
    );
    typed(&mut chat, "code-abc", at(3));
    key(&mut chat, KeyCode::Enter, at(4));
    answer(
        &mut chat,
        &form_fixture("chain-later-step")["response"],
        at(5),
    );
    let form = chat.form().expect("the next step");
    assert!(form.title().starts_with("CLIProxy login"));
    assert!(!form.is_busy());
    let last = exchanges(&chat).pop().expect("the step's entry");
    assert_eq!(
        last.output,
        "Callback delivered; waiting for the proxy to confirm the login."
    );
    // Closing the chain brings back the draft from before it. The step
    // before this one was sent, so the line is about this one alone.
    typed(&mut chat, "half", at(6));
    escape(&mut chat, at(7));
    assert_eq!(chat.composer.text(), "kept aside");
    let last = exchanges(&chat).pop().expect("a line");
    assert_eq!(last.notes, ["Closed. This step was not sent."]);
}

#[test]
fn a_secret_step_is_masked_and_reaches_no_history_echo_or_bar() {
    let (mut chat, _) = with_form("chain-first-step");
    assert!(chat.context().secret);
    let effects = typed(&mut chat, "sk-TYPED-IN-FORM", at(3));
    assert!(remembered(&effects).is_empty());
    let effects = key(&mut chat, KeyCode::Enter, at(4));
    assert_eq!(
        lines_run(&effects),
        ["/provider setup key sk-TYPED-IN-FORM"]
    );
    assert!(remembered(&effects).is_empty());
    assert!(!notice_text(&chat, at(5)).contains("sk-TYPED"));
    // Even an answer saying it runs in a turn does not send it as chat.
    let effects = answer(
        &mut chat,
        &json!({"success": false, "data": {"execution_kind": "chat_stream"}}),
        at(6),
    );
    assert!(sends(&effects).is_empty());
    let everything = format!("{:?}", chat.session.transcript);
    assert!(!everything.contains("sk-TYPED"), "{everything}");
    key(&mut chat, KeyCode::Up, at(7));
    assert_eq!(chat.composer.text(), "");
}

#[test]
fn a_secret_steps_value_stays_hidden_where_the_line_rule_would_let_it_through() {
    // A masked field under a command the history rule does not flag: the
    // step itself says the value is a secret.
    let mut result = form_fixture("chain-first-step")["response"].clone();
    result["data"]["form"]["submit"]["command"] = json!("thread rename {api_key}");
    result["data"]["form"]["tabs"][0]["submit"]["command"] = json!("thread rename {api_key}");
    let mut chat = admin();
    run(&mut chat, "/thread rename", at(1));
    answer(&mut chat, &result, at(2));
    assert!(chat.context().secret);
    typed(&mut chat, "hidden-value-123", at(3));
    let effects = key(&mut chat, KeyCode::Enter, at(4));
    assert_eq!(lines_run(&effects), ["/thread rename hidden-value-123"]);
    assert_eq!(notice_text(&chat, at(5)), "Running /thread rename...");
    let effects = answer(
        &mut chat,
        &json!({"success": false, "data": {"execution_kind": "chat_stream"}}),
        at(6),
    );
    assert!(sends(&effects).is_empty(), "never sent as chat");
    assert_eq!(
        exchanges(&chat).last().map(|e| e.line.as_str()),
        Some("/thread rename")
    );
    assert!(!format!("{:?}", chat.session.transcript).contains("hidden-value"));
}

#[test]
fn a_form_of_a_version_this_client_does_not_know_shows_the_markdown() {
    let (chat, fixture) = with_form("unusable-version-2");
    assert!(chat.form().is_none());
    assert_eq!(
        exchanges(&chat)[0].output,
        fixture["response"]["markdown"]
            .as_str()
            .expect("markdown")
            .trim()
    );
}

#[test]
fn a_switch_forgets_the_prompts_waiting_on_the_thread_left() {
    let approval = |record: &str| {
        json!({"type": "hook_approval", "thread_id": THREAD, "record_id": record,
            "tool_name": "bash_execute", "prompt": "Deploy now?", "tool_args_preview": "deploy.sh"})
    };
    let mut chat = admin();
    run(&mut chat, "/thread switch thread-2", at(1));
    // Asked on the thread left while the switch is on its way: they wait.
    feed(&mut chat, feed_event(approval("rec-1")));
    feed(&mut chat, feed_event(approval("rec-2")));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(2),
    );
    let effects = chat.thread_opened(Ok(opened_thread("thread-2", "Other")), at(3));
    assert!(effects.contains(&Effect::Watch(WatchEffect::FetchPrompts)));
    chat.heard(Heard::Prompts(Vec::new()), at(4));
    assert!(
        chat.form().is_none(),
        "nothing of thread-1 is asked on thread-2"
    );
}
