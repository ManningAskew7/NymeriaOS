//! What the session says of its connection (SB23, SB38, CN19, CN20), and
//! `/help` without one (OC03).

use nym_core::state::CommandLevel;
use nym_protocol::Health;

use super::commands::{answer, catalog, exchanges, executes, run, said as result};
use super::*;
use crate::config::{Origin, Source};
use crate::connect::Backend;
use crate::login::Place;

const REASON: &str = "Cannot reach http://backend.test.";

fn health(status: &str) -> Health {
    Health {
        status: status.to_owned(),
        version: Some("0.2.0".to_owned()),
        configured: true,
    }
}

/// `/doctor api`, answered.
fn doctor(chat: &mut Chat, result: Result<Health, Backend>) {
    let effects = run(chat, "/doctor api", at(1));
    assert_eq!(acts(effects), [Effect::Health]);
    chat.health_checked(
        result
            .map(|health| (health, 42))
            .map_err(|backend| ("HTTP 502: Bad Gateway".to_owned(), backend)),
    );
}

fn texts(chat: &Chat) -> Vec<&str> {
    chat.notes().iter().map(Note::text).collect()
}

/// The last thing said, wherever it went.
fn shown(chat: &Chat) -> String {
    let answered = exchanges(chat)
        .last()
        .map(|exchange| exchange.output.clone());
    answered
        .or_else(|| chat.notes().last().map(|note| note.text().to_owned()))
        .unwrap_or_default()
}

// ----- the bar ----------------------------------------------------------------

#[test]
fn waiting_for_the_backend_is_a_warning_until_it_is_there() {
    // SB38.
    let mut chat = chat();
    let level = |chat: &Chat| chat.notice(at(1)).map(|notice| notice.level);
    assert_eq!(level(&chat), Some(NoticeLevel::Info), "connecting is not");
    chat.waiting(REASON, false);
    assert_eq!(level(&chat), Some(NoticeLevel::Warning));
    chat.connected(connection(None), at(2));
    assert_eq!(level(&chat), None);
}

#[test]
fn a_launch_reads_api_error_when_the_backend_answers_and_disconnected_when_nothing_does() {
    // SB23, before the connection.
    let mut waiting = chat();
    waiting.waiting(REASON, false);
    assert_eq!(waiting.connection(), LinkState::Disconnected);
    waiting.waiting("The backend is not ready yet.", true);
    assert_eq!(waiting.connection(), LinkState::Error);
    waiting.waiting(REASON, false);
    assert_eq!(waiting.connection(), LinkState::Disconnected, "gone again");
    waiting.waiting("The backend is not ready yet.", true);
    waiting.connected(connection(None), at(2));
    assert!(matches!(waiting.connection(), LinkState::Ok { .. }));

    let mut stuck = chat();
    stuck.stuck("It answered, but not as a Nymeria backend.", true, at(1));
    assert_eq!(stuck.connection(), LinkState::Error);
    let mut refused = chat();
    refused.stuck("The token was refused.", false, at(1));
    assert_eq!(refused.connection(), LinkState::Disconnected);
}

#[test]
fn a_health_check_answered_with_a_failure_reads_api_error_until_something_answers_well() {
    // SB23, once connected: `/doctor api` is the health check there.
    let ok = |chat: &Chat| matches!(chat.connection(), LinkState::Ok { .. });
    let failed = || {
        let mut chat = ready();
        doctor(&mut chat, Err(Backend::Failing));
        assert_eq!(chat.connection(), LinkState::Error);
        chat
    };
    let mut chat = ready();
    doctor(&mut chat, Ok(health("degraded")));
    assert_eq!(
        chat.connection(),
        LinkState::Error,
        "a status that is not ok"
    );
    doctor(&mut chat, Ok(health("ok")));
    assert!(ok(&chat), "a good check");

    let mut chat = failed();
    chat.feed(FeedItem::Down(None), at(2));
    assert_eq!(chat.connection(), LinkState::Error, "it still answers");
    assert!(chat.feed(FeedItem::Up, at(3)).is_some(), "news: a repaint");
    assert!(ok(&chat), "the feed is back");

    let mut chat = failed();
    run(&mut chat, "/title x", at(2));
    answer(&mut chat, &result("Renamed."), at(3));
    assert!(ok(&chat), "a command was answered");

    let mut chat = failed();
    submit(&mut chat, "hello", at(2));
    chat.turn(TurnUpdate::Sent, at(3));
    assert!(ok(&chat), "a message was taken");

    let mut chat = failed();
    run(&mut chat, "/reconnect", at(2));
    let linked = Linked {
        place: Place {
            api_url: "http://backend.test".to_owned(),
            user_id: "default".to_owned(),
        },
        connected: connection(None),
        said: Vec::new(),
    };
    chat.linked(LinkOutcome::Linked(Box::new(linked)), at(3));
    assert!(ok(&chat), "a connection was proven");

    // Nothing answered: the feed says whether the session is connected.
    let mut chat = ready();
    chat.feed(FeedItem::Down(None), at(2));
    doctor(&mut chat, Err(Backend::Silent));
    assert_eq!(chat.connection(), LinkState::Disconnected);
}

