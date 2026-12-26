//! `/login`'s proof and token exchange against the mock backend (behaviors
//! L4 to L6, W1 and W2, as `chat/link_io/tests.rs` letters them).

use nym_testkit::backend::{MockBackend, Reply};
use serde_json::Value;

use super::*;
use crate::config::Source;
use crate::test_backend::{ME, backend};

const TYPED: &str = "nym_typed_token";
const FRESH: &str = "nym_fresh_token";
/// 2026-12-20T00:00:00Z, "now" in these tests.
const NOW: i64 = 1_797_724_800;

fn place(backend: &MockBackend, user: &str) -> Place {
    Place {
        api_url: backend.base_url(),
        user_id: user.to_owned(),
    }
}

fn typed() -> Sourced<Secret> {
    Sourced::new(Secret::new(TYPED.to_owned()), Source::Login)
}

/// The one issued in its place, for the same login.
fn fresh() -> Sourced<Secret> {
    Sourced::new(Secret::new(FRESH.to_owned()), Source::Login)
}

/// The listing `GET /me/tokens` gives for the typed token, expiring then.
fn listed(expires_at: &str) -> String {
    let prefix = &sha256_hex(TYPED)[..12];
    format!(
        r#"[{{"token_hash_prefix": "0000aaaa", "expires_at": "2099-01-01T00:00:00"}}, {{"token_hash_prefix": "{prefix}", "label": "bootstrap", "expires_at": "{expires_at}"}}]"#
    )
}

/// A save that succeeds.
fn kept(_: &Secret) -> Result<(), String> {
    Ok(())
}

fn bearer(request: &nym_testkit::backend::RecordedRequest) -> &str {
    request.header("authorization").unwrap_or_default()
}

#[tokio::test]
async fn a_token_is_proven_as_the_named_user_and_the_default_one_acts_as_nobody() {
    let backend = backend();
    let live = prove(&place(&backend, "default"), &typed()).await.unwrap();
    assert_eq!(live.identity.id, "sam");
    assert_eq!(live.token, typed());
    prove(&place(&backend, "robin"), &typed()).await.unwrap();
    let requests = backend.requests();
    let acting: Vec<Option<&str>> = requests
        .iter()
        .filter(|request| request.path == "/me")
        .map(|request| request.header("x-nymeria-act-as"))
        .collect();
    assert_eq!(acting, [None, Some("robin")]);
    // Whether it is a backend is asked first, by nobody: what it is not yet
    // known to be gets no token, no user and no id of this session.
    for request in &requests {
        if request.path == "/health" {
            assert_eq!(request.header("authorization"), None);
            assert_eq!(request.header("x-nymeria-act-as"), None);
            assert_eq!(request.header("x-nymeria-client-id"), None);
        } else {
            assert_eq!(bearer(request), format!("Bearer {TYPED}"));
        }
    }
}

