//! The calls milestone 5 adds (plan-m5 decision 9, P1 to P3, W3): prompts
//! listed and answered over REST, and the history with hidden anchors.

use nym_protocol::{Client, ClientConfig, Error, Resolution};
use nym_testkit::backend::{MockBackend, Reply};
use serde_json::{Value, json};

fn client(backend: &MockBackend) -> Client {
    Client::new(ClientConfig {
        token: Some("token-1".to_owned()),
        ..ClientConfig::new(backend.base_url())
    })
    .unwrap()
}

fn body(backend: &MockBackend) -> Value {
    let requests = backend.requests();
    serde_json::from_slice(&requests.last().expect("a request").body).unwrap()
}

#[tokio::test]
async fn a_hook_approval_is_answered_at_its_exact_id_with_a_typed_body() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/hooks/approvals/*/resolve",
        Reply::json(
            200,
            r#"{"ok": true, "record_id": "a/b c", "decision": "approved"}"#,
        ),
    );
    let client = client(&backend);
    assert_eq!(
        client
            .resolve_hook_approval("a/b c", true, None)
            .await
            .unwrap(),
        Resolution::Resolved
    );
    let request = &backend.requests()[0];
    assert_eq!(
        (request.method.as_str(), request.path.as_str()),
        ("POST", "/hooks/approvals/a%2Fb%20c/resolve"),
        "the id is one escaped segment"
    );
    assert_eq!(
        body(&backend),
        json!({"approved": true}),
        "no note unless given"
    );
    client
        .resolve_hook_approval("r-1", false, Some("not now"))
        .await
        .unwrap();
    assert_eq!(
        body(&backend),
        json!({"approved": false, "note": "not now"})
    );
}

#[tokio::test]
async fn a_model_swap_is_answered_with_its_hold() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/llm/fallback-approvals/*/resolve",
        Reply::json(200, r#"{"record_id": "r-1", "outcome": "approved"}"#),
    );
    let client = client(&backend);
    let answers = [
        (
            true,
            Some(0),
            false,
            json!({"approved": true, "hold_seconds": 0, "hold_permanent": false}),
        ),
        (
            true,
            Some(7200),
            false,
            json!({"approved": true, "hold_seconds": 7200, "hold_permanent": false}),
        ),
        (
            true,
            None,
            true,
            json!({"approved": true, "hold_permanent": true}),
        ),
        (
            false,
            None,
            false,
            json!({"approved": false, "hold_permanent": false}),
        ),
    ];
    for (approved, hold, permanent, expected) in answers {
        assert_eq!(
            client
                .resolve_fallback_approval("r-1", approved, hold, permanent, None)
                .await
                .unwrap(),
            Resolution::Resolved
        );
        assert_eq!(body(&backend), expected);
    }
    assert!(
        backend
            .requests()
            .iter()
            .all(|request| request.path == "/llm/fallback-approvals/r-1/resolve")
    );
}

#[tokio::test]
async fn a_prompt_gone_or_stale_is_an_answer_and_any_other_refusal_an_error() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/hooks/approvals/gone/resolve",
        Reply::json(404, r#"{"detail": "Approval not found"}"#),
    );
    backend.respond(
        "POST",
        "/hooks/approvals/stale/resolve",
        Reply::json(409, r#"{"detail": "This approval is no longer pending."}"#),
    );
    backend.respond(
        "POST",
        "/llm/fallback-approvals/gone/resolve",
        Reply::json(404, r#"{"detail": "Fallback prompt not found"}"#),
    );
    backend.respond(
        "POST",
        "/llm/fallback-approvals/stale/resolve",
        Reply::json(409, r#"{"detail": "no longer pending"}"#),
    );
    backend.respond(
        "POST",
        "/hooks/approvals/bad/resolve",
        Reply::json(422, r#"{"detail": [{"msg": "too long"}]}"#),
    );
    let client = client(&backend);
    for (id, expected) in [("gone", Resolution::Gone), ("stale", Resolution::Stale)] {
        assert_eq!(
            client.resolve_hook_approval(id, true, None).await.unwrap(),
            expected
        );
        assert_eq!(
            client
                .resolve_fallback_approval(id, true, None, false, None)
                .await
                .unwrap(),
            expected
        );
    }
    let refused = client.resolve_hook_approval("bad", true, None).await;
    assert!(
        matches!(&refused, Err(Error::Rejected(rejection)) if rejection.status == 422),
        "{refused:?}"
    );
    assert!(matches!(
        client.resolve_hook_approval("..", true, None).await,
        Err(Error::Invalid(_))
    ));
}

#[tokio::test]
async fn waiting_prompts_are_listed_leniently() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/hooks/approvals",
        Reply::json(
            200,
            r#"{"approvals": [{"record_id": "r-1", "tool_name": "bash"}, 5, "x", {"record_id": "r-2"}]}"#,
        ),
    );
    backend.respond(
        "GET",
        "/llm/fallback-approvals",
        Reply::json(200, r#"{"approvals": null}"#),
    );
    let client = client(&backend);
    let hooks = client.hook_approvals().await.unwrap();
    assert_eq!(
        hooks,
        [
            json!({"record_id": "r-1", "tool_name": "bash"}),
            json!({"record_id": "r-2"})
        ]
    );
    assert_eq!(
        client.fallback_approvals().await.unwrap(),
        Vec::<Value>::new()
    );
}

#[tokio::test]
async fn the_history_with_anchors_asks_for_hidden_stubs_without_internal_entries() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/t%2F1/history",
        Reply::json(
            200,
            r#"{"thread_id": "t/1", "messages": [{"id": "t-1", "role": "user", "hidden": true, "content": "", "message_id": "w-1"}]}"#,
        ),
    );
    let history = client(&backend).history_with_anchors("t/1").await.unwrap();
    assert_eq!(history.messages.len(), 1);
    let request = &backend.requests()[0];
    assert_eq!(
        request.query.as_deref(),
        Some("include_internal=false&include_hidden_anchors=true")
    );
}