#[test]
fn a_lost_feed_reads_as_what_its_reconnect_finds() {
    // SB23, where only the feed is lost.
    let mut chat = ready();
    chat.feed(FeedItem::Up, at(1));
    assert!(chat.feed(FeedItem::Down(None), at(2)).is_some());
    assert_eq!(
        chat.connection(),
        LinkState::Disconnected,
        "nothing is known yet"
    );
    assert!(
        chat.feed(FeedItem::Down(Some(Backend::Failing)), at(3))
            .is_some(),
        "news: a repaint"
    );
    assert_eq!(chat.connection(), LinkState::Error);
    assert_eq!(
        chat.feed(FeedItem::Down(Some(Backend::Failing)), at(4)),
        None,
        "the same again is not"
    );
    // The proxy is gone too.
    assert!(
        chat.feed(FeedItem::Down(Some(Backend::Silent)), at(5))
            .is_some()
    );
    assert_eq!(chat.connection(), LinkState::Disconnected);
    chat.feed(FeedItem::Down(Some(Backend::Failing)), at(6));
    // A refused token is no failure of the backend's (D191).
    chat.feed(FeedItem::Down(Some(Backend::Fine)), at(7));
    assert_eq!(chat.connection(), LinkState::Disconnected);
    chat.feed(FeedItem::Down(Some(Backend::Failing)), at(8));
    assert!(chat.feed(FeedItem::Up, at(9)).is_some());
    assert!(matches!(chat.connection(), LinkState::Ok { .. }));
}

// ----- what is said while it waits ----------------------------------------------

#[test]
fn a_reason_repeated_at_every_retry_is_said_once_whatever_was_said_since() {
    let mut chat = chat();
    assert!(chat.waiting(REASON, false));
    chat.nearby("http://127.0.0.1:8010");
    submit(&mut chat, "help", at(1));
    for _ in 0..3 {
        assert!(!chat.waiting(REASON, false), "nothing to paint");
    }
    let said = texts(&chat);
    assert_eq!(said.len(), 3, "{said:?}");
    assert_eq!(
        said[..2],
        [
            "Cannot reach http://backend.test. Trying again; you can type meanwhile.",
            "A backend answers at http://127.0.0.1:8010. If that is the one you meant, /login \
             http://127.0.0.1:8010 connects to it."
        ]
    );
    // Another reason is news.
    assert!(chat.waiting("It is not ready yet.", true));
    assert_eq!(texts(&chat).len(), 4);
    // Cleared from the screen, the reason is said again, once.
    run(&mut chat, "/cls", at(2));
    chat.forget_notes();
    assert_eq!(
        [(); 3].map(|()| chat.waiting("It is not ready yet.", true)),
        [true, false, false]
    );
    assert_eq!(
        texts(&chat),
        ["It is not ready yet. Trying again; you can type meanwhile."]
    );
}

// ----- /doctor api (CN19) -------------------------------------------------------

