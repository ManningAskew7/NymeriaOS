//! The connection and file commands in the session: `/login`, `/logout`,
//! `/reconnect`, `/account switch`, `/export`, `/import`, `/artifacts
//! open|download`, `/doctor terminal|api`. The letters over the groups (L
//! login, O logout, R reconnect, W account switch, E export, I import, A
//! artifacts, D doctor) mark the same behaviors in the tests of the work
//! itself (`chat/link_io/tests.rs`, `chat/file_io/tests.rs`).

use nym_core::form::Form;
use nym_core::state::{Artifact, CommandExchange, CommandLevel};
use nym_protocol::Health;

use super::super::link::Ask;
use super::super::panels::Local;
use super::commands::{
    answer, catalog, entries, escape, exchanges, executes, form_fixture, key, opened_thread, run,
    typed,
};
use super::*;
use crate::connect::Backend;
use crate::export::Imported;
use crate::login::{Place, Secret};

const TOKEN: &str = "nym_typed_secret_token";

fn links(effects: &[Effect]) -> Vec<&Link> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Link(link) => Some(link),
            _ => None,
        })
        .collect()
}

/// An export's answer.
fn saved(path: &str) -> Saved {
    Saved {
        said: "Exported 3 messages (Markdown, 10 bytes) to".to_owned(),
        path: path.to_owned(),
    }
}

fn last(chat: &Chat) -> CommandExchange {
    (*exchanges(chat).last().expect("an exchange")).clone()
}

fn place(url: &str, user: &str) -> Place {
    Place {
        api_url: url.to_owned(),
        user_id: user.to_owned(),
    }
}

fn identity(id: &str) -> Identity {
    Identity {
        id: id.to_owned(),
        display_name: format!("{id} name"),
        ..Identity::default()
    }
}

/// What the loop reports for a proven connection.
fn proven(url: &str, user: &str, id: &str, opened: Option<Opened>) -> LinkOutcome {
    LinkOutcome::Linked(Box::new(Linked {
        place: place(url, user),
        connected: Connected {
            identity: identity(id),
            ..connection(opened)
        },
        said: vec![(format!("Connected to {url} as {user}."), false)],
    }))
}

/// `ready()` with the identity `sam`.
fn signed_in() -> Chat {
    let mut chat = ready();
    chat.identity = Some(identity("sam"));
    chat
}

/// Answers the token step with `token`.
fn enter_token(chat: &mut Chat, token: &str, now: Duration) -> Vec<Effect> {
    let mut effects = typed(chat, token, now);
    effects.extend(key(chat, KeyCode::Enter, now));
    effects
}

// ----- /login ---------------------------------------------------------------

#[test]
fn a_login_elsewhere_asks_for_the_token_in_a_masked_step_that_keeps_nothing() {
    // L3, L4.
    let mut chat = signed_in();
    chat.composer.load("");
    let effects = run(
        &mut chat,
        "/login https://remote.example/ --user-id robin",
        at(1),
    );
    assert!(links(&effects).is_empty(), "nothing sent before a token");
    assert_eq!(
        remembered(&effects),
        ["/login https://remote.example/ --user-id robin"]
    );
    assert!(chat.context().secret, "the step is masked");
    assert_eq!(chat.form().map(Form::title), Some("Login"));
    let effects = enter_token(&mut chat, TOKEN, at(2));
    assert_eq!(
        links(&effects),
        [&Link::Login {
            place: place("https://remote.example", "robin"),
            token: Some(Secret::new(TOKEN.to_owned())),
            first: false,
        }]
    );
    assert!(remembered(&effects).is_empty());
    assert!(chat.form().is_none());
    assert_eq!(
        chat.composer.text(),
        "",
        "the draft is back, the token gone"
    );
    assert!(!format!("{effects:?}").contains(TOKEN));
    assert_eq!(notice_text(&chat, at(3)), "Running /login...");
    // Up walks the history: the login line, never the token.
    key(&mut chat, KeyCode::Up, at(4));
    assert_eq!(
        chat.composer.text(),
        "/login https://remote.example/ --user-id robin"
    );
    let transcript = format!("{:?}", chat.session.transcript);
    assert!(!transcript.contains(TOKEN), "{transcript}");
}

