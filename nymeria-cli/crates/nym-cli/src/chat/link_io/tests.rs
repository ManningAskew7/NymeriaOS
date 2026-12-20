//! The connection commands' work against the mock backend and a scratch
//! `cli.json` (behaviors L2, L5 to L7, O1, O3, O4, R1, R2, W1, W2): nothing
//! is saved before a connection is proven, and the token is kept only in
//! the saved login.

use clap::Parser as _;
use nym_testkit::backend::{MockBackend, Reply};

use super::*;

const HEALTH: &str = r#"{"status": "ok", "version": "0.2.0-beta.8"}"#;
const ME: &str = r#"{"id": "sam", "display_name": "Sam", "role": "admin"}"#;
const TOKEN: &str = "nym_typed_secret";
/// Lists no token matching: the exchange is skipped with a warning, which
/// is all these tests need of it (its own tests are `login.rs`'s).
const NO_TOKENS: &str = "[]";

struct Scratch(PathBuf);

impl Scratch {
    fn new(label: &str) -> Self {
        static NEXT: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
        let unique = NEXT.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let path =
            std::env::temp_dir().join(format!("nym-link-{label}-{}-{unique}", std::process::id()));
        let _ = std::fs::remove_dir_all(&path);
        std::fs::create_dir_all(&path).expect("scratch directory");
        Self(path)
    }

    fn config(&self) -> PathBuf {
        self.0.join("cli.json")
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn backend() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, HEALTH));
    backend.respond("GET", "/me", Reply::json(200, ME));
    backend.respond("GET", "/me/tokens", Reply::json(200, NO_TOKENS));
    backend
}

fn here(scratch: &Scratch, url: &str, token: Option<&str>) -> Here {
    Here {
        cli_config: Some(scratch.config()),
        local: None,
        args: Args::try_parse_from(["nym"]).expect("no arguments"),
        place: Place {
            api_url: url.to_owned(),
            user_id: "default".to_owned(),
        },
        token: token.map(|token| Secret::new(token.to_owned())),
    }
}

fn login_to(url: &str, token: Option<&str>) -> Link {
    Link::Login {
        place: Place {
            api_url: url.to_owned(),
            user_id: "default".to_owned(),
        },
        token: token.map(|token| Secret::new(token.to_owned())),
        first: false,
    }
}

fn save(scratch: &Scratch, url: &str, token: &str) {
    let profile = Profile {
        api_url: url.to_owned(),
        api_key: token.to_owned(),
        user_id: "default".to_owned(),
    };
    config::save_active_profile(&scratch.config(), &profile).expect("saved");
}

fn linked(done: &Done) -> &Linked {
    match &done.0 {
        LinkOutcome::Linked(linked) => linked,
        other => panic!("not linked: {other:?}"),
    }
}

#[tokio::test]
async fn a_proven_login_is_saved_owner_only_and_used() {
    // L5, L7.
    let backend = backend();
    let scratch = Scratch::new("saved");
    let url = backend.base_url();
    let done = run(login_to(&url, Some(TOKEN)), here(&scratch, &url, None)).await;
    let linked = linked(&done);
    assert_eq!(linked.connected.identity.id, "sam");
    assert_eq!(
        linked.said[0],
        (format!("Connected to {url} as default."), false)
    );
    let (_, token) = done.1.as_ref().expect("the connection to use");
    assert_eq!(token.expose(), TOKEN);
    let saved = CliConfig::load(&scratch.config());
    assert_eq!(
        saved.active().map(|profile| profile.api_key.as_str()),
        Some(TOKEN)
    );
    assert!(saved.local_auto_login);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt as _;
        let mode = std::fs::metadata(scratch.config())
            .unwrap()
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(mode, 0o600);
    }
    // Said about the login: never the token.
    let said = format!("{:?}", linked.said);
    assert!(!said.contains(TOKEN), "{said}");
}

