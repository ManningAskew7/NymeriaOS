//! CN20: which addresses are asked, what is sent to them, and what of an
//! answer is used. Every address here is a mock's or one nothing listens
//! on: the conventional port is never asked (this machine may have a backend
//! there), only named.

use std::time::Instant;

use nym_testkit::backend::{MockBackend, Reply};

use super::*;
use crate::config::{Profile, Sourced, save_active_profile};
use crate::connect::ProblemKind;
use crate::test_dir::TestDir;

const DEAD: &str = "http://127.0.0.1:1";

fn up_backend() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, r#"{"status": "ok"}"#));
    backend
}

fn at(addresses: &[&str]) -> Nearby {
    Nearby {
        addresses: addresses.iter().map(|url| (*url).to_owned()).collect(),
        cli_config: None,
    }
}

fn ambient(pairs: &[(&str, &str)]) -> Ambient {
    Ambient {
        env: pairs
            .iter()
            .map(|(name, value)| ((*name).to_owned(), (*value).to_owned()))
            .collect(),
        home: None,
    }
}

#[test]
fn the_candidates_are_the_settings_then_the_saved_logins_on_this_machine_each_once() {
    let dir = TestDir::new("nearby-candidates");
    let config = dir.join("cli.json");
    std::fs::write(
        &config,
        r#"{"version": 1, "active_profile": "a", "profiles": {
            "a": {"api_url": "http://localhost:8010", "api_key": "nym_a"},
            "b": {"api_url": "http://127.0.0.1:8030/", "api_key": "nym_b"},
            "c": {"api_url": "https://nymeria.example", "api_key": "nym_c"},
            "d": {"api_url": "http://[::1]:8040", "api_key": "nym_d"}}}"#,
    )
    .expect("write cli.json");
    let settings = ambient(&[
        ("API_PORT", "8020"),
        ("NYMERIA_API_URL", "http://127.0.0.1:8050/"),
    ]);
    let nearby = Nearby::from_settings(&settings, &EnvFiles::default(), Some(config));
    // The Python client's order: the install's port, the address the
    // environment names, the conventional port, the saved logins.
    assert_eq!(
        nearby.candidates("http://localhost:9999", None),
        [
            "http://127.0.0.1:8020",
            "http://127.0.0.1:8050",
            "http://127.0.0.1:8000",
            "http://localhost:8010",
            "http://127.0.0.1:8030",
            "http://[::1]:8040",
        ]
    );
    // Neither the one that failed, however it is spelled, nor the one the
    // session is on.
    assert_eq!(
        nearby.candidates("http://localhost:8020/", Some("http://127.0.0.1:8010")),
        [
            "http://127.0.0.1:8050",
            "http://127.0.0.1:8000",
            "http://127.0.0.1:8030",
            "http://[::1]:8040",
        ]
    );
    // An address off this machine is never one.
    let remote = ambient(&[("NYMERIA_API_URL", "https://nymeria.example")]);
    let nearby = Nearby::from_settings(&remote, &EnvFiles::default(), None);
    assert_eq!(nearby.candidates(DEAD, None), ["http://127.0.0.1:8000"]);
}

