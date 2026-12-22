//! CN20: which addresses are asked, what is sent to them, and what of an
//! answer is used. Every address here is a mock's or one nothing listens
//! on: the conventional port is never asked (this machine may have a backend
//! there), only named.

use std::time::Instant;

use nym_testkit::backend::{MockBackend, Reply};

use super::*;
use crate::config::{Profile, save_active_profile};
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
        let all = format!("{request:?}");
        assert!(
            !all.contains("nym_saved_secret") && !all.contains("sam"),
            "{all}"
        );
        assert!(request.body.is_empty());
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

#[tokio::test]
async fn an_address_that_never_answers_does_not_hold_the_look_up() {
    let silent = MockBackend::start();
    let much_later = Duration::from_secs(60);
    silent.respond(
        "GET",
        "/health",
        Reply::json(200, r#"{"status": "ok"}"#).delay(much_later),
    );
    let up = up_backend();
    let asked = Instant::now();
    let found = at(&[&silent.base_url(), &up.base_url()])
        .look(DEAD, None, BESIDE)
        .await;
    assert_eq!(found, Some(up.base_url()), "the next one is asked");
    assert!(asked.elapsed() < much_later);
}

#[test]
fn the_hint_names_the_address_and_how_to_use_it_and_does_not_vouch_for_it() {
    assert_eq!(
        hint("http://127.0.0.1:8010"),
        "A backend answers at http://127.0.0.1:8010. If that is the one you meant, /login \
         http://127.0.0.1:8010 connects to it."
    );
}