#[test]
fn doctor_api_names_where_the_address_and_the_token_came_from() {
    let file = |var| Source::EnvFile {
        var,
        path: "/srv/nymeria/.env".into(),
    };
    let row = |shown: &str, label: &str| {
        let line = shown
            .lines()
            .find(|line| line.trim_start().starts_with(label));
        line.unwrap_or_else(|| panic!("no {label} in\n{shown}"))
            .trim_start()
            .trim_start_matches(label)
            .trim()
            .to_owned()
    };
    for (address, token, address_row, token_row) in [
        (
            Source::Flag("--api-url"),
            Some(Source::Flag("--api-key")),
            "--api-url",
            "--api-key",
        ),
        (
            Source::Env("NYMERIA_API_URL"),
            Some(Source::Env("NYMERIA_SERVICE_TOKEN")),
            "NYMERIA_API_URL",
            "NYMERIA_SERVICE_TOKEN",
        ),
        (
            Source::Port(Box::new(file("API_PORT"))),
            Some(file("NYMERIA_API_KEY")),
            "API_PORT in /srv/nymeria/.env",
            "NYMERIA_API_KEY in /srv/nymeria/.env",
        ),
        (
            Source::Saved,
            Some(Source::Saved),
            "the saved login",
            "the saved login",
        ),
        (Source::Login, Some(Source::Login), "/login", "/login"),
        (
            Source::Default,
            Some(Source::Install),
            "the default",
            "this install's sign-in",
        ),
    ] {
        let mut chat = chat();
        let origin = Origin { address, token };
        chat.connected(
            Connected {
                origin,
                ..connection(None)
            },
            at(0),
        );
        for result in [Ok(health("ok")), Err(Backend::Silent)] {
            doctor(&mut chat, result);
            let shown = shown(&chat);
            assert_eq!(row(&shown, "Address from"), address_row);
            assert_eq!(row(&shown, "Token from"), token_row);
        }
    }

    // Not connected it says so too: that is when it is asked for.
    let mut chat = chat();
    chat.origin.address = file("NYMERIA_API_URL");
    chat.stuck("Not signed in.", false, at(0));
    run(&mut chat, "/doctor api", at(1));
    let said = shown(&chat);
    assert_eq!(
        row(&said, "Address from"),
        "NYMERIA_API_URL in /srv/nymeria/.env"
    );
    assert_eq!(row(&said, "Token from"), "(no token)");
    assert_eq!(row(&said, "Connection"), "not connected");
}

#[test]
fn an_address_is_shown_without_what_may_be_a_secret_in_it() {
    // This client refuses such an address, so nothing is sent; it is still
    // named on the screen, and `/doctor` is what gets pasted into a report.
    for (set, shown_as) in [
        (
            "http://sam:pw_secret@backend.test/x",
            "http://backend.test/x",
        ),
        (
            "https://pw_secret@backend.test:8000/",
            "https://backend.test:8000",
        ),
        (
            "http://backend.test/x/?token=pw_secret",
            "http://backend.test/x",
        ),
        ("http://backend.test/#pw_secret", "http://backend.test"),
        // No URL at all: the port is not a number.
        ("http://sam:pw_secret/1@backend.test", "backend.test"),
        ("backend.test:x/?token=pw_secret", "backend.test:x"),
    ] {
        let mut chat = chat_at(set);
        let clean = |what: &str, text: &str| {
            assert!(
                text.contains(shown_as) && !text.contains("pw_secret"),
                "{what}: {text}"
            );
        };
        let bar = chat.notice(at(0)).map(|notice| notice.text);
        clean("the bar", &bar.unwrap_or_default());
        chat.stuck("Cannot use the backend address.", false, at(0));
        run(&mut chat, "/doctor api", at(1));
        clean("/doctor api", &shown(&chat));
        run(&mut chat, "/login", at(2));
        clean("the address step", &format!("{:?}", chat.form_view()));
    }
}

/// What needs the backend says whether waiting for it helps: the launch goes
/// on trying in the first two states, and nothing does in the others.
#[test]
fn a_command_that_needs_the_backend_says_whether_the_client_is_still_trying() {
    const TRYING: &str = "Not connected yet; still trying.";
    type Enter = fn(&mut Chat);
    let states: [(&str, &str, Enter); 4] = [
        ("connecting", TRYING, |_| {}),
        ("waiting", TRYING, |chat| {
            chat.waiting(REASON, false);
        }),
        ("stuck", NOT_CONNECTED, |chat| {
            chat.stuck("Cannot use the backend address.", false, at(0));
        }),
        ("signed out", NOT_CONNECTED, |chat| {
            chat.phase = Phase::SignedOut;
        }),
    ];
    for (state, said, enter) in states {
        for line in ["/account switch robin", "/import trip.json"] {
            let mut chat = chat();
            enter(&mut chat);
            let effects = run(&mut chat, line, at(1));
            assert!(
                !effects
                    .iter()
                    .any(|effect| matches!(effect, Effect::Link(_) | Effect::Import { .. })),
                "{state}: {effects:?}"
            );
            assert_eq!(shown(&chat), said, "{line} while {state}");
        }
    }
}