#[tokio::test]
async fn an_address_that_does_not_answer_as_a_backend_never_gets_the_token() {
    for (status, body) in [
        (200, r#"{"hello": 1}"#),
        (200, r#"{"status": "starting"}"#),
        (404, r#"{"detail": "Not Found"}"#),
        (502, "<html>Bad Gateway"),
    ] {
        let other = MockBackend::start();
        other.respond("GET", "/health", Reply::json(status, body));
        other.respond("GET", "/me", Reply::json(200, ME));
        let refusal = prove(&place(&other, "robin"), &typed()).await.unwrap_err();
        assert!(matches!(refusal, Refusal::Unreachable(_)), "{refusal:?}");
        let requests = other.requests();
        assert_eq!(requests.len(), 1, "{requests:?}");
        assert_eq!(requests[0].header("authorization"), None);
    }
}

/// `/reconnect` puts a sentence of its own after it.
#[tokio::test]
async fn a_login_that_cannot_be_asked_with_is_refused_in_a_whole_sentence() {
    let backend = backend();
    let refused = prove(&place(&backend, "sam\u{7}"), &typed()).await;
    let Err(Refusal::Unreachable(said)) = refused else {
        panic!("such a user fits in no request");
    };
    assert_eq!(
        said,
        format!(
            "Cannot use {}: the user id \"sam\\u{{7}}\" holds characters a header cannot carry.",
            backend.base_url()
        )
    );
    assert!(backend.requests().is_empty());
}

#[tokio::test]
async fn a_refused_token_says_why_and_never_the_token() {
    let backend = backend();
    backend.respond(
        "GET",
        "/me",
        Reply::json(401, r#"{"detail": "Token expired"}"#),
    );
    let refusal = prove(&place(&backend, "default"), &typed())
        .await
        .unwrap_err();
    let Refusal::Token {
        status,
        detail,
        message,
    } = &refusal
    else {
        panic!("{refusal:?}");
    };
    assert_eq!((*status, detail.as_str()), (401, "Token expired"));
    assert!(
        message.contains("refused the token for default"),
        "{message}"
    );
    assert!(!format!("{refusal:?}").contains(TYPED));

    // The user acted as is not there: the token's refusal too (Python's
    // `_is_auth_error`), so `/login` asks for another.
    backend.respond(
        "GET",
        "/me",
        Reply::json(404, r#"{"detail": "user not found"}"#),
    );
    let refusal = prove(&place(&backend, "robin"), &typed())
        .await
        .unwrap_err();
    assert!(
        matches!(&refusal, Refusal::Token { status: 404, .. }),
        "{refusal:?}"
    );
    backend.respond("GET", "/me", Reply::json(500, r#"{"detail": "boom"}"#));
    let refusal = prove(&place(&backend, "robin"), &typed())
        .await
        .unwrap_err();
    assert!(matches!(&refusal, Refusal::Unreachable(_)), "{refusal:?}");

    // Not a Nymeria backend, or none: another token would not help.
    backend.respond("GET", "/health", Reply::json(200, r#"{"hello": 1}"#));
    let refusal = prove(&place(&backend, "default"), &typed())
        .await
        .unwrap_err();
    assert!(
        matches!(&refusal, Refusal::Unreachable(text) if text.contains("not as a Nymeria backend")),
        "{refusal:?}"
    );
    let nobody = Place {
        api_url: "http://127.0.0.1:1".to_owned(),
        user_id: "default".to_owned(),
    };
    let refusal = prove(&nobody, &typed()).await.unwrap_err();
    assert!(matches!(refusal, Refusal::Unreachable(_)), "{refusal:?}");
}

#[tokio::test]
async fn a_long_lived_token_is_kept_and_nothing_is_issued() {
    let backend = backend();
    backend.respond(
        "GET",
        "/me/tokens",
        Reply::json(200, listed("2027-03-01T00:00:00+00:00")),
    );
    let live = prove(&place(&backend, "default"), &typed()).await.unwrap();
    let (live, said) = durable(
        &place(&backend, "default"),
        live,
        "nymeria-cli box",
        NOW,
        true,
        kept,
    )
    .await;
    assert_eq!(live.token, typed());
    assert_eq!(said, []);
    assert!(
        backend
            .requests()
            .iter()
            .all(|request| request.method == "GET")
    );
}

#[tokio::test]
async fn a_short_lived_token_is_swapped_for_a_proven_new_one_as_its_owner() {
    let backend = backend();
    backend.respond(
        "GET",
        "/me/tokens",
        Reply::json(200, listed("2026-12-21T09:30:00")),
    );
    backend.respond(
        "POST",
        "/me/tokens",
        Reply::json(
            200,
            format!(r#"{{"raw_token": "{FRESH}", "metadata": {{"token_hash_prefix": "77aa"}}}}"#),
        ),
    );
    // An admin acting as robin: the exchange is the token owner's.
    let at = place(&backend, "robin");
    let live = prove(&at, &typed()).await.unwrap();
    let (live, said) = durable(&at, live, "nymeria-cli box", NOW, true, kept).await;
    assert_eq!(live.token, fresh());
    let [(note, warns)] = said.as_slice() else {
        panic!("{said:?}");
    };
    assert!(!warns);
    assert_eq!(
        note,
        "The token you entered expires 2026-12-21 09:30 UTC, so a long-lived one (label \
         nymeria-cli box) was created and saved in its place."
    );
    let requests = backend.requests();
    let owner_calls: Vec<_> = requests
        .iter()
        .filter(|request| request.path == "/me/tokens")
        .collect();
    assert_eq!(owner_calls.len(), 2);
    assert!(
        owner_calls
            .iter()
            .all(|request| request.header("x-nymeria-act-as").is_none())
    );
    let posted: Value = serde_json::from_slice(&owner_calls[1].body).unwrap();
    assert_eq!(posted, serde_json::json!({"label": "nymeria-cli box"}));
    // The new token was proven, acting as robin, before it was kept.
    let last = requests
        .iter()
        .rev()
        .find(|request| request.path == "/me")
        .unwrap();
    assert_eq!(bearer(last), format!("Bearer {FRESH}"));
    assert_eq!(last.header("x-nymeria-act-as"), Some("robin"));
    assert!(!requests.iter().any(|request| request.method == "DELETE"));
}

#[tokio::test]
async fn an_unreadable_expiry_counts_as_short_lived() {
    let backend = backend();
    backend.respond("GET", "/me/tokens", Reply::json(200, listed("soon")));
    backend.respond(
        "POST",
        "/me/tokens",
        Reply::json(200, format!(r#"{{"raw_token": "{FRESH}"}}"#)),
    );
    let at = place(&backend, "default");
    let live = prove(&at, &typed()).await.unwrap();
    let (live, said) = durable(&at, live, "nymeria-cli box", NOW, true, kept).await;
    assert_eq!(live.token, fresh());
    assert!(said[0].0.contains("has no expiry date nym can read"));
}

#[tokio::test]
async fn a_swap_that_fails_keeps_the_typed_token_warns_and_revokes_what_it_issued() {
    let backend = backend();
    backend.respond(
        "GET",
        "/me/tokens",
        Reply::json(200, listed("2026-12-21T00:00:00Z")),
    );
    backend.respond(
        "POST",
        "/me/tokens",
        Reply::json(200, format!(r#"{{"raw_token": "{FRESH}"}}"#)),
    );
    backend.respond("DELETE", "/me/tokens/*", Reply::json(200, "{}"));
    // The typed token is proven; the new one is refused.
    backend.respond_in_order(
        "GET",
        "/me",
        vec![
            Reply::json(200, ME),
            Reply::json(401, r#"{"detail": "no"}"#),
        ],
    );
    let at = place(&backend, "default");
    let live = prove(&at, &typed()).await.unwrap();
    let (live, said) = durable(&at, live, "nymeria-cli box", NOW, true, kept).await;
    assert_eq!(live.token, typed());
    let [(warning, warns)] = said.as_slice() else {
        panic!("{said:?}");
    };
    assert!(warns);
    assert!(
        warning.starts_with("Could not swap this token for a long-lived one (")
            && warning.ends_with(
                "If it is the 24-hour bootstrap token it will stop working when it expires: run \
                 /account tokens issue now, then /login again with the new token."
            ),
        "{warning}"
    );
    assert!(
        !warning.contains(FRESH) && !warning.contains(TYPED),
        "{warning}"
    );
    let revoked = backend
        .requests()
        .into_iter()
        .find(|request| request.method == "DELETE")
        .expect("the token issued on the way is revoked");
    // No prefix reported: the whole hash addresses it.
    assert_eq!(revoked.path, format!("/me/tokens/{}", sha256_hex(FRESH)));
}

/// The backend of [`a_short_lived_token_is_swapped_for_a_proven_new_one_as_its_owner`],
/// revoking as `revoke` answers.
fn swapping(revoke: u16) -> MockBackend {
    let backend = backend();
    backend.respond(
        "GET",
        "/me/tokens",
        Reply::json(200, listed("2026-12-21T09:30:00")),
    );
    backend.respond(
        "POST",
        "/me/tokens",
        Reply::json(
            200,
            format!(r#"{{"raw_token": "{FRESH}", "metadata": {{"token_hash_prefix": "77aa"}}}}"#),
        ),
    );
    backend.respond("DELETE", "/me/tokens/*", Reply::json(revoke, "{}"));
    backend
}

#[tokio::test]
async fn a_swapped_token_is_kept_or_revoked_never_left_live() {
    // The token kept is the one handed to `keep`; a keep that fails
    // revokes the issued one and the typed token lasts for the session.
    let backend = swapping(200);
    let at = place(&backend, "default");
    let live = prove(&at, &typed()).await.unwrap();
    let mut handed = Vec::new();
    let (live, said) = durable(&at, live, "box", NOW, true, |token: &Secret| {
        handed.push(token.clone());
        Err("The login could not be saved (disk full), so it lasts for this session.".to_owned())
    })
    .await;
    assert_eq!(handed, [fresh().value], "the issued one");
    assert_eq!(live.token, typed());
    assert_eq!(
        said,
        [(
            "The login could not be saved (disk full), so it lasts for this session. The \
             long-lived token created for it was revoked."
                .to_owned(),
            true
        )]
    );
    let revoked: Vec<_> = backend
        .requests()
        .into_iter()
        .filter(|request| request.method == "DELETE")
        .map(|request| (request.path.clone(), bearer(&request).to_owned()))
        .collect();
    assert_eq!(
        revoked,
        [("/me/tokens/77aa".to_owned(), format!("Bearer {TYPED}"))],
        "revoked as its owner"
    );

    // A revoke that fails says how to do it by hand, never the token.
    let backend = swapping(500);
    let at = place(&backend, "default");
    let live = prove(&at, &typed()).await.unwrap();
    let (_, said) = durable(&at, live, "box", NOW, true, |_: &Secret| {
        Err("Not saved.".to_owned())
    })
    .await;
    assert_eq!(
        said,
        [(
            "Not saved. A long-lived token (label box) was created for it and could not be \
             revoked: run /account tokens revoke 77aa."
                .to_owned(),
            true
        )]
    );
    assert!(!format!("{said:?}").contains(FRESH));
}

#[tokio::test]
async fn a_login_that_cannot_be_kept_is_not_swapped_and_says_why() {
    // `swap` false asks the backend nothing; the typed token is handed
    // to `keep`, whose refusal is said.
    let backend = swapping(200);
    let at = place(&backend, "default");
    let live = prove(&at, &typed()).await.unwrap();
    let asked = backend.requests().len();
    let mut handed = Vec::new();
    let (live, said) = durable(&at, live, "box", NOW, false, |token: &Secret| {
        handed.push(token.clone());
        Err("No home.".to_owned())
    })
    .await;
    assert_eq!((live.token, handed), (typed(), vec![typed().value]));
    assert_eq!(said, [("No home.".to_owned(), true)]);
    assert_eq!(backend.requests().len(), asked, "nothing asked");
}

#[tokio::test]
async fn a_token_missing_from_the_list_or_a_list_that_fails_is_kept_with_the_warning() {
    let backend = backend();
    backend.respond(
        "GET",
        "/me/tokens",
        Reply::json(200, r#"[{"token_hash_prefix": "0000"}]"#),
    );
    let at = place(&backend, "default");
    let live = prove(&at, &typed()).await.unwrap();
    let (live, said) = durable(&at, live, "label", NOW, true, kept).await;
    assert_eq!(live.token, typed());
    assert!(
        said[0]
            .0
            .contains("(this token is missing from the account's token list)")
    );

    backend.respond("GET", "/me/tokens", Reply::json(500, "{}"));
    let live = prove(&at, &typed()).await.unwrap();
    let (_, said) = durable(&at, live, "label", NOW, true, kept).await;
    assert!(said[0].0.contains("(HTTP 500)"));
    assert!(
        !backend
            .requests()
            .iter()
            .any(|request| request.method == "POST")
    );
}

#[test]
fn a_secret_never_shows_in_debug_output() {
    let secret = Secret::new(TYPED.to_owned());
    assert_eq!(format!("{secret:?}"), "Secret(<hidden>)");
    let place = Place {
        api_url: "http://localhost:8000".to_owned(),
        user_id: "default".to_owned(),
    };
    let backend_said = Refusal::Token {
        status: 401,
        detail: String::new(),
        message: String::new(),
    };
    let shown = format!("{:?}", (Some(&secret), &place, backend_said));
    assert!(!shown.contains(TYPED), "{shown}");
}

/// SC18: what a request of a running session says when the token has died.
#[test]
fn a_401_says_the_token_was_refused_and_names_login_and_nothing_else_does() {
    let url = "http://localhost:8010";
    let failed = |status: u16, message: &str| {
        let rejection = nym_protocol::Rejection {
            status,
            message: message.to_owned(),
            code: None,
            retry_after: None,
        };
        request_failed(url, &Error::Rejected(rejection))
    };
    // The backend's words are cleaned.
    assert_eq!(
        failed(401, "Invalid \u{1b}API key"),
        "http://localhost:8010 refused the token (HTTP 401: Invalid API key): it has probably \
         expired or been revoked. Run /login in nym with a new one (create one with `nymeria \
         users issue-token <user-id>` on the host)."
    );
    // Only the token's own refusal blames the token.
    for status in [403, 404, 429, 500] {
        assert_eq!(failed(status, "no"), format!("HTTP {status}: no"));
    }
}

#[test]
fn each_refusal_of_a_saved_token_has_its_sentence() {
    let url = "http://localhost:8010";
    assert_eq!(
        saved_token_refused(url, 401, "", "default"),
        "http://localhost:8010 refused the saved token: it has probably expired or been revoked. \
         Paste a new one (create one with `nymeria users issue-token default` on the host)."
    );
    assert_eq!(
        saved_token_refused(url, 404, "user not found", "robin"),
        "http://localhost:8010 refused the saved token (HTTP 404: user not found)."
    );
    assert_eq!(
        saved_token_refused(url, 403, "", "default"),
        "http://localhost:8010 refused the saved token (HTTP 403)."
    );
    assert_eq!(
        saved_token_cancel_note(url, 401, "default"),
        "The saved token is refused by http://localhost:8010: create a new one with `nymeria \
         users issue-token default` on the host."
    );
    assert_eq!(
        saved_token_cancel_note(url, 404, "robin"),
        "The saved token is refused by http://localhost:8010 (HTTP 404)."
    );
}

#[test]
fn a_rejected_tokens_answer_names_the_address_on_one_line() {
    let rejection = nym_protocol::Rejection {
        status: 401,
        message: "no".to_owned(),
        code: None,
        retry_after: None,
    };
    let said = request_failed("http://localhost:8010/a\nb", &Error::Rejected(rejection));
    assert!(
        said.starts_with("http://localhost:8010/a b refused the token (HTTP 401: no): "),
        "{said:?}"
    );
}

#[cfg(unix)]
#[test]
fn the_token_label_has_the_systems_own_name() {
    // Not from a file: macOS has none that holds it, and a shell there
    // exports no `HOSTNAME`.
    let name = std::process::Command::new("uname")
        .arg("-n")
        .output()
        .expect("uname");
    let name = String::from_utf8_lossy(&name.stdout).trim().to_owned();
    assert!(!name.is_empty());
    assert_eq!(super::system_name(), Some(name));
}