#[test]
fn a_login_on_this_machine_tries_the_saved_token_first() {
    // L2.
    let mut chat = signed_in();
    let effects = run(&mut chat, "/login http://127.0.0.1:8010", at(1));
    assert_eq!(
        links(&effects),
        [&Link::Login {
            place: place("http://127.0.0.1:8010", "default"),
            token: None,
            first: false,
        }]
    );
    assert!(chat.form().is_none());
    // Refused there: why, then the token step.
    let refused = LinkOutcome::AskToken {
        place: place("http://127.0.0.1:8010", "default"),
        refused: Some((401, "Token expired".to_owned())),
    };
    assert_eq!(chat.linked(refused, at(2)), []);
    assert!(chat.context().secret);
    let note = &last(&chat).notes[0];
    assert!(
        note.starts_with("http://127.0.0.1:8010 refused the saved token (Token expired)"),
        "{note}"
    );
    // Escape cancels, with Python's note about the saved token.
    escape(&mut chat, at(3));
    let cancelled = last(&chat);
    assert_eq!(cancelled.line, "/login http://127.0.0.1:8010");
    assert_eq!(cancelled.level, CommandLevel::Info, "not an error");
    assert!(
        cancelled
            .output
            .starts_with("Login cancelled. The saved token is refused by"),
        "{}",
        cancelled.output
    );
}

#[test]
fn a_bare_login_asks_for_the_address_and_an_empty_one_is_the_sessions() {
    // L3.
    let mut chat = signed_in();
    run(&mut chat, "/login", at(1));
    assert!(!chat.context().secret, "an address is not masked");
    assert!(matches!(
        chat.form.as_ref().and_then(|open| open.local.as_ref()),
        Some(Local::Login(Ask::Address { .. }))
    ));
    let effects = key(&mut chat, KeyCode::Enter, at(2));
    assert!(links(&effects).is_empty());
    assert!(matches!(
        chat.form.as_ref().and_then(|open| open.local.as_ref()),
        Some(Local::Login(Ask::Token { place, .. })) if place.api_url == "http://backend.test"
    ));
    // An empty token cancels.
    let effects = key(&mut chat, KeyCode::Enter, at(3));
    assert!(links(&effects).is_empty());
    assert_eq!(last(&chat).output, "Login cancelled.");
}

#[test]
fn an_address_or_option_login_cannot_use_is_refused_and_not_kept() {
    // L1, L10.
    for (line, said) in [
        ("/login ftp://host", "Cannot use that address: "),
        (
            "/login http://sam:hunter2@host",
            "Cannot use that address: ",
        ),
        ("/login http://host?token=x", "Cannot use that address: "),
        ("/login --token nym_x", "There is no option --token."),
        ("/login --token=nym_x", "There is no option --token."),
        (
            "/login http://host --api-key=nym_x",
            "There is no option --api-key.",
        ),
        (
            "/login http://a http://b",
            "Usage: /login [address] [--user-id <id>]",
        ),
        (
            "/login http://a --user-id",
            "Usage: /login [address] [--user-id <id>]",
        ),
        ("/login 'unclosed", "A quote is not closed."),
    ] {
        let mut chat = signed_in();
        let effects = run(&mut chat, line, at(1));
        assert!(acts(effects.clone()).is_empty(), "{line}: {effects:?}");
        assert!(remembered(&effects).is_empty(), "{line}");
        let answer = last(&chat);
        assert_eq!(answer.line, "/login", "{line}");
        assert!(answer.output.starts_with(said), "{line}: {}", answer.output);
        assert!(!answer.output.contains("hunter2") && !answer.output.contains("nym_x"));
        assert_eq!(chat.composer.text(), "");
        key(&mut chat, KeyCode::Up, at(2));
        assert_eq!(chat.composer.text(), "", "{line} is not in the history");
    }
}

#[test]
fn a_connection_change_waits_for_what_is_running_and_keeps_the_line() {
    // B4.
    let mut chat = signed_in();
    submit(&mut chat, "hello", at(1));
    assert!(chat.busy.is_some());
    for line in [
        "/login http://localhost:8000",
        "/logout",
        "/reconnect",
        "/account switch robin",
    ] {
        let effects = run(&mut chat, line, at(2));
        assert!(
            links(&effects).is_empty() && !effects.contains(&Effect::Logout),
            "{line}"
        );
        assert_eq!(chat.composer.text(), line);
        assert!(
            notice_text(&chat, at(3)).ends_with("has to wait: a turn is running."),
            "{line}"
        );
    }
    // One change at a time.
    let mut chat = signed_in();
    run(&mut chat, "/reconnect", at(1));
    run(&mut chat, "/logout", at(2));
    assert_eq!(
        notice_text(&chat, at(3)),
        "/logout has to wait: /reconnect is running."
    );
    // A file command works with the connection it started on.
    let mut chat = signed_in();
    assert!(matches!(
        acts(run(&mut chat, "/export", at(1))).as_slice(),
        [Effect::Export(_)]
    ));
    let effects = run(&mut chat, "/login http://localhost:8000", at(2));
    assert!(links(&effects).is_empty(), "{effects:?}");
    assert_eq!(chat.composer.text(), "/login http://localhost:8000");
    assert_eq!(
        notice_text(&chat, at(3)),
        "/login has to wait: /export is running."
    );
    chat.local_done(Ok(saved("/tmp/x.json")));
    chat.composer.load("");
    let effects = run(&mut chat, "/login http://localhost:8000", at(4));
    assert_eq!(links(&effects).len(), 1, "it goes once the export answered");
}