#[test]
fn doctor_api_follows_a_login_and_a_logout() {
    let mut chat = ready();
    chat.origin = Origin {
        address: Source::Flag("--api-url"),
        token: Some(Source::Flag("--api-key")),
    };
    run(&mut chat, "/login http://other.test", at(1));
    // The token step: answered, then proven.
    submit(&mut chat, "nym_typed", at(2));
    let origin = Origin {
        address: Source::Login,
        token: Some(Source::Login),
    };
    let linked = Linked {
        place: Place {
            api_url: "http://other.test".to_owned(),
            user_id: "default".to_owned(),
        },
        connected: Connected {
            origin,
            ..connection(None)
        },
        said: Vec::new(),
    };
    chat.linked(LinkOutcome::Linked(Box::new(linked)), at(3));
    doctor(&mut chat, Ok(health("ok")));
    assert_eq!(
        shown(&chat).matches(" /login").count(),
        2,
        "{}",
        shown(&chat)
    );
    run(&mut chat, "/logout", at(4));
    chat.signed_out(Ok("Logged out.".to_owned()), at(5));
    run(&mut chat, "/doctor api", at(6));
    let said = shown(&chat);
    assert!(
        said.contains("(no token)") && said.contains("not connected"),
        "{said}"
    );
}

// ----- /help (OC03) -------------------------------------------------------------

/// Sessions with no connection: the first attempt still out, waiting,
/// stuck, and signed out.
fn unconnected() -> [Chat; 4] {
    let connecting = chat();
    assert_eq!(connecting.phase, Phase::Connecting);
    let mut waiting = chat();
    waiting.waiting(REASON, false);
    let mut stuck = chat();
    stuck.stuck("Not signed in.", false, at(0));
    let mut signed_out = ready();
    run(&mut signed_out, "/logout", at(0));
    signed_out.signed_out(Ok("Logged out.".to_owned()), at(0));
    [connecting, waiting, stuck, signed_out]
}

#[test]
fn help_without_a_connection_lists_the_commands_of_the_catalog_at_hand() {
    for mut chat in unconnected() {
        chat.catalog = catalog("admin");
        let phase = chat.phase;
        let effects = run(&mut chat, "/help", at(1));
        assert!(executes(&effects).is_empty(), "{phase:?}");
        assert_eq!(
            chat.commands_waiting(),
            0,
            "{phase:?}: answered, not queued"
        );
        assert_eq!(chat.composer.text(), "", "{phase:?}");
        let listing = shown(&chat);
        // The server's roots with this client's own among them.
        let thread = listing
            .lines()
            .find(|line| line.starts_with("**Thread:**"))
            .unwrap_or_else(|| panic!("{phase:?}: {listing}"));
        for root in ["`/thread`", "`/compact`", "`/copy`", "`/undo`"] {
            assert!(thread.contains(root), "{phase:?}: {root} in {thread}");
        }
        assert!(
            listing.ends_with(
                "Not connected: this is the list kept from the last connection, so it may be out \
                 of date."
            ),
            "{phase:?}: {listing}"
        );
    }
}

#[test]
fn help_without_a_connection_or_a_catalog_shows_the_keys() {
    for mut chat in unconnected() {
        let phase = chat.phase;
        run(&mut chat, "/help", at(1));
        assert_eq!(chat.commands_waiting(), 0, "{phase:?}");
        let note = chat
            .session
            .transcript
            .iter()
            .rev()
            .find_map(|entry| match entry {
                Entry::Notice(notice) => Some(notice.text.clone()),
                _ => None,
            });
        let said = note.unwrap_or_else(|| shown(&chat));
        assert!(
            said.contains("| Ctrl+D | Leaves, on an empty draft |"),
            "{phase:?}: {said}"
        );
    }
}

#[test]
fn an_answer_before_the_connection_keeps_its_level() {
    // Printed above the welcome as a command's output, not as a line of
    // text: `screen.rs` draws it.
    let [_, _, mut stuck, _] = unconnected();
    run(&mut stuck, "/doctor api", at(1));
    assert!(matches!(
        stuck.notes().last(),
        Some(Note::Answer { level: CommandLevel::Warning, output }) if output.starts_with("Backend")
    ));
}

#[test]
fn doctor_api_gives_an_address_and_a_file_with_a_line_break_one_line_each() {
    // Neither can be read as a URL, which would drop the break.
    let mut chat = chat_at("backend.test:x/a\nStatus ok");
    chat.origin.address = Source::EnvFile {
        var: "NYMERIA_API_URL",
        path: "/srv/a\nStatus ok/.env".into(),
    };
    chat.stuck("Cannot use the backend address.", false, at(0));
    run(&mut chat, "/doctor api", at(1));
    let shown = shown(&chat);
    assert!(
        shown.contains("backend.test:x/a Status ok\n")
            && shown.contains("NYMERIA_API_URL in /srv/a Status ok/.env\n"),
        "{shown}"
    );
}