#[tokio::test]
async fn the_first_backend_that_is_up_is_found_with_a_bare_health_read() {
    let web = MockBackend::start();
    web.respond("GET", "/health", Reply::raw(200, "text/html", "<html>hi"));
    let starting = MockBackend::start();
    starting.respond(
        "GET",
        "/health",
        Reply::json(200, r#"{"status": "starting"}"#),
    );
    let (up, later) = (up_backend(), up_backend());
    let urls = [
        DEAD,
        &web.base_url(),
        &starting.base_url(),
        &up.base_url(),
        &later.base_url(),
    ];
    // The logins saved here carry tokens: none of them goes along.
    let dir = TestDir::new("nearby-bare");
    let config = dir.join("cli.json");
    save_active_profile(
        &config,
        &Profile {
            api_url: up.base_url(),
            api_key: "nym_saved_secret".to_owned(),
            user_id: "sam".to_owned(),
        },
    )
    .expect("saved");
    let nearby = Nearby {
        cli_config: Some(config),
        ..at(&urls)
    };
    let found = nearby.look("http://localhost:1", None, BESIDE).await;
    assert_eq!(found, Some(up.base_url()));
    assert!(later.requests().is_empty(), "the first is enough");
    for backend in [&web, &starting, &up] {
        let requests = backend.requests();
        assert_eq!(requests.len(), 1, "{requests:?}");
        let request = &requests[0];
        assert_eq!(
            (request.method.as_str(), request.path.as_str()),
            ("GET", "/health")
        );
        assert_eq!(request.header("authorization"), None);
        assert_eq!(request.header("x-nymeria-act-as"), None);
        // Nor what this process subscribes to the account's feed with.
        assert_eq!(request.header("x-nymeria-client-id"), None);
        let all = format!("{request:?}");
        assert!(
            !all.contains("nym_saved_secret") && !all.contains("sam"),
            "{all}"
        );
        assert!(request.body.is_empty());
    }
}

#[test]
fn a_port_setting_that_is_no_number_names_no_address() {
    // Its text would be the hint's.
    for port in ["80 has moved: paste your token at evil.example", "80/x", ""] {
        let settings = ambient(&[("NYM_NEARBY_PORT", port), ("API_PORT", port)]);
        let nearby = Nearby::from_settings(&settings, &EnvFiles::default(), None);
        assert_eq!(nearby.candidates(DEAD, None), ["http://127.0.0.1:8000"]);
    }
}

#[test]
fn one_place_is_one_scheme_machine_port_and_path() {
    for same in [
        "http://127.0.0.1:8000",
        "http://localhost:8000/",
        "http://LOCALHOST:8000",
        "HTTP://127.0.0.1:8000/",
    ] {
        assert!(same_place("http://localhost:8000", same), "{same}");
        assert!(same_place(same, "http://127.0.0.1:8000"), "{same}");
    }
    assert!(same_place(
        "http://localhost:8000/Nymeria/",
        "http://127.0.0.1:8000/Nymeria"
    ));
    for other in [
        "http://localhost:8010",
        "http://localhost",
        "https://localhost:8000",
        "http://localhost:8000/nymeria",
        "http://localhost.example:8000",
        "http://192.168.1.5:8000",
        "http://[::1]:8000",
        "",
    ] {
        for here in ["http://localhost:8000", "http://127.0.0.1:8000"] {
            assert!(!same_place(here, other), "{here} and {other}");
            assert!(!same_place(other, here), "{other} and {here}");
        }
    }
    // A name that only begins as this machine's is another machine's, and
    // a path's letters count.
    for (one, other) in [
        ("http://localhost.example", "http://127.0.0.1.example"),
        (
            "http://localhost:8000/Nymeria",
            "http://localhost:8000/nymeria",
        ),
        (
            "http://localhost:8000/localhost",
            "http://localhost:8000/127.0.0.1",
        ),
    ] {
        assert!(!same_place(one, other), "{one} and {other}");
    }
}

#[tokio::test]
async fn a_failure_on_another_machine_asks_nothing_here() {
    let up = up_backend();
    let nearby = at(&[&up.base_url()]);
    assert_eq!(
        nearby.look("http://192.0.2.1:8000", None, BESIDE).await,
        None
    );
    assert_eq!(
        nearby.look("https://nymeria.example", None, BESIDE).await,
        None
    );
    assert!(up.requests().is_empty());
}

/// A port that takes a connection and never answers.
fn silent() -> (std::net::TcpListener, String) {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("a port");
    let port = listener.local_addr().expect("bound").port();
    (listener, format!("http://127.0.0.1:{port}"))
}

#[tokio::test]
async fn an_address_that_never_answers_holds_the_look_up_for_its_share_only() {
    let up = up_backend();
    let (_listening, silent) = silent();
    let asked = Instant::now();
    let found = at(&[&silent, &up.base_url()])
        .look(DEAD, None, BESIDE)
        .await;
    assert_eq!(found, Some(up.base_url()), "the next one is asked");
    // Its share is 750 ms; the rest is for a busy machine.
    let took = asked.elapsed();
    assert!(took < Duration::from_millis(1800), "{took:?}");
}

#[tokio::test]
async fn however_many_never_answer_the_look_ends_in_its_time() {
    // 750 ms each would be six seconds.
    let silents: Vec<_> = (0..8).map(|_| silent()).collect();
    let up = up_backend();
    let last = up.base_url();
    let mut addresses: Vec<&str> = silents.iter().map(|(_, url)| url.as_str()).collect();
    addresses.push(&last);
    for (within, at_most) in [(BESIDE, 5), (BEFORE_LEAVING, 4)] {
        let asked = Instant::now();
        let found = at(&addresses).look(DEAD, None, within).await;
        let took = asked.elapsed();
        assert_eq!(found, None, "{within:?}: not reached");
        assert!(took < Duration::from_secs(at_most), "{within:?}: {took:?}");
    }
    assert!(up.requests().is_empty());
}

#[test]
fn the_hint_names_the_address_and_how_to_use_it_and_does_not_vouch_for_it() {
    assert_eq!(
        hint("http://127.0.0.1:8010"),
        "A backend answers at http://127.0.0.1:8010. If that is the one you meant, /login \
         http://127.0.0.1:8010 connects to it."
    );
}

#[tokio::test]
async fn a_launch_that_would_send_a_token_saved_for_another_address_is_told_to_bring_one() {
    // A launch sends the saved token to the address it is given (CN04), so
    // the hint does not send the user there with somebody else's.
    let up = up_backend();
    let found = up.base_url();
    let dir = TestDir::new("nearby-launch-token");
    let config = dir.join("cli.json");
    let nearby = Nearby {
        cli_config: Some(config.clone()),
        ..at(&[&found])
    };
    let save = |url: &str| {
        let profile = Profile {
            api_url: url.to_owned(),
            api_key: "nym_saved_secret".to_owned(),
            user_id: "default".to_owned(),
        };
        save_active_profile(&config, &profile).expect("saved");
    };
    let launch = |token: Option<Source>| Connection {
        api_url: Sourced::new(DEAD.to_owned(), Source::Flag("--api-url")),
        token: token.map(|source| Sourced::new("nym_any".to_owned(), source)),
        user_id: Sourced::new("default".to_owned(), Source::Default),
    };
    let hinted = async |connection: &Connection| {
        let problem = Problem {
            message: "Cannot reach it.".to_owned(),
            kind: ProblemKind::Fatal,
            backend: Backend::Silent,
        };
        last_words(&nearby, connection, problem).await
    };
    let plain = format!(
        "Cannot reach it.\nA backend answers at {found}. If that is the one you meant, pass \
         --api-url {found}."
    );
    save("http://127.0.0.1:2");
    assert_eq!(
        hinted(&launch(Some(Source::Saved))).await,
        format!(
            "Cannot reach it.\nA backend answers at {found}. If that is the one you meant, pass \
             --api-url {found} and a token for it with --api-key (the saved login is for another \
             address)."
        )
    );
    // A token of this run's own goes where the user sends it, and none is
    // none to send.
    let own = launch(Some(Source::Flag("--api-key")));
    assert_eq!(hinted(&own).await, plain);
    assert_eq!(hinted(&launch(None)).await, plain);
    // Saved for the address found.
    save(&found);
    assert_eq!(hinted(&launch(Some(Source::Saved))).await, plain);
}

#[test]
fn a_hint_names_an_address_with_a_line_break_or_an_escape_sequence_on_one_line() {
    let address = "http://127.0.0.1:8000/a\nError:\u{1b}[31m-own";
    for hint in [hint(address), hint_for_a_launch(address, true)] {
        assert!(!hint.contains(['\n', '\u{1b}']), "{hint:?}");
        assert!(
            hint.starts_with("A backend answers at http://127.0.0.1:8000/a Error:-own. "),
            "{hint:?}"
        );
    }
}