#[test]
fn a_failed_change_leaves_the_session_as_it_was_and_what_waited_goes_on() {
    // L5, R3, W2.
    let mut chat = signed_in();
    run(&mut chat, "/account switch robin", at(1));
    // Typed meanwhile: it waits for the answer.
    let effects = submit(&mut chat, "hello", at(2));
    assert!(sends(&effects).is_empty());
    assert!(notice_text(&chat, at(2)).contains("sent once /account switch has answered"));
    let refused = LinkOutcome::Failed("Could not switch to robin: refused".to_owned());
    let effects = chat.linked(refused, at(3));
    assert_eq!(sends(&effects).len(), 1, "the message goes out now");
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.id.as_str()),
        Some(THREAD)
    );
    assert_eq!(
        chat.identity.as_ref().map(|who| who.id.as_str()),
        Some("sam")
    );
    assert_eq!(chat.user_id, "default");
    let answer = last(&chat);
    assert_eq!(
        (answer.line.as_str(), answer.level),
        ("/account switch robin", CommandLevel::Error)
    );
}

#[test]
fn the_same_backend_and_identity_keep_the_thread() {
    // L7, L8.
    let mut chat = signed_in();
    run(&mut chat, "/login http://backend.test", at(1));
    enter_token(&mut chat, TOKEN, at(1));
    let effects = chat.linked(proven("http://backend.test", "default", "sam", None), at(2));
    assert!(!effects.contains(&Effect::NewThread), "{effects:?}");
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.id.as_str()),
        Some(THREAD)
    );
    let answer = last(&chat);
    assert_eq!(
        answer.output,
        "Connected to http://backend.test as default."
    );
    assert_eq!(answer.level, CommandLevel::Success);
}

#[test]
fn another_spelling_of_the_same_address_keeps_the_thread_and_another_address_does_not() {
    // L8, D101: `localhost` and `127.0.0.1` on one port are one backend.
    let thread_after = |from: &str, to: &str| {
        let mut chat = signed_in();
        chat.api_url = from.to_owned();
        run(&mut chat, "/reconnect", at(1));
        let effects = chat.linked(proven(to, "default", "sam", None), at(2));
        let thread = chat.thread.as_ref().map(|thread| thread.id.clone());
        assert_eq!(effects.contains(&Effect::NewThread), thread.is_none());
        assert_eq!(chat.api_url, to, "the address used from now on");
        thread
    };
    let (localhost, address) = ("http://localhost:8000", "http://127.0.0.1:8000");
    for (from, to) in [(localhost, address), (address, localhost)] {
        assert_eq!(thread_after(from, to).as_deref(), Some(THREAD), "{to}");
    }
    for elsewhere in [
        "http://127.0.0.1:8010",
        "https://127.0.0.1:8000",
        "http://127.0.0.1:8000/nymeria",
        "http://192.168.1.5:8000",
    ] {
        assert_eq!(thread_after(localhost, elsewhere), None, "{elsewhere}");
        assert_eq!(thread_after(elsewhere, localhost), None, "{elsewhere}");
    }
}

#[test]
fn a_reconnect_at_the_launchs_own_address_keeps_the_thread_however_it_was_spelled() {
    // L8, D101: the session shows the address as the URL library writes it,
    // and the loop hands it back as it was given.
    for launched_at in [
        "https://nym.example:443",
        "http://nym.example:80",
        "http://127.1:8000",
        "https://m\u{fc}nchen.example",
        "http://nym.example/my backend",
    ] {
        let mut chat = chat_at(launched_at);
        let shown = chat.api_url.clone();
        assert_ne!(
            shown, launched_at,
            "another spelling, or this shows nothing"
        );
        chat.connected(connection(Some(opened("A title"))), at(0));
        chat.identity = Some(identity("sam"));
        run(&mut chat, "/reconnect", at(1));
        let effects = chat.linked(proven(launched_at, "default", "sam", None), at(2));
        assert!(!effects.contains(&Effect::NewThread), "{launched_at}");
        assert_eq!(
            chat.thread.as_ref().map(|thread| thread.id.as_str()),
            Some(THREAD),
            "{launched_at}"
        );
        assert_eq!(chat.api_url, shown, "and is shown as before");
    }
}

