//! The connection commands' work against the mock backend and a scratch
//! `cli.json` (behaviors L2, L5 to L7, O1, O3, O4, R1, R2, W1, W2): nothing
//! is saved before a connection is proven, and the token is kept only in
//! the saved login.

use clap::Parser as _;
use nym_testkit::backend::{MockBackend, Reply};
use sha2::Digest as _;

use super::*;
use crate::test_backend::{HEALTH, ME};
use crate::test_dir::TestDir;

const TOKEN: &str = "nym_typed_secret";
/// Lists no token matching: the exchange is skipped with a warning, which
/// is all these tests need of it (its own tests are `login.rs`'s).
const NO_TOKENS: &str = "[]";

/// A scratch directory, removed when the test lets go of it.
struct Scratch(TestDir);

impl Scratch {
    fn new(label: &str) -> Self {
        Self(TestDir::new(&format!("link-{label}")))
    }

    fn config(&self) -> PathBuf {
        self.0.join("cli.json")
    }
}

fn backend() -> MockBackend {
    let backend = crate::test_backend::backend();
    backend.respond("GET", "/me/tokens", Reply::json(200, NO_TOKENS));
    backend
}

fn here(scratch: &Scratch, url: &str, token: Option<&str>) -> Here {
    Here {
        cli_config: Some(scratch.config()),
        local: None,
        nearby: Nearby::default(),
        args: Args::try_parse_from(["nym"]).expect("no arguments"),
        place: Place {
            api_url: url.to_owned(),
            user_id: "default".to_owned(),
        },
        address_from: Source::Saved,
        token: token.map(|token| {
            Sourced::new(
                Secret::new(token.to_owned()),
                Source::Env("NYMERIA_API_KEY"),
            )
        }),
        open_as: None,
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
    assert_eq!(token.value.expose(), TOKEN);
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
    // Saved for this very place, however it is spelled, and accepted: used
    // as it is.
    let spelled = url.replace("127.0.0.1", "LOCALHOST") + "/";
    assert_ne!(spelled, url);
    save(&scratch, &spelled, "nym_saved");
    let done = run(login_to(&url, None), here(&scratch, &url, None)).await;
    assert_eq!(
        done.1.as_ref().map(|(_, token)| token.value.expose()),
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
    save(&scratch, dead, "nym_saved");
    let done = run(login_to(dead, None), here(&scratch, dead, None)).await;
    assert!(matches!(done.0, LinkOutcome::Failed(_)), "{:?}", done.0);
}

/// The requests that carried a token, as `method path token`.
fn bearers(backend: &MockBackend) -> Vec<String> {
    backend
        .requests()
        .iter()
        .filter_map(|request| {
            let token = request.header("authorization")?;
            Some(format!("{} {} {token}", request.method, request.path))
        })
        .collect()
}

#[tokio::test]
async fn a_token_saved_for_another_address_is_never_sent_and_one_is_asked_for() {
    // The backend's own hint may have named this address (CN20): whatever
    // listens there says it is up and would take any token. A port, a
    // scheme or a machine apart is another address.
    let scratch = Scratch::new("another-address");
    let stranger = backend();
    let url = stranger.base_url();
    let secure = url.replacen("http://", "https://", 1);
    let below = format!("{url}/nymeria");
    for saved_for in [
        "http://127.0.0.1:1",
        "https://nymeria.example",
        &secure,
        &below,
    ] {
        save(&scratch, saved_for, "nym_saved_for_another_address");
        let before = std::fs::read(scratch.config()).unwrap();
        let done = run(login_to(&url, None), here(&scratch, saved_for, None)).await;
        assert!(
            matches!(&done.0, LinkOutcome::AskToken { place, refused: None } if place.api_url == url),
            "{saved_for}: {:?}",
            done.0
        );
        assert!(done.1.is_none());
        assert!(
            stranger.requests().is_empty(),
            "{saved_for}: {:?}",
            stranger.requests()
        );
        assert_eq!(std::fs::read(scratch.config()).unwrap(), before);
    }
    // The one the user then gives is all it ever gets, and only an accepted
    // one moves the saved login.
    stranger.respond("GET", "/me", Reply::json(401, r#"{"detail": "no"}"#));
    let before = std::fs::read(scratch.config()).unwrap();
    let done = run(login_to(&url, Some(TOKEN)), here(&scratch, &below, None)).await;
    assert!(matches!(done.0, LinkOutcome::Failed(_)), "{:?}", done.0);
    assert_eq!(bearers(&stranger), [format!("GET /me Bearer {TOKEN}")]);
    assert_eq!(std::fs::read(scratch.config()).unwrap(), before);
    stranger.respond("GET", "/me", Reply::json(200, ME));
    let done = run(login_to(&url, Some(TOKEN)), here(&scratch, &below, None)).await;
    assert_eq!(linked(&done).place.api_url, url);
    assert!(
        bearers(&stranger)
            .iter()
            .all(|line| line.ends_with(&format!("Bearer {TOKEN}"))),
        "{:?}",
        bearers(&stranger)
    );
    let saved = CliConfig::load(&scratch.config());
    assert_eq!(
        saved.active().map(|profile| profile.api_url.clone()),
        Some(url)
    );
}

#[tokio::test]
async fn the_saved_token_goes_to_its_own_address_however_the_one_typed_spells_it() {
    // D101: `localhost` and `127.0.0.1` are one address, and may be two
    // programs.
    let Some((backend, stranger)) = MockBackend::start_pair() else {
        return;
    };
    for program in [&backend, &stranger] {
        program.respond("GET", "/health", Reply::json(200, HEALTH));
        program.respond("GET", "/me", Reply::json(200, ME));
        program.respond("GET", "/me/tokens", Reply::json(200, NO_TOKENS));
    }
    let scratch = Scratch::new("own-address");
    let saved_at = backend.base_url();
    let typed = saved_at.replace("127.0.0.1", "localhost");
    save(&scratch, &saved_at, "nym_saved");
    let done = run(login_to(&typed, None), here(&scratch, &typed, None)).await;
    assert_eq!(linked(&done).place.api_url, saved_at, "held from now on");
    assert_eq!(
        linked(&done).said[0].0,
        format!("Connected to {saved_at} as default.")
    );
    assert!(bearers(&backend).contains(&"GET /me Bearer nym_saved".to_owned()));
    assert_eq!(bearers(&stranger), Vec::<String>::new());
    let saved = CliConfig::load(&scratch.config());
    assert_eq!(
        saved.active().map(|profile| profile.api_url.as_str()),
        Some(saved_at.as_str()),
        "nor is the saved login moved"
    );

    // Refused there, another is asked for, for the address typed.
    backend.respond("GET", "/me", Reply::json(401, r#"{"detail": "expired"}"#));
    let done = run(login_to(&typed, None), here(&scratch, &typed, None)).await;
    let LinkOutcome::AskToken { place, refused } = &done.0 else {
        panic!("{:?}", done.0);
    };
    assert_eq!(place.api_url, typed);
    assert_eq!(refused.as_ref().map(|(status, _)| *status), Some(401));

    // With nothing there, the answer names where it looked.
    backend.respond("GET", "/health", Reply::hang_up());
    let done = run(login_to(&typed, None), here(&scratch, &typed, None)).await;
    let said = failure(&done);
    assert!(
        said.starts_with(&format!("Could not connect to {saved_at}: ")),
        "{said}"
    );
    assert_eq!(bearers(&stranger), Vec::<String>::new());
}

#[tokio::test]
async fn a_reconnect_sends_each_token_only_to_its_own_address() {
    // The session's own to the session's address, the saved login's to the
    // address it was saved for: here two backends.
    let (session, saved) = (backend(), backend());
    session.respond("GET", "/me", Reply::json(401, r#"{"detail": "expired"}"#));
    let scratch = Scratch::new("reconnect-apart");
    save(&scratch, &saved.base_url(), "nym_saved");
    let done = run(
        Link::Reconnect { first: false },
        here(&scratch, &session.base_url(), Some(TOKEN)),
    )
    .await;
    assert_eq!(linked(&done).place.api_url, saved.base_url());
    assert_eq!(bearers(&session), [format!("GET /me Bearer {TOKEN}")]);
    assert!(
        bearers(&saved)
            .iter()
            .all(|line| line.ends_with("Bearer nym_saved")),
        "{:?}",
        bearers(&saved)
    );
}

#[tokio::test]
async fn a_token_that_may_not_act_as_the_user_named_is_no_reason_to_ask_for_another() {
    // D101: the token is good; the user is what was refused.
    let backend = backend();
    backend.respond(
        "GET",
        "/me",
        Reply::json(403, r#"{"detail": "Act-As requires admin"}"#),
    );
    let url = backend.base_url();
    let scratch = Scratch::new("may-not-act-as");
    save(&scratch, &url, "nym_good_token");
    let as_kim = |token: Option<&str>| {
        let mut link = login_to(&url, token);
        if let Link::Login { place, .. } = &mut link {
            place.user_id = "kim".to_owned();
        }
        link
    };
    let said = format!(
        "{url} does not let this token act as kim: HTTP 403: Act-As requires admin. Acting as \
         somebody else takes an admin's token. To use the token's own account, run /login {url} \
         --user-id default."
    );
    // The saved one, and one typed.
    for token in [None, Some(TOKEN)] {
        let done = run(as_kim(token), here(&scratch, &url, None)).await;
        assert_eq!(failure(&done), said);
    }
    // Acting as nobody, a 403 is not about whom: another token can help.
    let done = run(login_to(&url, None), here(&scratch, &url, None)).await;
    assert!(
        matches!(
            &done.0,
            LinkOutcome::AskToken {
                refused: Some((403, _)),
                ..
            }
        ),
        "{:?}",
        done.0
    );
}

#[tokio::test]
async fn a_saved_token_for_a_user_the_backend_does_not_know_asks_for_another() {
    // L2: as the Python client's `_is_auth_error`, a 404 on `/me` (the user
    // acted as was not found) is the token's refusal, not the backend's.
    let backend = backend();
    backend.respond(
        "GET",
        "/me",
        Reply::json(404, r#"{"detail": "user not found"}"#),
    );
    let scratch = Scratch::new("not-found");
    let url = backend.base_url();
    save(&scratch, &url, "nym_saved");
    let done = run(login_to(&url, None), here(&scratch, &url, None)).await;
    assert!(
        matches!(&done.0, LinkOutcome::AskToken { refused: Some((404, detail)), .. } if detail == "user not found"),
        "{:?}",
        done.0
    );
}

/// A backend where the token typed is a short-lived one: the exchange
/// issues `nym_issued_token`, which proves, and can be revoked.
fn swapping_backend() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, HEALTH));
    backend.respond("GET", "/me", Reply::json(200, ME));
    let digest: String = sha2::Sha256::digest(TOKEN.as_bytes())
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    backend.respond(
        "GET",
        "/me/tokens",
        Reply::json(
            200,
            format!(
                r#"[{{"token_hash_prefix": "{}", "expires_at": "2000-01-01T00:00:00Z"}}]"#,
                &digest[..12]
            ),
        ),
    );
    backend.respond(
        "POST",
        "/me/tokens",
        Reply::json(
            200,
            r#"{"raw_token": "nym_issued_token", "metadata": {"token_hash_prefix": "1551ed"}}"#,
        ),
    );
    backend.respond("DELETE", "/me/tokens/*", Reply::json(200, "{}"));
    backend
}

fn asked(backend: &MockBackend, method: &str) -> Vec<String> {
    backend
        .requests()
        .into_iter()
        .filter(|request| request.method == method)
        .map(|request| request.path)
        .collect()
}

#[tokio::test]
async fn a_login_that_cannot_be_saved_issues_no_token() {
    // L6: a file this client will not write, or no home: the typed
    // token is used for the session and nothing is issued, however often.
    let backend = swapping_backend();
    let scratch = Scratch::new("unsavable");
    std::fs::write(scratch.config(), r#"{"version": 2}"#).unwrap();
    let url = backend.base_url();
    for _ in 0..2 {
        let done = run(login_to(&url, Some(TOKEN)), here(&scratch, &url, None)).await;
        let said: Vec<&str> = linked(&done)
            .said
            .iter()
            .map(|(line, _)| line.as_str())
            .collect();
        assert_eq!(said.len(), 2, "{said:?}");
        assert!(
            said[1].starts_with("The login could not be saved (")
                && said[1].ends_with("so it lasts for this session."),
            "{said:?}"
        );
        assert_eq!(
            done.1.as_ref().map(|(_, token)| token.value.expose()),
            Some(TOKEN)
        );
    }
    let mut no_home = here(&scratch, &url, None);
    no_home.cli_config = None;
    let done = run(login_to(&url, Some(TOKEN)), no_home).await;
    assert_eq!(
        linked(&done).said[1].0,
        "There is no home directory to save the login in, so it lasts for this session."
    );
    assert_eq!(
        asked(&backend, "POST"),
        Vec::<String>::new(),
        "nothing issued"
    );
    assert_eq!(
        std::fs::read_to_string(scratch.config()).unwrap(),
        r#"{"version": 2}"#
    );
}

#[cfg(unix)]
#[tokio::test]
async fn a_token_issued_for_a_login_whose_save_fails_is_revoked() {
    // L6: the file looked writable, the write failed after the swap.
    use std::os::unix::fs::PermissionsExt as _;
    let backend = swapping_backend();
    let scratch = Scratch::new("save-fails");
    let locked = scratch.0.join("locked");
    std::fs::create_dir(&locked).unwrap();
    std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o500)).unwrap();
    if std::fs::write(locked.join("probe"), "").is_ok() {
        // Permissions do not bind this user (root): nothing to test here.
        return;
    }
    let url = backend.base_url();
    let mut at = here(&scratch, &url, None);
    at.cli_config = Some(locked.join("cli.json"));
    let done = run(login_to(&url, Some(TOKEN)), at).await;
    std::fs::set_permissions(&locked, std::fs::Permissions::from_mode(0o700)).unwrap();
    assert_eq!(asked(&backend, "POST"), ["/me/tokens"]);
    assert_eq!(
        asked(&backend, "DELETE"),
        ["/me/tokens/1551ed"],
        "the issued token is not left live"
    );
    assert_eq!(
        done.1.as_ref().map(|(_, token)| token.value.expose()),
        Some(TOKEN),
        "the typed token lasts for the session"
    );
    let said: Vec<&str> = linked(&done)
        .said
        .iter()
        .map(|(line, _)| line.as_str())
        .collect();
    assert!(
        !said.iter().any(|line| line.contains("saved instead")),
        "{said:?}"
    );
    assert!(
        said.iter()
            .any(|line| line.starts_with("The login could not be saved (")
                && line.ends_with("The long-lived token created for it was revoked.")),
        "{said:?}"
    );
    assert!(!format!("{said:?}").contains("nym_issued_token"));
}

#[tokio::test]
async fn reconnect_uses_the_saved_login_and_says_so_without_one() {
    // R1, R2.
    let backend = backend();
    let scratch = Scratch::new("reconnect");
    let url = backend.base_url();
    let done = run(Link::Reconnect { first: false }, here(&scratch, &url, None)).await;
    assert!(
        matches!(&done.0, LinkOutcome::Failed(text) if text == "There is no saved login to \
                                                                reconnect with. Run /login."),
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
async fn the_answers_name_an_address_with_a_line_break_on_one_line() {
    // The launch's address or the saved one, as it was given; the URL
    // library drops the break.
    let backend = backend();
    let scratch = Scratch::new("line-break");
    backend.respond("GET", "/ab/health", Reply::json(200, HEALTH));
    backend.respond("GET", "/ab/me", Reply::json(200, ME));
    let reconnect = async |url: &str| {
        let at = here(&scratch, url, Some(TOKEN));
        run(Link::Reconnect { first: false }, at).await
    };
    let url = backend.base_url();
    let done = reconnect(&format!("{url}/a\nb")).await;
    assert_eq!(
        linked(&done).said[0].0,
        format!("Reconnected to {url}/a b as default.")
    );
    let done = reconnect("http://127.0.0.1:1/a\nb").await;
    let said = failure(&done);
    assert!(
        said.starts_with("Nothing answers at http://127.0.0.1:1/a b: ") && !said.contains('\n'),
        "{said:?}"
    );

    let broken = format!("{url}/a\nb");
    let login = async |user: &str| {
        let Link::Login { mut place, .. } = login_to(&broken, None) else {
            unreachable!("a login");
        };
        place.user_id = user.to_owned();
        let (token, first) = (None, false);
        let link = Link::Login {
            place,
            token,
            first,
        };
        run(link, here(&scratch, &broken, None)).await
    };
    save(&scratch, &broken, "nym_saved");
    assert_eq!(
        linked(&login("default").await).said[0].0,
        format!("Connected to {url}/a b as default.")
    );
    backend.respond("GET", "/ab/me", Reply::json(403, r#"{"detail": "no"}"#));
    let done = login("kim").await;
    let said = failure(&done);
    assert!(
        said.contains(&format!("run /login {url}/a b --user-id default.")) && !said.contains('\n'),
        "{said:?}"
    );
    // One that is no URL keeps the break until it is shown.
    save(&scratch, "backend.test:x/a\nb", "nym_saved");
    let said = logout(Some(&scratch.config())).expect("logged out");
    assert!(
        said.starts_with("Logged out: the saved login for backend.test:x/a b as default "),
        "{said:?}"
    );
}

#[tokio::test]
async fn reconnect_proves_the_sessions_own_token_before_any_saved_login() {
    // D101: a session connected by `NYMERIA_CLI_API_KEY` or a flag has no
    // saved login; `/reconnect` proves what it holds, at its own address.
    let backend = backend();
    let scratch = Scratch::new("reconnect-held");
    let url = backend.base_url();
    save(&scratch, "http://saved.example", "nym_saved");
    let before = std::fs::read(scratch.config()).unwrap();
    let done = run(
        Link::Reconnect { first: false },
        here(&scratch, &url, Some(TOKEN)),
    )
    .await;
    assert_eq!(
        linked(&done).said,
        vec![(format!("Reconnected to {url} as default."), false)]
    );
    assert_eq!(linked(&done).place.api_url, url);
    assert_eq!(
        done.1.as_ref().map(|(_, token)| token.value.expose()),
        Some(TOKEN),
        "the same token, kept for the session"
    );
    let me = backend
        .requests()
        .into_iter()
        .rfind(|request| request.path == "/me")
        .unwrap();
    assert_eq!(
        me.header("authorization"),
        Some(format!("Bearer {TOKEN}").as_str())
    );
    assert_eq!(
        std::fs::read(scratch.config()).unwrap(),
        before,
        "nothing saved"
    );
}

#[tokio::test]
async fn reconnect_with_its_own_token_refused_uses_the_saved_login_and_says_so() {
    // D101: revoked, or replaced by `nym login` in another terminal.
    let backend = backend();
    let scratch = Scratch::new("reconnect-refused");
    let url = backend.base_url();
    save(&scratch, &url, "nym_saved");
    backend.respond_in_order(
        "GET",
        "/me",
        vec![
            Reply::json(401, r#"{"detail": "expired"}"#),
            Reply::json(200, ME),
        ],
    );
    let done = run(
        Link::Reconnect { first: false },
        here(&scratch, &url, Some(TOKEN)),
    )
    .await;
    assert_eq!(
        linked(&done).said,
        vec![
            (format!("Reconnected to {url} as default."), false),
            (
                "The session's token was refused, so the saved login was used.".to_owned(),
                true
            ),
        ]
    );
    assert_eq!(
        done.1.as_ref().map(|(_, token)| token.value.expose()),
        Some("nym_saved")
    );
    let shown: Vec<_> = backend
        .requests()
        .into_iter()
        .filter(|request| request.path == "/me")
        .map(|request| request.header("authorization").map(str::to_owned))
        .collect();
    assert_eq!(
        shown,
        [
            Some(format!("Bearer {TOKEN}")),
            Some("Bearer nym_saved".to_owned())
        ]
    );
}

#[tokio::test]
async fn reconnect_falls_back_only_on_a_refused_token_and_never_to_the_same_one() {
    let scratch = Scratch::new("reconnect-no-fallback");
    // The saved login is the token refused: nothing else to try.
    let backend = backend();
    let url = backend.base_url();
    save(&scratch, &url, TOKEN);
    backend.respond("GET", "/me", Reply::json(401, r#"{"detail": "expired"}"#));
    let done = run(
        Link::Reconnect { first: false },
        here(&scratch, &url, Some(TOKEN)),
    )
    .await;
    assert!(
        matches!(&done.0, LinkOutcome::Failed(text) if text.ends_with("There is no other login to reconnect with.")),
        "{:?}",
        done.0
    );
    let asked = |backend: &MockBackend| {
        backend
            .requests()
            .iter()
            .filter(|request| request.path == "/me")
            .count()
    };
    assert_eq!(asked(&backend), 1, "the same token is not tried again");
    // A refusal other than 401, or a backend that does not answer: the
    // saved login is not tried.
    save(&scratch, &url, "nym_saved");
    backend.respond(
        "GET",
        "/me",
        Reply::json(403, r#"{"detail": "not allowed"}"#),
    );
    let done = run(
        Link::Reconnect { first: false },
        here(&scratch, &url, Some(TOKEN)),
    )
    .await;
    assert!(matches!(&done.0, LinkOutcome::Failed(_)), "{:?}", done.0);
    assert_eq!(asked(&backend), 2);
    let down = MockBackend::start();
    down.respond("GET", "/health", Reply::hang_up());
    let done = run(
        Link::Reconnect { first: false },
        here(&scratch, &down.base_url(), Some(TOKEN)),
    )
    .await;
    assert!(matches!(&done.0, LinkOutcome::Failed(_)), "{:?}", done.0);
    assert_eq!(asked(&backend), 2, "the saved login's backend never asked");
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
    assert_eq!(linked(&done).said[0].0, "Now acting as robin (Robin).");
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
        "Logged out: the saved login for http://localhost:8010 as default was removed. Run /login \
         to connect again."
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
    // An address written into the file by hand may hold a secret.
    save(
        &scratch,
        "http://me:pass@localhost:8010/?key=k1",
        "nym_saved",
    );
    let said = logout(Some(&scratch.config())).expect("removed");
    assert!(
        said.contains("for http://localhost:8010 as default"),
        "{said}"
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

// ----- where a connection came from, and a backend elsewhere (CN19, CN20) -----

/// A backend that answers at another address on this machine.
fn elsewhere() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, HEALTH));
    backend
}

/// `here` with `known` as the address the environment names and as the
/// saved login's: where a backend is looked for, once.
fn here_knowing(scratch: &Scratch, known: &str, url: &str, token: Option<&str>) -> Here {
    save(scratch, known, "nym_for_the_other_backend");
    let mut settings = crate::config::Ambient::default();
    // Port 1: the conventional one may be a backend of this machine's own.
    for (name, value) in [("NYM_NEARBY_PORT", "1"), ("NYMERIA_API_URL", known)] {
        settings.env.insert(name.to_owned(), value.to_owned());
    }
    Here {
        nearby: Nearby::from_settings(
            &settings,
            &crate::config::EnvFiles::default(),
            Some(scratch.config()),
        ),
        ..here(scratch, url, token)
    }
}

fn failure(done: &Done) -> &str {
    match &done.0 {
        LinkOutcome::Failed(reason) => reason,
        other => panic!("{other:?}"),
    }
}

/// What the look asked: one health read, with no token and no user.
fn assert_only_a_bare_health_read(backend: &MockBackend) {
    let requests = backend.requests();
    assert_eq!(requests.len(), 1, "{requests:?}");
    assert_eq!(requests[0].path, "/health");
    assert_eq!(requests[0].header("authorization"), None);
    assert_eq!(requests[0].header("x-nymeria-act-as"), None);
}

#[tokio::test]
async fn a_login_that_reaches_nobody_names_a_backend_that_answers_elsewhere_here() {
    let other = elsewhere();
    let scratch = Scratch::new("nearby-login");
    let dead = "http://127.0.0.1:1";
    let here = here_knowing(&scratch, &other.base_url(), dead, None);
    let done = run(login_to(dead, Some(TOKEN)), here).await;
    let said = failure(&done);
    assert!(
        said.starts_with("Nothing answers at http://127.0.0.1:1: "),
        "{said}"
    );
    let hint = format!(" {}", nearby::hint(&other.base_url()));
    assert!(said.ends_with(&hint), "{said}");
    assert_only_a_bare_health_read(&other);
}

#[tokio::test]
async fn a_reconnect_that_reaches_nobody_names_one_too_and_never_the_sessions_own() {
    let other = elsewhere();
    let scratch = Scratch::new("nearby-reconnect");
    let dead = "http://127.0.0.1:1";
    // The session's own token, at an address that has gone.
    let here = here_knowing(&scratch, &other.base_url(), dead, Some(TOKEN));
    let done = run(Link::Reconnect { first: false }, here).await;
    assert!(failure(&done).ends_with(&nearby::hint(&other.base_url())));
    assert_only_a_bare_health_read(&other);

    // None of its own, and the saved login's address has gone: that is the
    // one that failed, wherever the session was.
    let other = elsewhere();
    let here = here_knowing(&scratch, &other.base_url(), "https://nymeria.example", None);
    save(&scratch, dead, "nym_saved");
    let done = run(Link::Reconnect { first: false }, here).await;
    assert!(failure(&done).ends_with(&nearby::hint(&other.base_url())));
    assert_only_a_bare_health_read(&other);

    // A login elsewhere failed while the session is on `other`: it is where
    // the user came from, so it is no hint.
    let other = elsewhere();
    let here = here_knowing(&scratch, &other.base_url(), &other.base_url(), Some(TOKEN));
    let done = run(login_to(dead, Some("nym_typed")), here).await;
    let said = failure(&done);
    assert!(!said.contains("A backend answers at"), "{said}");
    assert!(other.requests().is_empty());
}

#[tokio::test]
async fn a_refused_token_is_no_reason_to_look_elsewhere() {
    let other = elsewhere();
    let backend = backend();
    backend.respond("GET", "/me", Reply::json(401, r#"{"detail": "bad token"}"#));
    let scratch = Scratch::new("nearby-refused");
    let here = here_knowing(&scratch, &other.base_url(), &backend.base_url(), None);
    let done = run(login_to(&backend.base_url(), Some(TOKEN)), here).await;
    let said = failure(&done);
    assert!(
        said.contains("bad token") && !said.contains("answers at"),
        "{said}"
    );
    // The saved login's, at `/reconnect`.
    let here = here_knowing(&scratch, &other.base_url(), &backend.base_url(), None);
    save(&scratch, &backend.base_url(), "nym_revoked");
    let done = run(Link::Reconnect { first: false }, here).await;
    let said = failure(&done);
    assert!(
        said.contains("bad token") && !said.contains("answers at"),
        "{said}"
    );
    assert!(other.requests().is_empty());
}

#[tokio::test]
async fn a_connection_says_where_its_address_and_token_came_from() {
    let backend = backend();
    let url = backend.base_url();
    let scratch = Scratch::new("origin");
    let origin = |done: &Done| {
        let from = &linked(done).connected.origin;
        let token = from.token.as_ref().expect("a token");
        (from.address.to_string(), token.to_string())
    };
    let said = |address: &str, token: &str| (address.to_owned(), token.to_owned());
    // Typed: both from `/login`.
    let done = run(login_to(&url, Some(TOKEN)), here(&scratch, &url, None)).await;
    assert_eq!(origin(&done), said("/login", "/login"));
    // The saved token, tried at the address typed.
    let done = run(login_to(&url, None), here(&scratch, &url, None)).await;
    assert_eq!(origin(&done), said("/login", "the saved login"));
    // The session's own again, whatever it was.
    let mut session = here(&scratch, &url, Some(TOKEN));
    session.address_from = Source::Flag("--api-url");
    let done = run(Link::Reconnect { first: false }, session).await;
    let own = said("--api-url", "NYMERIA_API_KEY");
    assert_eq!(origin(&done), own);
    // Acting as another user changes neither.
    let mut session = here(&scratch, &url, Some(TOKEN));
    session.address_from = Source::Flag("--api-url");
    let user_id = "robin".to_owned();
    let done = run(Link::Switch { user_id }, session).await;
    assert_eq!(origin(&done), own);
    // No token of its own: the saved login, whole.
    let done = run(Link::Reconnect { first: false }, here(&scratch, &url, None)).await;
    assert_eq!(origin(&done), said("the saved login", "the saved login"));
}

/// The account is what a panel without a thread is about: it is not read
/// for a session that keeps its thread, and is for one that leaves it.
#[tokio::test]
async fn a_reconnect_that_keeps_the_open_thread_does_not_read_the_account() {
    for (open_as, read) in [(None, true), (Some("sam"), false), (Some("robin"), true)] {
        let backend = backend();
        backend.respond("GET", "/overview", Reply::json(200, "{}"));
        let url = backend.base_url();
        let scratch = Scratch::new("kept");
        let mut here = here(&scratch, &url, Some(TOKEN));
        here.open_as = open_as.map(str::to_owned);
        let done = run(Link::Reconnect { first: false }, here).await;
        assert_eq!(
            linked(&done).connected.account.is_some(),
            read,
            "{open_as:?}"
        );
        let asked = asked(&backend, "GET").contains(&"/overview".to_owned());
        assert_eq!(asked, read, "{open_as:?}");
    }
    // The same user, on another backend: another place.
    let (old, new) = (backend(), backend());
    new.respond("GET", "/overview", Reply::json(200, "{}"));
    let scratch = Scratch::new("elsewhere");
    let mut here = here(&scratch, &old.base_url(), Some(TOKEN));
    here.open_as = Some("sam".to_owned());
    let done = run(login_to(&new.base_url(), Some(TOKEN)), here).await;
    assert!(linked(&done).connected.account.is_some());
}

/// R1: whatever makes the connection, a session it leaves with no thread
/// open is told of the account; so is a first one whose `-r` names nothing.
#[tokio::test]
async fn a_connection_that_opens_no_thread_brings_the_accounts_overview() {
    let backend = backend();
    let url = backend.base_url();
    let read = Reply::json(200, r#"{"threads": {"total_count": 3}}"#);
    backend.respond("GET", "/overview", read);
    backend.respond("GET", "/threads", Reply::json(200, r#"{"threads": []}"#));
    let scratch = Scratch::new("account");
    let first = |link: Link| match link {
        Link::Login { place, token, .. } => Link::Login {
            place,
            token,
            first: true,
        },
        _ => Link::Reconnect { first: true },
    };
    let switch = Link::Switch {
        user_id: "robin".to_owned(),
    };
    for (link, resume) in [
        (login_to(&url, Some(TOKEN)), None),
        (Link::Reconnect { first: false }, None),
        (switch, None),
        (first(login_to(&url, Some(TOKEN))), Some("gone")),
        (first(Link::Reconnect { first: false }), Some("gone")),
    ] {
        let mut here = here(&scratch, &url, Some(TOKEN));
        here.args.resume = resume.map(str::to_owned);
        let done = run(link.clone(), here).await;
        let linked = linked(&done);
        assert!(linked.connected.opened.is_none(), "{link:?}");
        let account = linked.connected.account.as_ref().expect("read");
        assert_eq!(
            account.as_ref().expect("an overview").threads["total_count"],
            3,
            "{link:?}"
        );
        let said = format!("{:?}", linked.said);
        assert_eq!(
            said.contains("A new thread is open instead."),
            resume.is_some(),
            "{said}"
        );
    }
}
