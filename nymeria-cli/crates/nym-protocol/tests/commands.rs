//! The command calls (milestone 3 lane C1, item 1) against the recorded
//! exchanges in `conformance/cli/commands/`: the catalog request, and each
//! line sent byte for byte as typed with the server's recorded answer read
//! back.

use nym_protocol::{Client, ClientConfig, CommandLevel, CommandOutcome, Error};
use nym_testkit::backend::{MockBackend, Reply, corpus_commands_dir};
use serde_json::{Value, json};

fn corpus(name: &str) -> Value {
    let path = corpus_commands_dir().join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

fn client(backend: &MockBackend) -> Client {
    Client::new(ClientConfig {
        token: Some("token-1".to_owned()),
        act_as: Some("user-1".to_owned()),
        ..ClientConfig::new(backend.base_url())
    })
    .unwrap()
}

fn body(request: &nym_testkit::backend::RecordedRequest) -> Value {
    serde_json::from_slice(&request.body).unwrap()
}

#[tokio::test]
async fn the_catalog_is_asked_for_as_the_cli_surface_with_forms() {
    let backend = MockBackend::start();
    let recorded = corpus("catalog-admin.json");
    backend.respond("GET", "/commands", Reply::json(200, recorded.to_string()));
    let entries = client(&backend).commands().await.unwrap();
    assert_eq!(Value::Array(entries), recorded);
    let requests = backend.requests();
    let request = &requests[0];
    assert_eq!(
        (request.method.as_str(), request.path.as_str()),
        ("GET", "/commands")
    );
    assert_eq!(
        request.query.as_deref(),
        Some("actor=user&surface=cli&supports_forms=true")
    );
    assert_eq!(request.header("authorization"), Some("Bearer token-1"));
    assert_eq!(request.header("x-nymeria-act-as"), Some("user-1"));
}

#[tokio::test]
async fn a_catalog_that_is_not_a_list_is_a_protocol_error() {
    let backend = MockBackend::start();
    let client = client(&backend);
    for answer in [r#"{"commands": []}"#, "null", "not json"] {
        backend.respond("GET", "/commands", Reply::json(200, answer));
        let error = client.commands().await.unwrap_err();
        assert!(matches!(error, Error::Protocol(_)), "{answer}: {error:?}");
    }
    backend.respond("GET", "/commands", Reply::json(403, r#"{"detail": "no"}"#));
    assert!(matches!(
        client.commands().await.unwrap_err(),
        Error::Rejected(rejection) if rejection.status == 403
    ));
}

#[tokio::test]
async fn every_recorded_line_is_sent_as_typed_and_its_answer_read() {
    let Value::Array(exchanges) = corpus("exchanges.json") else {
        panic!("exchanges.json is not a list");
    };
    let mut checked = 0;
    for exchange in &exchanges {
        let Some(request) = exchange.get("request").filter(|request| !request.is_null()) else {
            continue;
        };
        if request["path"] != "/commands/execute" {
            continue;
        }
        let response = &exchange["response"]["body"];
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/commands/execute",
            Reply::json(200, response.to_string()),
        );
        let typed = exchange["typed"].as_str().unwrap();
        let thread_id = request["body"]["thread_id"].as_str();
        let outcome = client(&backend)
            .execute_command(typed, thread_id, true)
            .await
            .unwrap();

        let sent = backend.requests();
        assert_eq!(body(&sent[0]), request["body"], "{typed:?}");
        // Byte for byte: the JSON string is exactly the typed text.
        let raw = String::from_utf8(sent[0].body.clone()).unwrap();
        assert!(
            raw.contains(&serde_json::to_string(typed).unwrap()),
            "{raw}"
        );

        assert_eq!(
            outcome.success,
            response["success"].as_bool().unwrap(),
            "{typed:?}"
        );
        assert_eq!(outcome.markdown, response["markdown"].as_str().unwrap());
        assert_eq!(outcome.command, response["command"].as_str().unwrap());
        let level = match response["level"].as_str().unwrap() {
            "info" => CommandLevel::Info,
            "success" => CommandLevel::Success,
            "warning" => CommandLevel::Warning,
            "error" => CommandLevel::Error,
            other => panic!("{other}"),
        };
        assert_eq!(outcome.level, level, "{typed:?}");
        let data = match &response["data"] {
            Value::Null => serde_json::Map::new(),
            Value::Object(data) => data.clone(),
            other => panic!("{other}"),
        };
        assert_eq!(outcome.data, data, "{typed:?}");
        assert_eq!(
            outcome.runs_as_chat(),
            exchange.get("resend_as_chat") == Some(&Value::Bool(true)),
            "{typed:?}"
        );
        checked += 1;
    }
    assert!(checked >= 15, "only {checked} exchanges were sent");
}

#[test]
fn an_answer_is_read_leniently() {
    let read = |text: &str| serde_json::from_str::<CommandOutcome>(text).unwrap();
    let outcome = read("{}");
    assert!(
        outcome.success,
        "absent is a success, as the Python client reads it"
    );
    assert_eq!(outcome, CommandOutcome::default());
    assert!(read(r#"{"success": "no"}"#).success);
    assert!(!read(r#"{"success": false}"#).success);
    let odd = read(r#"{"markdown": 5, "command": null, "level": "loud", "data": [1], "x": 1}"#);
    assert_eq!(
        (odd.markdown.as_str(), odd.command.as_str(), odd.data.len()),
        ("", "", 0)
    );
}

#[test]
fn only_a_refusal_that_names_the_chat_stream_runs_as_chat() {
    let read = |value: Value| serde_json::from_value::<CommandOutcome>(value).unwrap();
    assert!(
        read(json!({"success": false, "data": {"execution_kind": "chat_stream"}})).runs_as_chat()
    );
    assert!(
        !read(json!({"success": true, "data": {"execution_kind": "chat_stream"}})).runs_as_chat()
    );
    assert!(!read(json!({"success": false, "data": {"execution_kind": "command"}})).runs_as_chat());
    assert!(
        !read(json!({"success": false, "data": {"execution_kind": ["chat_stream"]}}))
            .runs_as_chat()
    );
    assert!(!read(json!({"success": false})).runs_as_chat());
}