#[test]
fn another_backend_or_identity_starts_a_new_thread_and_hands_back_what_waited() {
    // L8, W1, W3.
    let mut chat = signed_in();
    run(&mut chat, "/account switch robin", at(1));
    run(&mut chat, "/status", at(2));
    let effects = chat.linked(proven("http://backend.test", "robin", "robin", None), at(3));
    assert!(effects.contains(&Effect::NewThread));
    assert!(
        effects.contains(&Effect::FetchCatalog),
        "the catalog is this identity's"
    );
    assert!(
        executes(&effects).is_empty(),
        "the waiting command is not run as robin"
    );
    assert_eq!(chat.composer.text(), "/status");
    // Said in the transcript on screen from now on, under the answer.
    let shown = exchanges(&chat);
    let [answer, returned] = shown.as_slice() else {
        panic!("the answer and what came back: {shown:?}");
    };
    assert_eq!(answer.line, "/account switch robin");
    assert_eq!(
        returned.notes,
        ["Back in the composer: a waiting command, meant for the connection before."]
    );
    assert!(chat.thread.is_none());
    assert_eq!(chat.user_id, "robin");
    assert_eq!(
        chat.identity.as_ref().map(|who| who.id.as_str()),
        Some("robin")
    );
    assert_eq!(chat.phase, Phase::Ready);
}

#[test]
fn a_new_place_brings_its_own_account_for_the_welcome() {
    // R1: what the panel says is the account's the session is on now.
    let about = |total: u64| {
        let read = json!({"threads": {"total_count": total}});
        Some(Ok(serde_json::from_value(read).expect("an overview")))
    };
    let mut chat = signed_in();
    for (user, total) in [("robin", 7), ("kim", 9)] {
        run(&mut chat, &format!("/account switch {user}"), at(1));
        let mut outcome = proven("http://backend.test", user, user, None);
        if let LinkOutcome::Linked(linked) = &mut outcome {
            linked.connected.account = about(total);
        }
        chat.linked(outcome, at(2));
        assert!(chat.thread.is_none());
        assert_eq!(chat.account, about(total), "{user}");
    }
}

#[test]
fn a_new_place_forgets_what_a_command_said_of_the_one_before() {
    let mut chat = signed_in();
    chat.model_hint = Some("hinted".to_owned());
    chat.reasoning_hint = Some(None);
    run(&mut chat, "/account switch robin", at(1));
    chat.linked(proven("http://backend.test", "robin", "robin", None), at(2));
    assert_eq!(chat.model_hint, None);
    assert_eq!(chat.reasoning_hint, None);
    assert_eq!(chat.session.model, "", "nothing ran here yet");
}

#[test]
fn an_answer_asked_for_over_the_connection_before_is_dropped() {
    let mut chat = signed_in();
    chat.feed(FeedItem::Up, at(0));
    let Some(Effect::Poll { thread_id, number }) = chat.tick(at(90_000)).pop() else {
        panic!("a poll was due");
    };
    run(&mut chat, "/reconnect", at(90_001));
    chat.linked(
        proven("http://backend.test", "default", "sam", None),
        at(90_002),
    );
    let before = chat.latency_ms;
    assert!(!chat.polled(thread_id.as_deref(), number, Some(4_321), None));
    assert_eq!(chat.latency_ms, before);
    // The next one is a whole interval after the new connection.
    let due = at(90_002) + super::super::bar::POLL_EVERY;
    assert!(
        chat.tick(due)
            .iter()
            .any(|effect| matches!(effect, Effect::Poll { .. }))
    );
}

#[test]
fn a_reconnect_with_a_thread_open_keeps_what_was_known_of_the_account() {
    // The thread the first message made has no overview yet: the bar's model
    // is still the account's.
    let known: Option<Result<nym_protocol::Overview, String>> = Some(Ok(serde_json::from_value(
        json!({"llm": {"model": "m"}}),
    )
    .expect("an overview")));
    let mut chat = signed_in();
    assert!(chat.thread.is_some());
    chat.account.clone_from(&known);
    run(&mut chat, "/reconnect", at(1));
    chat.linked(proven("http://backend.test", "default", "sam", None), at(2));
    assert!(chat.thread.is_some(), "kept");
    assert_eq!(chat.account, known);
}

