//! `/login`'s proof and token exchange against the mock backend (behaviors
//! L4 to L6, W1 and W2 of the lane report).

use nym_testkit::backend::{MockBackend, Reply};
use serde_json::Value;

use super::*;

const HEALTH: &str = r#"{"status": "ok", "version": "0.2.0-beta.8"}"#;
const ME: &str =
    r#"{"id": "sam", "email": "sam@example.com", "display_name": "Sam", "role": "admin"}"#;
const TYPED: &str = "nym_typed_token";
const FRESH: &str = "nym_fresh_token";
/// 2026-12-20T00:00:00Z, "now" in these tests.
const NOW: i64 = 1_797_724_800;

fn backend() -> MockBackend {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, HEALTH));
    backend.respond("GET", "/me", Reply::json(200, ME));
    backend
}

fn place(backend: &MockBackend, user: &str) -> Place {
    Place {
        api_url: backend.base_url(),
        user_id: user.to_owned(),
    }
}

fn typed() -> Secret {
    Secret::new(TYPED.to_owned())
}

/// The listing `GET /me/tokens` gives for the typed token, expiring then.
fn listed(expires_at: &str) -> String {
    let prefix = &sha256_hex(TYPED)[..12];
    format!(
        r#"[{{"token_hash_prefix": "0000aaaa", "expires_at": "2099-01-01T00:00:00"}}, {{"token_hash_prefix": "{prefix}", "label": "bootstrap", "expires_at": "{expires_at}"}}]"#
    )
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
    assert!(
        requests
            .iter()
            .all(|request| bearer(request) == format!("Bearer {TYPED}"))
    );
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
    let (live, said) = durable(&place(&backend, "default"), live, "nymeria-cli box", NOW).await;
    assert_eq!(live.token, typed());
    assert_eq!(said, None);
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
    let (live, said) = durable(&at, live, "nymeria-cli box", NOW).await;
    assert_eq!(live.token, Secret::new(FRESH.to_owned()));
    let (note, warns) = said.unwrap();
    assert!(!warns);
    assert_eq!(
        note,
        "The token you entered expires 2026-12-21 09:30 UTC, so a long-lived CLI token (label \
         nymeria-cli box) was issued and saved instead."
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
    let (live, said) = durable(&at, live, "nymeria-cli box", NOW).await;
    assert_eq!(live.token, Secret::new(FRESH.to_owned()));
    assert!(
        said.unwrap()
            .0
            .contains("has an expiry this CLI could not read")
    );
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
    let (live, said) = durable(&at, live, "nymeria-cli box", NOW).await;
    assert_eq!(live.token, typed());
    let (warning, warns) = said.unwrap();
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
    let (live, said) = durable(&at, live, "label", NOW).await;
    assert_eq!(live.token, typed());
    assert!(
        said.unwrap()
            .0
            .contains("(this token is missing from the account's token list)")
    );

    backend.respond("GET", "/me/tokens", Reply::json(500, "{}"));
    let live = prove(&at, &typed()).await.unwrap();
    let (_, said) = durable(&at, live, "label", NOW).await;
    assert!(said.unwrap().0.contains("(HTTP 500)"));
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

#[test]
fn the_saved_token_refusals_read_as_the_python_clients() {
    let url = "http://localhost:8010";
    assert_eq!(
        saved_token_refused(url, 401, "", "default"),
        "The saved token was rejected by http://localhost:8010: it has probably expired or been \
         revoked. Paste a new one (mint one on the host with `nymeria users issue-token \
         default`)."
    );
    assert_eq!(
        saved_token_refused(url, 403, "admin only", "robin"),
        "http://localhost:8010 refused the saved token for robin (admin only). Enter a token for \
         that account."
    );
    assert_eq!(
        saved_token_refused(url, 500, "boom", "default"),
        "http://localhost:8010 did not accept the saved token (HTTP 500: boom)."
    );
    assert_eq!(
        saved_token_cancel_note(url, 401, "default"),
        "The saved token no longer works for http://localhost:8010; mint a new one on the host \
         with `nymeria users issue-token default`."
    );
    assert_eq!(
        saved_token_cancel_note(url, 403, "robin"),
        "The saved token was not accepted by http://localhost:8010 (HTTP 403)."
    );
}