#[tokio::test]
async fn a_login_that_fails_changes_no_byte_of_the_saved_file() {
    // L5.
    let backend = backend();
    backend.respond("GET", "/me", Reply::json(401, r#"{"detail": "bad token"}"#));
    let scratch = Scratch::new("refused");
    save(&scratch, "http://old.example", "nym_old");
    let before = std::fs::read(scratch.config()).unwrap();
    let url = backend.base_url();
    let done = run(login_to(&url, Some(TOKEN)), here(&scratch, &url, None)).await;
    let LinkOutcome::Failed(reason) = &done.0 else {
        panic!("{:?}", done.0);
    };
    assert!(reason.contains("refused the token"), "{reason}");
    assert!(!reason.contains(TOKEN), "{reason}");
    assert!(done.1.is_none());
    assert_eq!(std::fs::read(scratch.config()).unwrap(), before);
}

#[tokio::test]
async fn on_this_machine_the_saved_token_is_tried_and_a_refusal_asks_for_one() {
    // L2.
    let backend = backend();
    let scratch = Scratch::new("loopback");
    let url = backend.base_url();
    // Nothing saved: ask.
    let done = run(login_to(&url, None), here(&scratch, &url, None)).await;
    assert!(
        matches!(done.0, LinkOutcome::AskToken { refused: None, .. }),
        "{:?}",
        done.0
    );
    assert!(
        backend.requests().is_empty(),
        "nothing asked of the backend"
    );
    // Saved and accepted: used as it is.
    save(&scratch, "http://elsewhere.example", "nym_saved");
    let done = run(login_to(&url, None), here(&scratch, &url, None)).await;
    assert_eq!(
        done.1.as_ref().map(|(_, token)| token.expose()),
        Some("nym_saved")
    );
    // Saved and refused: why, and the token step.
    backend.respond("GET", "/me", Reply::json(401, r#"{"detail": "expired"}"#));
    let done = run(login_to(&url, None), here(&scratch, &url, None)).await;
    assert!(
        matches!(&done.0, LinkOutcome::AskToken { refused: Some((401, detail)), .. } if detail == "expired"),
        "{:?}",
        done.0
    );
    // The backend not there: said, no step.
    let dead = "http://127.0.0.1:1";
    let done = run(login_to(dead, None), here(&scratch, dead, None)).await;
    assert!(matches!(done.0, LinkOutcome::Failed(_)), "{:?}", done.0);
}

#[tokio::test]
async fn reconnect_uses_the_saved_login_and_says_so_without_one() {
    // R1, R2.
    let backend = backend();
    let scratch = Scratch::new("reconnect");
    let url = backend.base_url();
    let done = run(Link::Reconnect { first: false }, here(&scratch, &url, None)).await;
    assert!(
        matches!(&done.0, LinkOutcome::Failed(text) if text == "No saved connection to reconnect to. Run /login first."),
        "{:?}",
        done.0
    );
    save(&scratch, &url, "nym_saved");
    let before = std::fs::read(scratch.config()).unwrap();
    let done = run(
        Link::Reconnect { first: false },
        here(&scratch, "http://other.example", None),
    )
    .await;
    assert_eq!(
        linked(&done).said[0].0,
        format!("Reconnected to {url} as default.")
    );
    assert_eq!(linked(&done).place.api_url, url);
    assert_eq!(
        std::fs::read(scratch.config()).unwrap(),
        before,
        "nothing saved"
    );
    let me = backend
        .requests()
        .into_iter()
        .rfind(|request| request.path == "/me")
        .unwrap();
    assert_eq!(me.header("authorization"), Some("Bearer nym_saved"));
}

#[tokio::test]
async fn an_account_switch_acts_as_the_user_with_the_same_token_and_saves_nothing() {
    // W1, W2.
    let backend = backend();
    backend.respond(
        "GET",
        "/me",
        Reply::json(
            200,
            r#"{"id": "robin", "display_name": "Robin", "role": "user"}"#,
        ),
    );
    let scratch = Scratch::new("switch");
    let url = backend.base_url();
    let done = run(
        Link::Switch {
            user_id: "robin".to_owned(),
        },
        here(&scratch, &url, Some(TOKEN)),
    )
    .await;
    assert_eq!(linked(&done).said[0].0, "Switched account: robin Robin");
    assert_eq!(linked(&done).place.user_id, "robin");
    let me = backend
        .requests()
        .into_iter()
        .rfind(|request| request.path == "/me")
        .unwrap();
    assert_eq!(me.header("x-nymeria-act-as"), Some("robin"));
    assert_eq!(
        me.header("authorization"),
        Some(format!("Bearer {TOKEN}").as_str())
    );
    assert!(!scratch.config().exists(), "nothing saved");
    backend.respond(
        "GET",
        "/me",
        Reply::json(403, r#"{"detail": "admins only"}"#),
    );
    let done = run(
        Link::Switch {
            user_id: "robin".to_owned(),
        },
        here(&scratch, &url, Some(TOKEN)),
    )
    .await;
    assert!(
        matches!(&done.0, LinkOutcome::Failed(text) if text.starts_with("Could not switch to robin: ")),
        "{:?}",
        done.0
    );
}

#[test]
fn logout_says_what_it_removed_and_refuses_a_file_it_cannot_read() {
    // O1, O3, O4.
    let scratch = Scratch::new("logout");
    save(&scratch, "http://localhost:8010", "nym_saved");
    let said = logout(Some(&scratch.config())).expect("removed");
    assert_eq!(
        said,
        "Logged out: the saved login for http://localhost:8010 as default was removed. Not \
         connected. Run /login to reconnect."
    );
    assert!(!said.contains("nym_saved"));
    assert!(
        !std::fs::read_to_string(scratch.config())
            .unwrap()
            .contains("nym_saved")
    );
    assert!(
        logout(Some(&scratch.config()))
            .unwrap()
            .contains("No saved login was active.")
    );
    std::fs::write(scratch.config(), "not json").unwrap();
    assert!(
        logout(Some(&scratch.config()))
            .unwrap_err()
            .starts_with("Not logged out")
    );
    assert_eq!(
        std::fs::read_to_string(scratch.config()).unwrap(),
        "not json"
    );
    assert!(logout(None).unwrap().contains("no saved login here"));
}