#[test]
fn what_waited_for_the_connection_before_is_counted_by_what_it_is() {
    let said = |waiting: &[&str]| {
        let mut chat = signed_in();
        run(&mut chat, "/account switch robin", at(1));
        for line in waiting {
            run(&mut chat, line, at(2));
        }
        chat.linked(proven("http://backend.test", "robin", "robin", None), at(3));
        exchanges(&chat).last().expect("a line").notes.clone()
    };
    assert_eq!(
        said(&["a message"]),
        ["Back in the composer: a queued message, meant for the connection before."]
    );
    assert_eq!(
        said(&["one", "/status", "two", "/tools"]),
        [
            "Back in the composer: 2 queued messages and 2 waiting commands, meant for the \
             connection before."
        ]
    );
    assert_eq!(said(&[]), Vec::<String>::new(), "nothing waited");
}

#[test]
fn a_catalog_asked_for_by_the_connection_before_is_dropped_after_a_move() {
    // L8: the catalog lists what an identity may run, so the old one goes
    // at once and an answer to a fetch the old connection sent is neither
    // taken nor saved under the new one.
    let mut chat = signed_in();
    chat.catalog = catalog("admin");
    assert_eq!(chat.fetch_catalog(), [Effect::FetchCatalog], "out for sam");
    run(&mut chat, "/account switch robin", at(1));
    let effects = chat.linked(proven("http://backend.test", "robin", "robin", None), at(2));
    assert_eq!(chat.catalog, Catalog::default(), "sam's catalog is gone");
    assert!(
        !effects.contains(&Effect::FetchCatalog),
        "robin's fetch waits for sam's to answer: {effects:?}"
    );
    let (effects, _) = chat.catalog_fetched(Ok(entries("admin")), at(3));
    assert_eq!(
        effects,
        [Effect::FetchCatalog],
        "sam's answer dropped, robin's asked"
    );
    assert_eq!(chat.catalog, Catalog::default());
    let (effects, _) = chat.catalog_fetched(Ok(entries("user")), at(4));
    assert_eq!(effects, [Effect::SaveCatalog(entries("user"))]);
    assert_eq!(chat.catalog, catalog("user"));

    // A failed fetch for sam is dropped too: it says nothing of robin's.
    let mut chat = signed_in();
    assert_eq!(chat.fetch_catalog(), [Effect::FetchCatalog]);
    run(&mut chat, "/account switch robin", at(1));
    chat.linked(proven("http://backend.test", "robin", "robin", None), at(2));
    let (effects, _) = chat.catalog_fetched(Err("gone".to_owned()), at(3));
    assert_eq!(effects, [Effect::FetchCatalog]);

    // With no fetch out, the move asks at once.
    let mut chat = signed_in();
    chat.catalog = catalog("admin");
    run(&mut chat, "/account switch robin", at(1));
    let effects = chat.linked(proven("http://backend.test", "robin", "robin", None), at(2));
    assert!(effects.contains(&Effect::FetchCatalog), "{effects:?}");
    assert_eq!(chat.catalog, Catalog::default());
}

#[test]
fn a_first_connection_is_the_launchs_and_sends_what_was_typed() {
    // L9.
    let mut chat = chat();
    chat.waiting("Cannot reach http://backend.test.", false);
    submit(&mut chat, "hello", at(1));
    let effects = run(&mut chat, "/login http://localhost:8000", at(2));
    assert_eq!(
        links(&effects),
        [&Link::Login {
            place: place("http://localhost:8000", "default"),
            token: None,
            first: true,
        }]
    );
    let effects = chat.linked(
        proven(
            "http://localhost:8000",
            "default",
            "sam",
            Some(opened("Kept")),
        ),
        at(3),
    );
    assert_eq!(chat.phase, Phase::Ready);
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.id.as_str()),
        Some(THREAD)
    );
    assert_eq!(
        sends(&effects).len(),
        1,
        "what was typed meanwhile goes out"
    );
    assert!(effects.contains(&Effect::FetchCatalog));
    assert!(!effects.contains(&Effect::NewThread));
    assert_eq!(chat.api_url, "http://localhost:8000");
}

// ----- /logout and /reconnect ------------------------------------------------

#[test]
fn a_logout_disconnects_after_the_write_and_nothing_can_be_sent_until_a_login() {
    // O1, O2, O5.
    let mut chat = signed_in();
    assert!(acts(run(&mut chat, "/logout now", at(1))).is_empty());
    assert_eq!(notice_text(&chat, at(1)), "Usage: /logout");
    let effects = run(&mut chat, "/logout", at(2));
    assert_eq!(acts(effects), [Effect::Logout]);
    assert_eq!(chat.phase, Phase::Ready, "nothing changes before the write");
    chat.signed_out(Ok("Logged out: removed.".to_owned()), at(3));
    assert_eq!(chat.phase, Phase::SignedOut);
    assert_eq!(chat.connection(), LinkState::Disconnected);
    assert_eq!(last(&chat).output, "Logged out: removed.");
    for line in ["hello", "/status"] {
        let effects = submit(&mut chat, line, at(4));
        assert!(acts(effects).is_empty(), "{line}");
        assert_eq!(chat.composer.text(), line, "kept, not promised a send");
        assert_eq!(
            notice_text(&chat, at(4)),
            "Not connected. Run /login or /reconnect."
        );
        chat.composer.load("");
    }
    // `/reconnect` from there is a change like any other.
    let effects = run(&mut chat, "/reconnect", at(5));
    assert_eq!(links(&effects), [&Link::Reconnect { first: false }]);
    chat.linked(proven("http://backend.test", "default", "sam", None), at(6));
    assert_eq!(chat.phase, Phase::Ready);
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.id.as_str()),
        Some(THREAD)
    );
}

#[test]
fn a_logout_that_could_not_write_leaves_the_session_connected() {
    // O3.
    let mut chat = signed_in();
    run(&mut chat, "/logout", at(1));
    chat.signed_out(
        Err("Not logged out, nothing changed: bad file.".to_owned()),
        at(2),
    );
    assert_eq!(chat.phase, Phase::Ready);
    assert_eq!(last(&chat).level, CommandLevel::Error);
}

#[test]
fn an_account_switch_needs_a_user_and_a_connection() {
    // W4.
    let mut chat = signed_in();
    run(&mut chat, "/account switch", at(1));
    assert_eq!(last(&chat).output, "Usage: /account switch <user-id>");
    let effects = run(&mut chat, "/account su robin", at(2));
    assert_eq!(
        links(&effects),
        [&Link::Switch {
            user_id: "robin".to_owned()
        }]
    );
    let mut chat = super::chat();
    chat.stuck("Not signed in.", false, at(0));
    let effects = run(&mut chat, "/account switch robin", at(1));
    assert!(links(&effects).is_empty());
    assert_eq!(
        chat.notes().last().map(Note::text),
        Some("Not connected. Run /login or /reconnect.")
    );
}

// ----- /export, /import, /artifacts --------------------------------------------

#[test]
fn an_export_needs_a_thread_and_runs_one_at_a_time() {
    // E1, E2, E4.
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    run(&mut chat, "/export", at(1));
    assert_eq!(
        last(&chat).output,
        "This thread has no messages yet. Send one first."
    );
    let mut chat = signed_in();
    run(&mut chat, "/export pdf", at(1));
    assert_eq!(
        last(&chat).output,
        "There is no format \"pdf\". Use json, md or jsonl."
    );
    // Standard output is the session's own screen.
    let effects = acts(run(&mut chat, "/export md -o -", at(1)));
    assert!(effects.is_empty(), "{effects:?}");
    assert_eq!(last(&chat).level, CommandLevel::Error);
    assert!(
        last(&chat)
            .output
            .ends_with("Name a file, or run `nym --export thread-1 -o -` in a shell."),
        "{}",
        last(&chat).output
    );
    let effects = acts(run(
        &mut chat,
        "/export md -o '~/my notes.md' --force",
        at(2),
    ));
    let [Effect::Export(request)] = effects.as_slice() else {
        panic!("one export");
    };
    assert_eq!(request.thread_id, THREAD);
    assert_eq!(request.args.output.as_deref(), Some("~/my notes.md"));
    assert!(request.args.force);
    assert_eq!(notice_text(&chat, at(2)), "Running /export...");
    let effects = run(&mut chat, "/export", at(3));
    assert!(acts(effects).is_empty());
    assert_eq!(chat.composer.text(), "/export");
    chat.local_done(Ok(saved("/tmp/x.md")));
    let answer = last(&chat);
    assert_eq!(answer.line, "/export md -o '~/my notes.md' --force");
    assert_eq!(answer.level, CommandLevel::Success);
}

#[test]
fn an_import_claims_a_thread_and_switches_to_it() {
    // I1, I3.
    let mut chat = signed_in();
    run(&mut chat, "/import", at(1));
    assert_eq!(last(&chat).output, "Usage: /import <file>");
    let effects = run(&mut chat, "/import trip.json", at(2));
    assert_eq!(
        acts(effects),
        [Effect::Import {
            path: "trip.json".to_owned(),
            thread_id: "0000abcd".to_owned()
        }]
    );
    let imported = Imported {
        title: "Trip".to_owned(),
        messages: 4,
    };
    let effects = chat.imported(Ok((
        "0000abcd".to_owned(),
        imported,
        "trip.json".to_owned(),
    )));
    assert_eq!(
        effects,
        [Effect::OpenThread {
            thread_id: "0000abcd".to_owned()
        }]
    );
    let mut new = opened("");
    new.thread.id = "0000abcd".to_owned();
    let effects = chat.thread_opened(Ok(new), at(4));
    assert!(effects.contains(&Effect::NewThread));
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.display_title()),
        Some("Trip")
    );
    assert_eq!(
        last(&chat).output,
        "Started thread 0000abcd, \"Trip\". Its title came from trip.json. The 4 messages in it \
         were not copied."
    );
}

#[test]
fn an_artifact_is_named_by_index_name_or_path() {
    // A1, A2.
    let mut chat = signed_in();
    chat.session.artifacts.push(Artifact {
        path: "/workspace/out/report.pdf".to_owned(),
        name: "report.pdf".to_owned(),
        mime_type: "application/pdf".to_owned(),
        size_bytes: Some(2048),
    });
    let effects = run(&mut chat, "/artifacts open 1", at(1));
    assert!(acts(effects).is_empty(), "nothing sent, nothing run");
    let shown = last(&chat).output;
    assert!(shown.starts_with("Artifact details\n"), "{shown}");
    assert!(
        shown.contains("application/pdf") && shown.contains("2 KB"),
        "{shown}"
    );
    run(&mut chat, "/artifacts open nope", at(2));
    assert_eq!(
        last(&chat).output,
        "No artifact matching \"nope\". /artifacts list shows them."
    );
    run(&mut chat, "/artifacts open /workspace/other.txt", at(3));
    assert!(last(&chat).output.contains("other.txt"));
    let effects = run(
        &mut chat,
        "/artifacts get REPORT --output out/ --force",
        at(4),
    );
    assert_eq!(
        acts(effects),
        [Effect::Download(DownloadRequest {
            path: "/workspace/out/report.pdf".to_owned(),
            name: "report.pdf".to_owned(),
            output: Some("out/".to_owned()),
            force: true,
        })]
    );
    chat.local_done(Err("Could not download artifact: 404".to_owned()));
    assert_eq!(last(&chat).level, CommandLevel::Error);
    run(&mut chat, "/artifacts download", at(5));
    assert_eq!(
        last(&chat).output,
        "Usage: /artifacts download <index-or-path> [--output PATH] [--force]"
    );
}

// ----- /doctor ------------------------------------------------------------------

#[test]
fn doctor_terminal_says_what_was_detected_and_asks_nothing() {
    // D1.
    let mut chat = signed_in();
    chat.terminal.term = "xterm-256color".to_owned();
    chat.terminal.program = Some("kitty");
    chat.terminal.columns = 120;
    chat.terminal.rows = 40;
    let effects = run(&mut chat, "/doctor terminal", at(1));
    assert!(acts(effects).is_empty());
    let shown = last(&chat).output;
    for row in [
        "TERM",
        "xterm-256color",
        "kitty",
        "Colors",
        "120 columns, 40 rows",
        "Animation",
    ] {
        assert!(shown.contains(row), "{row}: {shown}");
    }
}

#[test]
fn doctor_terminal_says_how_pastes_arrive_and_the_route_copy_takes() {
    let mut chat = signed_in();
    run(&mut chat, "/doctor terminal", at(1));
    let shown = last(&chat).output;
    assert!(
        shown.contains("marked by the terminal (bracketed paste)"),
        "{shown}"
    );
    assert!(shown.contains("sent, not known to arrive"), "{shown}");
    chat.bursts = nym_core::composer::PasteBursts::new(true);
    chat.terminal.native =
        crate::chat::clipboard_io::Native::detect(nym_term::caps::Platform::Unix, |name| {
            (name == "DISPLAY").then(|| ":0".to_owned())
        });
    run(&mut chat, "/doctor terminal", at(2));
    let shown = last(&chat).output;
    assert!(
        shown.contains("keys faster than typing are one paste"),
        "{shown}"
    );
    assert!(
        shown.contains("xclip or xsel if found, else the terminal: sent, not known to arrive"),
        "{shown}"
    );
    for (name, value, why) in [
        ("NYM_CLIPBOARD", "terminal", "NYM_CLIPBOARD=terminal"),
        (
            "STY",
            "1234.pts-0.host",
            "GNU screen may be attached from another machine",
        ),
    ] {
        chat.terminal.native =
            crate::chat::clipboard_io::Native::detect(nym_term::caps::Platform::Unix, |asked| {
                match asked {
                    "DISPLAY" => Some(":0".to_owned()),
                    _ if asked == name => Some(value.to_owned()),
                    _ => None,
                }
            });
        run(&mut chat, "/doctor terminal", at(3));
        let shown = last(&chat).output;
        assert!(
            shown.contains(&format!(
                "sent, not known to arrive; no clipboard program: {why}"
            )),
            "{shown}"
        );
    }
}

#[test]
fn doctor_api_times_health_and_never_shows_the_token() {
    // D2, D3.
    let mut chat = signed_in();
    let effects = run(&mut chat, "/doctor api", at(1));
    assert_eq!(acts(effects), [Effect::Health]);
    let health = Health {
        status: "ok".to_owned(),
        version: Some("0.2.0".to_owned()),
        configured: true,
    };
    chat.health_checked(Ok((health, 42)));
    let shown = last(&chat).output;
    for row in [
        "http://backend.test",
        "0.2.0",
        "42 ms",
        "sam (sam name)",
        "Acting as",
        "default",
    ] {
        assert!(shown.contains(row), "{row}: {shown}");
    }
    run(&mut chat, "/doctor api", at(2));
    chat.health_checked(Err(("connection refused".to_owned(), Backend::Silent)));
    assert_eq!(last(&chat).level, CommandLevel::Error);
    assert!(last(&chat).output.contains("failed: connection refused"));
    // Not connected: said, nothing asked.
    let mut chat = super::chat();
    chat.stuck("Not signed in.", false, at(0));
    let effects = run(&mut chat, "/doctor api", at(1));
    assert!(acts(effects).is_empty());
    let note = chat.notes().last().map(Note::text).unwrap_or_default();
    assert!(
        note.contains("http://backend.test") && note.contains("not connected"),
        "{note}"
    );
}

#[test]
fn what_waited_stays_while_the_token_step_is_open_and_goes_on_after_it() {
    // L2, L4: nothing is sent past the question.
    let mut chat = signed_in();
    run(&mut chat, "/login http://localhost:8000", at(1));
    submit(&mut chat, "hello", at(2));
    let asked = LinkOutcome::AskToken {
        place: place("http://localhost:8000", "default"),
        refused: None,
    };
    assert_eq!(chat.linked(asked, at(3)), []);
    assert!(chat.context().secret);
    let effects = escape(&mut chat, at(4));
    assert_eq!(sends(&effects).len(), 1, "closed: the message goes");
    assert_eq!(last(&chat).output, "Login cancelled.");
    // Answered with a token instead: it waits for that change too.
    let mut chat = signed_in();
    run(&mut chat, "/login http://localhost:8000", at(1));
    submit(&mut chat, "hello", at(2));
    let asked = LinkOutcome::AskToken {
        place: place("http://localhost:8000", "default"),
        refused: None,
    };
    chat.linked(asked, at(3));
    let effects = enter_token(&mut chat, TOKEN, at(4));
    assert!(sends(&effects).is_empty());
    assert_eq!(links(&effects).len(), 1);
}

#[test]
fn a_message_typed_while_the_connection_moves_comes_back_and_is_never_sent_as_the_new_identity() {
    // W1, W3 for a message, as for a command: it was meant for the
    // connection before.
    let mut chat = signed_in();
    run(&mut chat, "/account switch robin", at(1));
    assert!(sends(&submit(&mut chat, "hello", at(2))).is_empty());
    let effects = chat.linked(proven("http://backend.test", "robin", "robin", None), at(3));
    assert!(sends(&effects).is_empty(), "{effects:?}");
    assert_eq!(chat.composer.text(), "hello");
    assert_eq!(chat.steering.count(), 0);
}

#[test]
fn what_waited_stays_while_the_token_step_is_open_whatever_answers_meanwhile() {
    // L2, L4: a stop asked for a thread since left answers while the step
    // is open; the message typed for the login still waits for it.
    let mut chat = signed_in();
    chat.catalog = catalog("admin");
    submit(&mut chat, "long work", at(1));
    chat.turn(TurnUpdate::Sent, at(2));
    let ticket = stop_of(&chat.key(Key::ctrl('c'), at(3)));
    run(&mut chat, "/thread switch thread-2", at(4));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(5),
    );
    chat.thread_opened(Ok(opened_thread("thread-2", "")), at(6));
    assert_eq!(
        links(&run(&mut chat, "/login http://localhost:8000", at(7))).len(),
        1
    );
    submit(&mut chat, "hello", at(8));
    let asked = LinkOutcome::AskToken {
        place: place("http://localhost:8000", "default"),
        refused: None,
    };
    assert_eq!(chat.linked(asked, at(9)), []);
    let stopped = StopOutcome {
        status: StopStatus::Stopping,
        ..StopOutcome::default()
    };
    let effects = chat.stopped(ticket, Ok(stopped), at(10));
    assert!(sends(&effects).is_empty(), "{effects:?}");
    let effects = escape(&mut chat, at(11));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1, "closed: it goes");
    assert_eq!(
        (sent[0].message.as_str(), sent[0].thread_id.as_str()),
        ("hello", "thread-2")
    );
}
