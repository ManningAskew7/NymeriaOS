//! The API client against the mock backend, one group per behavior (P1 to
//! P9), then rejoining a turn, the feed and `cli_config` answers.

use std::io::{Read as _, Write as _};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::process::Command;
use std::time::{Duration, Instant};

use nym_protocol::{
    Client, ClientConfig, CommandLevel, Delivery, Error, EventStream, Identity,
    MIN_BACKEND_VERSION, Payload, StopStatus, StreamItem, TurnState, VersionWarning, Withdrawal,
    client_id,
};
use nym_testkit::backend::{EventScript, LiveStream, MockBackend, RecordedRequest, Reply};
use nym_testkit::corpus;
use serde_json::Value;

const OK: &str = r#"{"status": "ok", "version": "0.2.0-beta.8", "configured": true}"#;

fn config(base_url: String) -> ClientConfig {
    ClientConfig {
        token: Some("token-1".to_owned()),
        act_as: Some("user-1".to_owned()),
        ..ClientConfig::new(base_url)
    }
}

fn client(backend: &MockBackend) -> Client {
    Client::new(config(backend.base_url())).unwrap()
}

/// Reads a stream to its end: the items, then how it ended.
async fn drain(stream: &mut EventStream) -> (Vec<StreamItem>, Result<(), Error>) {
    let mut items = Vec::new();
    loop {
        match stream.next().await {
            Ok(Some(item)) => items.push(item),
            Ok(None) => return (items, Ok(())),
            Err(error) => return (items, Err(error)),
        }
    }
}

fn payloads(items: &[StreamItem]) -> Vec<&Payload> {
    items
        .iter()
        .map(|item| match item {
            StreamItem::Payload(payload) => payload,
            StreamItem::Oversized => panic!("no line is oversized here"),
        })
        .collect()
}

fn texts(items: &[StreamItem]) -> Vec<&str> {
    payloads(items)
        .iter()
        .map(|payload| &*payload.text)
        .collect()
}

/// The payload texts of a fixture.
fn fixture_payloads(id: &str) -> Vec<String> {
    corpus::lines(corpus::stream(id).join("stream.jsonl"))
        .into_iter()
        .map(|line| line.payload)
        .collect()
}

fn script(payloads: &[&str]) -> EventScript {
    payloads.iter().fold(EventScript::new(), |script, payload| {
        script.payload(Duration::ZERO, *payload)
    })
}

/// Serves every route the client has, so one test can call them all.
fn serve_everything(backend: &MockBackend, thread_path: &str) {
    backend.respond("GET", "/health", Reply::json(200, OK));
    backend.respond(
        "GET",
        "/threads",
        Reply::json(200, r#"{"threads": [], "total": 0}"#),
    );
    backend.respond("GET", "/thread-teams", Reply::json(200, r#"{"teams": []}"#));
    backend.respond("GET", "/overview", Reply::json(200, "{}"));
    for (method, suffix, body) in [
        ("GET", "history", r#"{"thread_id": "t", "messages": []}"#),
        ("GET", "overview", "{}"),
        (
            "GET",
            "status",
            r#"{"thread_id": "t", "revision": null, "processing": false}"#,
        ),
        (
            "POST",
            "stop",
            r#"{"status": "idle", "restored_prompts": []}"#,
        ),
        ("POST", "rewind", r#"{"status": "ok", "removed": 2}"#),
        ("DELETE", "queue/p%2F1%20x", r#"{"withdrawn": true}"#),
    ] {
        backend.respond(
            method,
            &format!("{thread_path}/{suffix}"),
            Reply::json(200, body),
        );
    }
    backend.respond(
        "POST",
        "/chat",
        Reply::events(script(&[r#"{"type": "done"}"#])),
    );
    backend.respond("GET", "/me", Reply::json(200, r#"{"id": "user-1"}"#));
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(200, r#"{"success": true, "markdown": "", "command": "x"}"#),
    );
}

async fn call_everything(client: &Client, thread_id: &str) {
    client.health().await.unwrap();
    client.threads().await.unwrap();
    client.thread_teams().await.unwrap();
    client.history(thread_id, false).await.unwrap();
    client.overview(thread_id).await.unwrap();
    client.account_overview().await.unwrap();
    client.status(thread_id).await.unwrap();
    assert_eq!(
        client.stop(thread_id).await.unwrap().status,
        StopStatus::Idle
    );
    let (_, end) = drain(&mut client.chat(thread_id, "hi").await.unwrap()).await;
    end.unwrap();
    assert_eq!(client.rewind_to(thread_id, "m-1").await.unwrap(), 2);
    assert_eq!(
        client.withdraw(thread_id, "p/1 x").await.unwrap(),
        Withdrawal::Withdrawn
    );
    client.me().await.unwrap();
    assert!(
        client
            .execute_command("/x", Some(thread_id), false)
            .await
            .unwrap()
            .success
    );
}

fn routes(requests: &[RecordedRequest]) -> Vec<(String, String)> {
    requests
        .iter()
        .map(|request| (request.method.clone(), request.path.clone()))
        .collect()
}

// P1: identity headers.

#[tokio::test]
async fn every_request_carries_token_client_id_user_agent_and_act_as() {
    let backend = MockBackend::start();
    serve_everything(&backend, "/threads/t");
    call_everything(&client(&backend), "t").await;

    let requests = backend.requests();
    assert_eq!(requests.len(), 13, "{:?}", routes(&requests));
    for request in &requests {
        let route = (&request.method, &request.path);
        assert_eq!(
            request.header("authorization"),
            Some("Bearer token-1"),
            "{route:?}"
        );
        assert_eq!(
            request.header("x-nymeria-act-as"),
            Some("user-1"),
            "{route:?}"
        );
        assert_eq!(
            request.header("x-nymeria-client-id"),
            Some(client_id()),
            "{route:?}"
        );
        assert_eq!(
            request.header("user-agent"),
            Some(concat!("nym/", env!("CARGO_PKG_VERSION"))),
            "{route:?}"
        );
    }
}

#[tokio::test]
async fn no_token_and_no_user_send_no_authorization_and_no_act_as() {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, OK));
    for (token, user) in [(None, None), (Some(String::new()), Some(String::new()))] {
        let config = ClientConfig {
            token,
            act_as: user,
            ..ClientConfig::new(backend.base_url())
        };
        Client::new(config).unwrap().health().await.unwrap();
    }
    for request in backend.requests() {
        assert_eq!(request.header("authorization"), None);
        assert_eq!(request.header("x-nymeria-act-as"), None);
        assert_eq!(request.header("x-nymeria-client-id"), Some(client_id()));
    }
}

#[tokio::test]
async fn an_anonymous_client_says_nothing_of_who_asks() {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, OK));
    let config = ClientConfig {
        token: Some("token-1".to_owned()),
        act_as: Some("user-1".to_owned()),
        ..ClientConfig::new(backend.base_url())
    };
    let client = Client::anonymous(config).unwrap();
    client.health().await.unwrap();
    let request = &backend.requests()[0];
    for name in ["authorization", "x-nymeria-act-as", "x-nymeria-client-id"] {
        assert_eq!(request.header(name), None, "{name}");
    }
    assert_eq!(
        request.header("user-agent"),
        Some(concat!("nym/", env!("CARGO_PKG_VERSION")))
    );
}

#[tokio::test]
async fn every_client_in_the_process_sends_the_same_client_id() {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, OK));
    client(&backend).health().await.unwrap();
    client(&backend).health().await.unwrap();
    let ids: Vec<String> = backend
        .requests()
        .iter()
        .map(|request| request.header("x-nymeria-client-id").unwrap().to_owned())
        .collect();
    assert_eq!(ids.len(), 2);
    assert_eq!(ids[0], ids[1]);
    assert!(
        ids[0].len() > 20,
        "a unique id, not a constant label: {}",
        ids[0]
    );
}

#[test]
fn a_token_that_cannot_be_a_header_is_refused_at_construction() {
    let mut config = config("http://127.0.0.1:1".to_owned());
    config.token = Some("line\nbreak".to_owned());
    assert!(matches!(Client::new(config), Err(Error::Invalid(_))));
}

// P2: a path parameter is one percent-encoded segment.

fn percent_decode(segment: &str) -> String {
    let bytes = segment.as_bytes();
    let mut out = Vec::new();
    let mut index = 0;
    while index < bytes.len() {
        if bytes[index] == b'%' {
            let hex = std::str::from_utf8(&bytes[index + 1..index + 3]).unwrap();
            out.push(u8::from_str_radix(hex, 16).unwrap());
            index += 3;
        } else {
            out.push(bytes[index]);
            index += 1;
        }
    }
    String::from_utf8(out).unwrap()
}

#[tokio::test]
async fn a_hostile_thread_id_reaches_the_server_as_one_segment_that_decodes_to_itself() {
    let id = "a/b c?d#e%f/../é";
    let backend = MockBackend::start();
    let encoded = "a%2Fb%20c%3Fd%23e%25f%2F..%2F%C3%A9";
    serve_everything(&backend, &format!("/threads/{encoded}"));
    call_everything(&client(&backend), id).await;

    let requests = backend.requests();
    let threads: Vec<&RecordedRequest> = requests
        .iter()
        .filter(|request| request.path.starts_with("/threads/"))
        .collect();
    assert_eq!(
        threads.len(),
        6,
        "history, overview, status, stop, rewind, withdraw"
    );
    for request in threads {
        let segments: Vec<&str> = request.path.split('/').collect();
        let queue = segments[3] == "queue";
        assert_eq!(
            segments.len(),
            if queue { 5 } else { 4 },
            "one segment for the id: {}",
            request.path
        );
        assert_eq!(percent_decode(segments[2]), id);
        if queue {
            assert_eq!(
                percent_decode(segments[4]),
                "p/1 x",
                "so does the prompt id"
            );
        }
        let expected_query = (segments[3] == "history").then_some("include_internal=false");
        assert_eq!(request.query.as_deref(), expected_query, "{}", request.path);
    }
    let chat = requests
        .iter()
        .find(|request| request.path == "/chat")
        .unwrap();
    let body: Value = serde_json::from_slice(&chat.body).unwrap();
    assert_eq!(body["thread_id"], id, "the chat body carries the id as is");
    let command = requests
        .iter()
        .find(|request| request.path == "/commands/execute")
        .unwrap();
    let body: Value = serde_json::from_slice(&command.body).unwrap();
    assert_eq!(body["thread_id"], id, "so does the command body");
}

#[tokio::test]
async fn dot_segment_and_empty_thread_ids_are_refused_before_anything_is_sent() {
    let backend = MockBackend::start();
    let client = client(&backend);
    for id in ["", ".", ".."] {
        assert!(
            matches!(client.history(id, false).await, Err(Error::Invalid(_))),
            "{id:?}"
        );
        assert!(
            matches!(client.overview(id).await, Err(Error::Invalid(_))),
            "{id:?}"
        );
        assert!(
            matches!(client.status(id).await, Err(Error::Invalid(_))),
            "{id:?}"
        );
        assert!(
            matches!(client.stop(id).await, Err(Error::Invalid(_))),
            "{id:?}"
        );
        let chat = client.chat(id, "hi").await;
        assert!(matches!(chat, Err(Error::Invalid(_))), "{id:?}");
        assert_eq!(chat.err().unwrap().delivery(), Delivery::NotSent);
        let command = client.execute_command("/x", Some(id), false).await;
        assert!(matches!(command, Err(Error::Invalid(_))), "{id:?}");
        assert!(
            matches!(client.rewind_to(id, "m-1").await, Err(Error::Invalid(_))),
            "{id:?}"
        );
        for (thread, prompt) in [(id, "p"), ("t", id)] {
            assert!(
                matches!(
                    client.withdraw(thread, prompt).await,
                    Err(Error::Invalid(_))
                ),
                "{thread:?} {prompt:?}"
            );
        }
    }
    assert!(backend.requests().is_empty());
}

// P3: a refusal gives the status and the server's message.

#[tokio::test]
async fn a_refused_request_gives_its_status_message_and_code() {
    let backend = MockBackend::start();
    let client = client(&backend);
    let cases = [
        (
            401,
            Reply::json(401, r#"{"detail": "Invalid API key"}"#),
            "Invalid API key",
            None,
            true,
        ),
        (
            403,
            Reply::json(403, r#"{"detail": "Act-As requires admin"}"#),
            "Act-As requires admin",
            None,
            true,
        ),
        (
            404,
            Reply::json(
                404,
                r#"{"detail": {"code": "turn_not_found", "message": "No attachable turn."}}"#,
            ),
            "No attachable turn.",
            Some("turn_not_found"),
            false,
        ),
        (
            502,
            Reply::raw(502, "text/html", "<h1>Bad gateway</h1>"),
            "<h1>Bad gateway</h1>",
            None,
            false,
        ),
    ];
    for (status, reply, message, code, auth) in cases {
        backend.respond("GET", "/threads/t/status", reply);
        let Err(Error::Rejected(rejection)) = client.status("t").await else {
            panic!("{status} is a rejection");
        };
        assert_eq!(rejection.status, status);
        assert_eq!(rejection.message, message, "{status}");
        assert_eq!(rejection.code.as_deref(), code, "{status}");
        assert_eq!(rejection.is_auth(), auth, "{status}");
    }
}

// P4: read-only calls never claim.

#[tokio::test]
async fn read_only_calls_only_read_and_never_touch_the_claim_route() {
    let backend = MockBackend::start();
    serve_everything(&backend, "/threads/t");
    let client = client(&backend);
    client.health().await.unwrap();
    client.threads().await.unwrap();
    client.thread_teams().await.unwrap();
    client.history("t", false).await.unwrap();
    client.overview("t").await.unwrap();
    client.account_overview().await.unwrap();
    client.status("t").await.unwrap();
    client.me().await.unwrap();

    let requests = backend.requests();
    assert_eq!(requests.len(), 8);
    for request in &requests {
        assert_eq!(request.method, "GET", "{}", request.path);
        assert!(!request.path.contains("claim"), "{}", request.path);
        assert!(request.body.is_empty(), "{}", request.path);
    }
}

// The account's overview, read while no thread is open.

#[tokio::test]
async fn an_account_overview_is_read_leniently_and_a_backend_without_one_is_no_error() {
    let backend = MockBackend::start();
    let client = client(&backend);
    // The mock answers a route it does not know as the server does: 404.
    assert_eq!(client.account_overview().await.unwrap(), None);

    backend.respond(
        "GET",
        "/overview",
        Reply::json(
            200,
            r#"{
                "backend": {"version": "9.9.9"},
                "threads": {"total_count": 3, "working_count": 1},
                "todos": "unreadable",
                "starters": [{"question": "Q?", "prompt": "P "}, "not one", 5],
                "section_errors": {"todos": "locked"}
            }"#,
        ),
    );
    let overview = client.account_overview().await.unwrap().expect("one");
    assert_eq!(overview.threads["total_count"], 3);
    assert!(overview.todos.is_empty(), "a wrong type reads as none");
    assert_eq!(overview.starters.len(), 1, "what cannot be read is skipped");
    assert_eq!(overview.starters[0]["question"], "Q?");
    assert_eq!(overview.section_errors["todos"], "locked");
    let requests = backend.requests();
    assert_eq!(
        (requests[1].method.as_str(), requests[1].path.as_str()),
        ("GET", "/overview")
    );

    // Any other refusal is one.
    backend.respond(
        "GET",
        "/overview",
        Reply::json(500, r#"{"detail": "overview exploded"}"#),
    );
    let Err(Error::Rejected(rejection)) = client.account_overview().await else {
        panic!("a rejection");
    };
    assert_eq!(rejection.message, "overview exploded");
}

// D18: a thread is claimed on its first send, by one explicit call.

#[tokio::test]
async fn claim_posts_the_terminal_platform_to_the_threads_own_route() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/threads/a%2Fb/claim",
        Reply::json(200, r#"{"owner": "default"}"#),
    );
    let client = client(&backend);
    client.claim("a/b").await.unwrap();

    let requests = backend.requests();
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0].method, "POST");
    assert_eq!(requests[0].path, "/threads/a%2Fb/claim");
    let body: serde_json::Value = serde_json::from_slice(&requests[0].body).unwrap();
    assert_eq!(body, serde_json::json!({"platform": "cli"}));
}

#[tokio::test]
async fn a_refused_claim_is_the_servers_rejection() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/threads/t/claim",
        Reply::json(404, r#"{"detail": "Not found"}"#),
    );
    let Err(Error::Rejected(rejection)) = client(&backend).claim("t").await else {
        panic!("a 404 is a rejection");
    };
    assert_eq!(
        (rejection.status, rejection.message.as_str()),
        (404, "Not found")
    );
}

// P5: streams.

#[tokio::test]
async fn every_corpus_stream_arrives_payload_by_payload_byte_exactly_with_its_seq() {
    let backend = MockBackend::start();
    let client = client(&backend);
    let fixtures = corpus::streams();
    let ids: Vec<&String> = fixtures.iter().map(|fixture| &fixture.id).collect();
    let recorded = fixtures
        .iter()
        .filter(|fixture| fixture.meta["source"] == "recorded")
        .count();
    assert!(recorded >= 3, "at least three recorded fixtures: {ids:?}");

    for fixture in &fixtures {
        let id = &fixture.id;
        let script = EventScript::from_fixture(&fixture.dir).unwrap();
        backend.respond("POST", "/chat", Reply::events(script));
        let (items, end) = drain(&mut client.chat("thread-1", "hi").await.unwrap()).await;
        assert!(end.is_ok(), "{id} ends cleanly: {end:?}");
        let expected: Vec<&str> = fixture.lines.iter().map(|line| &*line.payload).collect();
        assert!(
            texts(&items) == expected,
            "{id}: payload bytes differ from the file"
        );
        for payload in payloads(&items) {
            let parsed: Value = serde_json::from_str(&payload.text).unwrap();
            assert_eq!(
                payload.seq,
                parsed.get("seq").and_then(Value::as_u64),
                "{id}"
            );
        }
    }
}

#[tokio::test]
async fn the_chat_request_is_the_body_and_headers_the_server_reads() {
    let backend = MockBackend::start();
    backend.respond("POST", "/chat", Reply::events(EventScript::new()));
    let mut stream = client(&backend)
        .chat("thread-1", "hello \"you\"")
        .await
        .unwrap();
    assert!(drain(&mut stream).await.1.is_ok());

    let request = &backend.requests()[0];
    assert_eq!(request.header("accept"), Some("text/event-stream"));
    assert_eq!(request.header("content-type"), Some("application/json"));
    let body: Value = serde_json::from_slice(&request.body).unwrap();
    assert_eq!(
        body,
        serde_json::json!({
            "message": "hello \"you\"",
            "thread_id": "thread-1",
            "client": "cli",
            "supports_reclaim_offers": true,
        })
    );
}

#[tokio::test]
async fn seq_is_read_only_from_a_whole_number_seq_field_and_text_is_never_touched() {
    let sent = [
        r#"{"type": "token", "seq": 3}"#,
        r#"{"type": "turn_replay_gap"}"#,
        r#"{"seq": "4"}"#,
        r#"{"seq": -1}"#,
        r#"not json {"seq": 5}"#,
        r#"{"type": "x", "data": {"seq": 9}}"#,
        r#"{"seq": 1, "text": "\u00e9 \ud83d\ude42 é"}"#,
    ];
    let backend = MockBackend::start();
    backend.respond("POST", "/chat", Reply::events(script(&sent)));
    let (items, end) = drain(&mut client(&backend).chat("t", "hi").await.unwrap()).await;
    assert!(end.is_ok());
    assert_eq!(texts(&items), sent);
    let seqs: Vec<Option<u64>> = payloads(&items).iter().map(|payload| payload.seq).collect();
    assert_eq!(seqs, [Some(3), None, None, None, None, None, Some(1)]);
}

#[tokio::test]
async fn a_stream_cut_mid_payload_is_a_transport_failure_and_the_fragment_is_never_handed_out() {
    let backend = MockBackend::start();
    let script = EventScript::from_fixture(corpus::stream("tool-call"))
        .unwrap()
        .cut_after(3, 20);
    backend.respond("POST", "/chat", Reply::events(script));
    let mut stream = client(&backend).chat("t", "hi").await.unwrap();
    let (items, end) = drain(&mut stream).await;

    assert_eq!(texts(&items), &fixture_payloads("tool-call")[..3]);
    assert!(
        matches!(
            end,
            Err(Error::Transport {
                answer_began: true,
                ..
            })
        ),
        "{end:?}"
    );
    assert_eq!(end.unwrap_err().delivery(), Delivery::Answered);
    assert!(
        matches!(stream.next().await, Ok(None)),
        "finished after the failure"
    );
}

#[tokio::test]
async fn a_connection_dropped_between_payloads_is_a_transport_failure() {
    let backend = MockBackend::start();
    let script = EventScript::from_fixture(corpus::stream("plain-reply"))
        .unwrap()
        .drop_after(2);
    backend.respond("POST", "/chat", Reply::events(script));
    let (items, end) = drain(&mut client(&backend).chat("t", "hi").await.unwrap()).await;
    assert_eq!(items.len(), 2);
    assert!(
        matches!(
            end,
            Err(Error::Transport {
                answer_began: true,
                ..
            })
        ),
        "{end:?}"
    );
}

#[tokio::test]
async fn a_clean_end_without_a_terminal_payload_is_still_a_clean_end() {
    let backend = MockBackend::start();
    let sent = [
        r#"{"type": "turn_started", "seq": 1}"#,
        r#"{"type": "response", "seq": 2}"#,
    ];
    backend.respond("POST", "/chat", Reply::events(script(&sent)));
    let (items, end) = drain(&mut client(&backend).chat("t", "hi").await.unwrap()).await;
    assert_eq!(texts(&items), sent);
    assert!(end.is_ok(), "{end:?}");
}

fn idle_client(backend: &MockBackend, idle: Duration) -> Client {
    Client::new(ClientConfig {
        stream_idle: idle,
        ..config(backend.base_url())
    })
    .unwrap()
}

/// One payload, then a silence of `gap`, then another payload.
fn gap_script(gap: Duration) -> EventScript {
    EventScript::new()
        .payload(Duration::ZERO, r#"{"seq": 1}"#)
        .payload(gap, r#"{"seq": 2}"#)
        .delay_scale(1.0)
}

#[tokio::test]
async fn silence_past_the_idle_bound_is_an_idle_timeout() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/chat",
        Reply::events(gap_script(Duration::from_millis(900))),
    );
    let idle = Duration::from_millis(200);
    let started = Instant::now();
    let (items, end) = drain(&mut idle_client(&backend, idle).chat("t", "hi").await.unwrap()).await;
    assert_eq!(texts(&items), [r#"{"seq": 1}"#]);
    assert!(
        matches!(
            end,
            Err(Error::TimedOut {
                after,
                answer_began: true
            }) if after == idle
        ),
        "{end:?}"
    );
    assert!(
        started.elapsed() < Duration::from_millis(800),
        "{:?}",
        started.elapsed()
    );
}

#[tokio::test]
async fn keepalive_comments_reset_the_idle_bound_and_yield_nothing() {
    let backend = MockBackend::start();
    let script = gap_script(Duration::from_millis(1500)).keepalive_every(Duration::from_millis(40));
    backend.respond("POST", "/chat", Reply::events(script));
    let idle = Duration::from_millis(500);
    let (items, end) = drain(&mut idle_client(&backend, idle).chat("t", "hi").await.unwrap()).await;
    assert!(end.is_ok(), "{end:?}");
    assert_eq!(texts(&items), [r#"{"seq": 1}"#, r#"{"seq": 2}"#]);
}

#[tokio::test]
async fn a_held_stream_without_keepalives_times_out_after_its_payloads() {
    let backend = MockBackend::start();
    let script = script(&[r#"{"seq": 1}"#]).hold_open();
    backend.respond("POST", "/chat", Reply::events(script));
    let (items, end) = drain(
        &mut idle_client(&backend, Duration::from_millis(150))
            .chat("t", "hi")
            .await
            .unwrap(),
    )
    .await;
    assert_eq!(items.len(), 1);
    assert!(
        matches!(
            end,
            Err(Error::TimedOut {
                answer_began: true,
                ..
            })
        ),
        "{end:?}"
    );
}

/// A caller in a `select!` loop polls `next` again and again; that must not
/// push the bound out.
#[tokio::test]
async fn polling_again_does_not_extend_the_idle_bound() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/chat",
        Reply::events(gap_script(Duration::from_millis(1500))),
    );
    let mut stream = idle_client(&backend, Duration::from_millis(200))
        .chat("t", "hi")
        .await
        .unwrap();
    assert!(matches!(
        stream.next().await,
        Ok(Some(StreamItem::Payload(_)))
    ));
    let started = Instant::now();
    let outcome = loop {
        if let Ok(outcome) = tokio::time::timeout(Duration::from_millis(30), stream.next()).await {
            break outcome;
        }
    };
    assert!(
        matches!(outcome, Err(Error::TimedOut { .. })),
        "{outcome:?}"
    );
    assert!(
        started.elapsed() < Duration::from_millis(1000),
        "{:?}",
        started.elapsed()
    );
}

#[tokio::test]
async fn a_success_that_is_not_an_event_stream_is_a_protocol_error() {
    let backend = MockBackend::start();
    backend.respond("POST", "/chat", Reply::json(200, r#"{"response": "hi"}"#));
    let outcome = client(&backend).chat("t", "hi").await;
    assert!(matches!(outcome, Err(Error::Protocol(_))), "{outcome:?}");
}

// P6: a refused chat request.

#[tokio::test]
async fn a_refused_chat_gives_the_server_message_and_for_429_the_retry_delay() {
    let capacity = "The server is at its interactive turn limit; your message was not started. \
                    Try again in a moment.";
    let backend = MockBackend::start();
    let client = client(&backend);
    let cases = [
        (
            Reply::json(401, r#"{"detail": "Invalid API key"}"#),
            401,
            "Invalid API key",
            None,
        ),
        (
            Reply::json(403, r#"{"detail": "Act-As requires admin"}"#),
            403,
            "Act-As requires admin",
            None,
        ),
        (
            Reply::json(429, format!(r#"{{"detail": "{capacity}"}}"#))
                .with_header("Retry-After", "10"),
            429,
            capacity,
            Some(Duration::from_secs(10)),
        ),
        (
            Reply::json(429, r#"{"detail": "Too many requests; please slow down."}"#),
            429,
            "Too many requests; please slow down.",
            None,
        ),
    ];
    for (reply, status, message, retry_after) in cases {
        backend.respond("POST", "/chat", reply);
        let Err(Error::Rejected(rejection)) = client.chat("t", "hi").await else {
            panic!("{status} is a rejection");
        };
        assert_eq!(
            (
                rejection.status,
                rejection.message.as_str(),
                rejection.retry_after
            ),
            (status, message, retry_after)
        );
        assert_eq!(rejection.is_auth(), status != 429);
    }
}

// P7: unreachable.

fn closed_port() -> SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.local_addr().unwrap()
}

#[tokio::test]
async fn a_refused_connection_is_unreachable_not_an_answer() {
    let address = closed_port();
    let client = Client::new(config(format!("http://{address}"))).unwrap();
    let health = client.health().await;
    assert!(matches!(health, Err(Error::Unreachable(_))), "{health:?}");
    let chat = client.chat("t", "hi").await;
    assert!(matches!(chat, Err(Error::Unreachable(_))), "{chat:?}");
    assert_eq!(chat.err().unwrap().delivery(), Delivery::NotSent);
}

/// A listener whose accept queue is full drops new connection attempts, so
/// connecting hangs until the connect timeout: no network needed. The queue
/// counts as full after three timeouts in a row, so one slow handshake on a
/// loaded machine does not end the filling early.
#[tokio::test]
async fn a_connect_timeout_is_unreachable() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let mut held = Vec::new();
    let mut timeouts_in_a_row = 0;
    for _ in 0..4096 {
        match TcpStream::connect_timeout(&address, Duration::from_millis(100)) {
            Ok(stream) => {
                held.push(stream);
                timeouts_in_a_row = 0;
            }
            Err(_) => timeouts_in_a_row += 1,
        }
        if timeouts_in_a_row == 3 {
            break;
        }
    }
    assert_eq!(
        timeouts_in_a_row,
        3,
        "the accept queue never filled after {} connections",
        held.len()
    );

    let client = Client::new(ClientConfig {
        connect_timeout: Duration::from_millis(150),
        request_idle: Duration::from_secs(2),
        request_deadline: Duration::from_secs(2),
        ..config(format!("http://{address}"))
    })
    .unwrap();
    let started = Instant::now();
    let health = client.health().await;
    assert!(matches!(health, Err(Error::Unreachable(_))), "{health:?}");
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "{:?}",
        started.elapsed()
    );
}

// P8: tolerance.

#[tokio::test]
async fn unknown_fields_wrong_types_and_unknown_values_do_not_fail_a_response() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads",
        Reply::json(
            200,
            r#"{"threads": [
                {"thread_id": "a", "title": "A", "pinned": true, "platform": "cli",
                 "updated_at": "2000-01-01T00:00:00+00:00", "brand_new": {"x": 1}},
                {"thread_id": "b", "pinned": "yes", "title": null},
                "not a thread",
                {"title": "no id"}
            ], "total": 4, "cursor": "z"}"#,
        ),
    );
    backend.respond(
        "GET",
        "/threads/t/status",
        Reply::json(
            200,
            r#"{"thread_id": "t", "revision": 7, "processing": "maybe",
                "turn": {"turn_id": "u", "state": "paused", "last_seq": -3, "extra": []}}"#,
        ),
    );
    backend.respond(
        "POST",
        "/threads/t/stop",
        Reply::json(
            200,
            r#"{"status": "draining", "held_seconds": "long",
                "restored_prompts": [{"text": "one", "prompt_id": "p"}, 5, {"text": "two"}]}"#,
        ),
    );
    backend.respond(
        "GET",
        "/threads/t/overview",
        Reply::json(
            200,
            r#"{"llm": null, "context": {"total_tokens": 5}, "section_errors": {"mcp": "down"},
                "future_section": {"a": 1}}"#,
        ),
    );
    backend.respond(
        "GET",
        "/thread-teams",
        Reply::json(200, r#"{"teams": [{"id": "x", "thread_ids": "a"}]}"#),
    );
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, r#"{"status": "ok", "version": 5}"#),
    );
    let client = client(&backend);

    let threads = client.threads().await.unwrap();
    assert_eq!(threads.len(), 2, "unreadable rows are skipped: {threads:?}");
    assert_eq!(
        (
            threads[0].thread_id.as_str(),
            threads[0].title.as_str(),
            threads[0].pinned
        ),
        ("a", "A", true)
    );
    assert_eq!(
        threads[0].updated_at.as_deref(),
        Some("2000-01-01T00:00:00+00:00")
    );
    assert_eq!(
        (
            threads[1].thread_id.as_str(),
            threads[1].title.as_str(),
            threads[1].pinned
        ),
        ("b", "", false)
    );

    let status = client.status("t").await.unwrap();
    assert_eq!((status.revision, status.processing), (None, false));
    let turn = status.turn.unwrap();
    assert_eq!(
        (turn.turn_id.as_str(), turn.state, turn.last_seq),
        ("u", TurnState::Other("paused".to_owned()), 0)
    );

    let stop = client.stop("t").await.unwrap();
    assert_eq!(stop.status, StopStatus::Other("draining".to_owned()));
    let restored: Vec<&str> = stop
        .restored_prompts
        .iter()
        .map(|p| p.text.as_str())
        .collect();
    assert_eq!((restored, stop.held_seconds), (vec!["one", "two"], 0.0));

    let overview = client.overview("t").await.unwrap();
    assert!(overview.llm.is_empty());
    assert_eq!(overview.context.get("total_tokens"), Some(&Value::from(5)));
    assert_eq!(
        overview.section_errors.get("mcp").map(String::as_str),
        Some("down")
    );

    let teams = client.thread_teams().await.unwrap();
    assert_eq!((teams[0].id.as_str(), teams[0].thread_ids.len()), ("x", 0));

    let health = client.health().await.unwrap();
    assert!(health.is_ok());
    assert_eq!(health.version, None);
    assert!(!health.configured);
}

#[tokio::test]
async fn a_body_that_is_not_json_is_a_protocol_error() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/health",
        Reply::raw(200, "text/html", "<html>a login page</html>"),
    );
    let health = client(&backend).health().await;
    assert!(matches!(health, Err(Error::Protocol(_))), "{health:?}");
}

// P9: the backend version.

#[tokio::test]
async fn health_returns_the_version_and_an_older_backend_gives_one_warning() {
    let backend = MockBackend::start();
    let client = client(&backend);
    backend.respond(
        "GET",
        "/health",
        Reply::json(
            200,
            r#"{"status": "ok", "version": "0.1.0-beta.2", "configured": true}"#,
        ),
    );
    let older = client.health().await.unwrap();
    assert_eq!(older.version.as_deref(), Some("0.1.0-beta.2"));
    assert!(older.configured);
    assert_eq!(
        older.version_warning(),
        Some(VersionWarning::Older {
            backend: "0.1.0-beta.2".to_owned(),
            minimum: MIN_BACKEND_VERSION,
        })
    );

    backend.respond(
        "GET",
        "/health",
        Reply::json(
            200,
            format!(r#"{{"status": "ok", "version": "{MIN_BACKEND_VERSION}"}}"#),
        ),
    );
    assert_eq!(client.health().await.unwrap().version_warning(), None);
}

// History, from a resume fixture of the corpus.

#[tokio::test]
async fn history_hands_out_each_message_as_the_server_wrote_it() {
    let dir = corpus::stream("resume-thinking-tool");
    let file = std::fs::read_to_string(dir.join("history.json")).unwrap();
    let expected: Value = serde_json::from_str(&file).unwrap();
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::history_fixture(&dir).unwrap(),
    );

    let history = client(&backend).history("thread-1", false).await.unwrap();
    assert_eq!(history.thread_id, "thread-1");
    let messages = expected["messages"].as_array().unwrap();
    assert_eq!(history.messages.len(), messages.len());
    for (raw, message) in history.messages.iter().zip(messages) {
        assert!(
            file.contains(raw.get()),
            "the message text is the server's bytes"
        );
        assert_eq!(&serde_json::from_str::<Value>(raw.get()).unwrap(), message);
    }
    let request = &backend.requests()[0];
    assert_eq!(
        (request.method.as_str(), request.query.as_deref()),
        ("GET", Some("include_internal=false"))
    );
}

// The request lifecycle.

fn bounded_client(backend: &MockBackend, change: impl FnOnce(&mut ClientConfig)) -> Client {
    let mut config = config(backend.base_url());
    change(&mut config);
    Client::new(config).unwrap()
}

const MS: fn(u64) -> Duration = Duration::from_millis;

/// The server holds the answer to a message while it waits for a turn slot,
/// so that wait has its own bound, longer than a stream's silence.
#[tokio::test]
async fn a_chat_answer_may_begin_later_than_the_stream_idle_bound() {
    let backend = MockBackend::start();
    let sent = [r#"{"seq": 1}"#];
    backend.respond("POST", "/chat", Reply::events(script(&sent)).delay(MS(500)));
    let client = bounded_client(&backend, |config| {
        config.stream_idle = MS(100);
        config.chat_response_wait = Duration::from_secs(5);
    });
    let (items, end) = drain(&mut client.chat("t", "hi").await.unwrap()).await;
    assert!(end.is_ok(), "{end:?}");
    assert_eq!(texts(&items), sent);
}

#[tokio::test]
async fn a_chat_answer_that_never_begins_times_out_as_unanswered() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/chat",
        Reply::events(script(&[r#"{"seq": 1}"#])).delay(Duration::from_secs(3)),
    );
    let client = bounded_client(&backend, |config| {
        config.stream_idle = Duration::from_secs(10);
        config.chat_response_wait = MS(200);
    });
    let started = Instant::now();
    let error = client.chat("t", "hello").await.unwrap_err();
    assert!(
        matches!(
            error,
            Error::TimedOut {
                after,
                answer_began: false
            } if after == MS(200)
        ),
        "{error:?}"
    );
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "{:?}",
        started.elapsed()
    );
    assert_eq!(error.delivery(), Delivery::Unanswered);
    let body: Value = serde_json::from_slice(&backend.requests()[0].body).unwrap();
    assert_eq!(
        body["message"], "hello",
        "the server holds the whole message"
    );
}

/// A server or proxy that reads the request and closes without answering:
/// the request may have run, and it is sent once, never again on its own.
#[tokio::test]
async fn a_hang_up_before_any_answer_may_have_delivered_the_request() {
    let backend = MockBackend::start();
    for (method, path) in [
        ("POST", "/chat"),
        ("GET", "/threads/t/status"),
        ("POST", "/commands/execute"),
    ] {
        backend.respond(method, path, Reply::hang_up());
    }
    let client = client(&backend);
    let errors = [
        client.chat("t", "hi").await.unwrap_err(),
        client.status("t").await.unwrap_err(),
        client.execute_command("/x", None, false).await.unwrap_err(),
    ];
    for error in &errors {
        assert!(
            matches!(
                error,
                Error::Transport {
                    answer_began: false,
                    ..
                }
            ),
            "{error:?}"
        );
        assert_eq!(error.delivery(), Delivery::Unanswered, "{error:?}");
    }
    assert_eq!(
        routes(&backend.requests()),
        [
            ("POST".to_owned(), "/chat".to_owned()),
            ("GET".to_owned(), "/threads/t/status".to_owned()),
            ("POST".to_owned(), "/commands/execute".to_owned()),
        ]
    );
}

const MAX_BODY: usize = 32 * 1024 * 1024;

/// A health answer of exactly `size` bytes that reads as healthy.
fn padded_health(size: usize) -> Vec<u8> {
    let mut body = br#"{"status": "ok"}"#.to_vec();
    body.resize(size, b' ');
    body
}

#[tokio::test]
async fn an_answer_over_the_size_limit_is_refused_and_one_at_the_limit_is_read() {
    let backend = MockBackend::start();
    let client = client(&backend);
    let over = padded_health(MAX_BODY + 1);
    for reply in [
        Reply::raw(200, "application/json", over.clone()),
        Reply::raw(200, "application/json", over).chunked(1 << 20, Duration::ZERO),
    ] {
        backend.respond("GET", "/health", reply);
        let health = client.health().await;
        assert!(matches!(health, Err(Error::Protocol(_))), "{health:?}");
    }
    backend.respond(
        "GET",
        "/health",
        Reply::raw(200, "application/json", padded_health(MAX_BODY))
            .chunked(1 << 20, Duration::ZERO),
    );
    assert!(client.health().await.unwrap().is_ok());
}

#[tokio::test]
async fn a_plain_answer_that_never_begins_times_out_after_the_idle_bound() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/health",
        Reply::json(200, OK).delay(Duration::from_secs(2)),
    );
    let client = bounded_client(&backend, |config| config.request_idle = MS(150));
    let started = Instant::now();
    let error = client.health().await.unwrap_err();
    assert!(
        matches!(
            error,
            Error::TimedOut {
                after,
                answer_began: false
            } if after == MS(150)
        ),
        "{error:?}"
    );
    assert!(
        started.elapsed() < Duration::from_secs(1),
        "{:?}",
        started.elapsed()
    );
}

#[tokio::test]
async fn a_plain_answer_that_stalls_times_out_after_the_idle_bound() {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, OK).chunked(8, MS(700)));
    let client = bounded_client(&backend, |config| config.request_idle = MS(150));
    let started = Instant::now();
    let error = client.health().await.unwrap_err();
    assert!(
        matches!(
            error,
            Error::TimedOut {
                after,
                answer_began: true
            } if after == MS(150)
        ),
        "the head arrived, the body did not: {error:?}"
    );
    assert_eq!(error.delivery(), Delivery::Answered);
    assert!(started.elapsed() < MS(600), "{:?}", started.elapsed());
}

#[tokio::test]
async fn a_plain_answer_that_drips_forever_ends_at_the_total_deadline() {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, OK).chunked(1, MS(25)));
    let client = bounded_client(&backend, |config| {
        config.request_idle = MS(300);
        config.request_deadline = MS(500);
    });
    let started = Instant::now();
    let outcome = tokio::time::timeout(Duration::from_secs(5), client.health())
        .await
        .expect("the deadline ends the call");
    assert!(
        matches!(
            outcome,
            Err(Error::TimedOut {
                after,
                answer_began: true
            }) if after == MS(500)
        ),
        "{outcome:?}"
    );
    assert!(
        started.elapsed() < Duration::from_millis(1200),
        "{:?}",
        started.elapsed()
    );
}

#[tokio::test]
async fn a_refusal_whose_body_drips_keeps_its_status_within_the_deadline() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/t/status",
        Reply::json(
            502,
            r#"{"detail": "the gateway timed out talking to the backend"}"#,
        )
        .chunked(1, MS(50)),
    );
    let client = bounded_client(&backend, |config| {
        config.request_idle = MS(300);
        config.request_deadline = MS(500);
    });
    let started = Instant::now();
    let Err(Error::Rejected(rejection)) = client.status("t").await else {
        panic!("a 502 is a rejection");
    };
    assert!(
        started.elapsed() < Duration::from_millis(1500),
        "{:?}",
        started.elapsed()
    );
    assert_eq!(rejection.status, 502);
    assert!(rejection.message.ends_with(" [truncated]"), "{rejection:?}");
}

#[tokio::test]
async fn a_long_refusal_body_is_read_only_in_part() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/t/status",
        Reply::raw(502, "text/html", vec![b'x'; 8 << 20]).chunked(1 << 20, MS(300)),
    );
    let started = Instant::now();
    let Err(Error::Rejected(rejection)) = client(&backend).status("t").await else {
        panic!("a 502 is a rejection");
    };
    assert!(
        started.elapsed() < Duration::from_secs(1),
        "{:?}",
        started.elapsed()
    );
    assert_eq!(
        rejection.message,
        format!("{} [truncated]", "x".repeat(2000))
    );
}

#[test]
fn a_base_url_with_a_user_or_password_is_refused_without_echoing_it() {
    for url in [
        "http://alice:s3cret@127.0.0.1:1",
        "http://alice@127.0.0.1:1",
        "https://:s3cret@example.invalid/prefix",
        "ftp://alice:s3cret@127.0.0.1:1",
    ] {
        let config = config(url.to_owned());
        assert!(!format!("{config:?}").contains("s3cret"), "{config:?}");
        let Err(Error::Invalid(reason)) = Client::new(config) else {
            panic!("{url} is refused");
        };
        assert!(
            !reason.contains("s3cret") && !reason.contains("alice"),
            "{reason}"
        );
    }
}

#[tokio::test]
async fn bounds_of_any_length_never_panic() {
    let backend = MockBackend::start();
    serve_everything(&backend, "/threads/t");
    let client = bounded_client(&backend, |config| {
        config.connect_timeout = Duration::MAX;
        config.request_idle = Duration::MAX;
        config.request_deadline = Duration::MAX;
        config.chat_response_wait = Duration::MAX;
        config.stream_idle = Duration::MAX;
    });
    call_everything(&client, "t").await;
}

/// The cheapest TLS failure to stage: an `https` URL to a server that
/// answers in plain HTTP.
#[tokio::test]
async fn an_https_url_to_a_plain_http_port_is_a_tls_failure() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let address = listener.local_addr().unwrap();
    let server = std::thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut hello = [0; 1024];
        let _ = stream.read(&mut hello);
        let _ = stream.write_all(b"HTTP/1.1 400 Bad Request\r\ncontent-length: 0\r\n\r\n");
    });
    let client = Client::new(config(format!("https://{address}"))).unwrap();
    let error = client.health().await.unwrap_err();
    assert!(matches!(error, Error::Tls(_)), "{error:?}");
    assert_eq!(error.delivery(), Delivery::NotSent);
    server.join().unwrap();
}

#[tokio::test]
async fn me_reads_the_identity_the_token_resolves_to() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/me",
        Reply::json(
            200,
            r#"{"id": "user-1", "email": "a@example.invalid", "display_name": "A",
                "role": "admin", "future": [1]}"#,
        ),
    );
    let identity = client(&backend).me().await.unwrap();
    assert_eq!(
        identity,
        Identity {
            id: "user-1".to_owned(),
            email: "a@example.invalid".to_owned(),
            display_name: "A".to_owned(),
            role: "admin".to_owned(),
        }
    );
    let request = &backend.requests()[0];
    assert_eq!(
        (request.method.as_str(), request.path.as_str()),
        ("GET", "/me")
    );
    assert_eq!(request.header("x-nymeria-act-as"), Some("user-1"));
}

#[tokio::test]
async fn a_command_is_sent_as_the_python_cli_sends_it_and_its_result_read() {
    let backend = MockBackend::start();
    let client = client(&backend);
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(
            200,
            r#"{"success": true, "markdown": "**t**", "command": "thread",
                "level": "warning", "data": {"threads": [1]}}"#,
        ),
    );
    let outcome = client
        .execute_command("/thread list", Some("t"), false)
        .await
        .unwrap();
    assert!(outcome.success);
    assert_eq!(
        (
            outcome.markdown.as_str(),
            outcome.command.as_str(),
            &outcome.level
        ),
        ("**t**", "thread", &CommandLevel::Warning)
    );
    assert_eq!(outcome.data.get("threads"), Some(&serde_json::json!([1])));

    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(
            200,
            r#"{"success": false, "markdown": "no", "command": "model", "data": null}"#,
        ),
    );
    let outcome = client.execute_command("/model", None, true).await.unwrap();
    assert!(!outcome.success);
    assert_eq!(outcome.level, CommandLevel::Info, "the server's default");
    assert!(outcome.data.is_empty());

    let requests = backend.requests();
    let bodies: Vec<Value> = requests
        .iter()
        .map(|request| serde_json::from_slice(&request.body).unwrap())
        .collect();
    assert_eq!(
        bodies,
        [
            serde_json::json!({"command": "/thread list", "thread_id": "t", "source": "cli",
                               "actor": "user", "surface": "cli"}),
            serde_json::json!({"command": "/model", "thread_id": null, "source": "cli",
                               "actor": "user", "surface": "cli", "supports_forms": true}),
        ]
    );
    for request in &requests {
        assert_eq!(request.header("content-type"), Some("application/json"));
    }
}

#[tokio::test]
async fn a_command_may_take_longer_than_a_plain_request() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/commands/execute",
        Reply::json(200, r#"{"success": true, "markdown": "", "command": "x"}"#).delay(MS(600)),
    );
    backend.respond("GET", "/health", Reply::json(200, OK).delay(MS(600)));
    let client = bounded_client(&backend, |config| {
        config.request_idle = MS(100);
        config.request_deadline = MS(200);
    });
    assert!(
        client
            .execute_command("/x", None, false)
            .await
            .unwrap()
            .success
    );
    assert!(matches!(client.health().await, Err(Error::TimedOut { .. })));
}

#[tokio::test]
async fn the_token_never_appears_in_debug_output_or_error_text() {
    const TOKEN: &str = "token-secret-1";
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/health",
        Reply::json(401, r#"{"detail": "Invalid API key"}"#),
    );
    backend.respond(
        "GET",
        "/me",
        Reply::raw(200, "text/html", "<html>login</html>"),
    );
    backend.respond(
        "GET",
        "/threads",
        Reply::json(200, "{}").delay(Duration::from_secs(2)),
    );
    backend.respond("POST", "/chat", Reply::hang_up());
    let with_token = |base_url: String| ClientConfig {
        token: Some(TOKEN.to_owned()),
        request_idle: MS(100),
        ..ClientConfig::new(base_url)
    };
    let config = with_token(backend.base_url());
    let client = Client::new(config.clone()).unwrap();
    let unreachable = Client::new(with_token(format!("http://{}", closed_port()))).unwrap();
    let errors = [
        client.health().await.unwrap_err(),
        client.me().await.unwrap_err(),
        client.threads().await.unwrap_err(),
        client.chat("t", "hi").await.unwrap_err(),
        client
            .execute_command("/x", Some(".."), false)
            .await
            .unwrap_err(),
        unreachable.health().await.unwrap_err(),
    ];
    let mut shown = vec![format!("{config:?}"), format!("{client:?}")];
    for error in &errors {
        shown.push(format!("{error}"));
        shown.push(format!("{error:?}"));
    }
    for text in &shown {
        assert!(!text.contains(TOKEN), "{text}");
    }
    assert!(
        shown[1].contains("authorization"),
        "the header is listed, hidden: {}",
        shown[1]
    );
}

#[tokio::test]
async fn a_redirect_is_an_answer_and_is_not_followed() {
    let elsewhere = MockBackend::start();
    elsewhere.respond("GET", "/health", Reply::json(200, OK));
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/health",
        Reply::json(302, "{}").with_header("Location", &format!("{}/health", elsewhere.base_url())),
    );
    let Err(Error::Rejected(rejection)) = client(&backend).health().await else {
        panic!("a 302 is an answer, not a success");
    };
    assert_eq!(rejection.status, 302);
    assert!(
        elsewhere.requests().is_empty(),
        "nothing, and no token, went there"
    );
}

#[tokio::test]
async fn an_event_stream_content_type_is_matched_without_regard_to_case() {
    let backend = MockBackend::start();
    let sent = [r#"{"seq": 1}"#];
    backend.respond(
        "POST",
        "/chat",
        Reply::events(script(&sent))
            .with_header("Content-Type", "Text/Event-Stream; Charset=UTF-8"),
    );
    let (items, end) = drain(&mut client(&backend).chat("t", "hi").await.unwrap()).await;
    assert!(end.is_ok(), "{end:?}");
    assert_eq!(texts(&items), sent);
}

/// A tool result nested deeper than the JSON parser's recursion limit still
/// gives up its `seq`: the fields before it are skipped, not parsed.
#[tokio::test]
async fn seq_survives_a_payload_nested_deeper_than_the_parser_recursion_limit() {
    let deep = format!(
        r#"{{"type": "tool_result", "data": {}{}, "seq": 42}}"#,
        "[".repeat(200),
        "]".repeat(200)
    );
    let backend = MockBackend::start();
    backend.respond("POST", "/chat", Reply::events(script(&[&deep])));
    let (items, end) = drain(&mut client(&backend).chat("t", "hi").await.unwrap()).await;
    assert!(end.is_ok(), "{end:?}");
    assert_eq!(payloads(&items)[0].seq, Some(42));
    assert_eq!(texts(&items), [deep.as_str()]);
}

// Tests that need a process of their own: the parent runs one `#[ignore]`d
// test of this binary in a child, with the environment it chooses.

fn run_child(test: &str, env: &[(&str, String)]) -> String {
    let mut command = Command::new(std::env::current_exe().unwrap());
    command.args([
        test,
        "--exact",
        "--ignored",
        "--nocapture",
        "--test-threads=1",
    ]);
    for name in [
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
        "REQUEST_METHOD",
    ] {
        command.env_remove(name);
    }
    command.envs(env.iter().map(|(name, value)| (name, value)));
    let output = command.output().unwrap();
    let stdout = String::from_utf8_lossy(&output.stdout).into_owned();
    assert!(
        output.status.success() && stdout.contains("1 passed"),
        "{test} in a child:\n{stdout}\n{}",
        String::from_utf8_lossy(&output.stderr)
    );
    stdout
}

#[tokio::test]
#[ignore = "run in a child process by a_loopback_backend_is_reached_without_the_environment_proxy"]
async fn child_calls_with_an_environment_proxy() {
    let Ok(port) = std::env::var("NYM_TEST_BACKEND_PORT") else {
        return;
    };
    for base_url in [
        format!("http://127.0.0.1:{port}"),
        format!("http://localhost:{port}"),
        "http://backend.invalid".to_owned(),
    ] {
        Client::new(config(base_url))
            .unwrap()
            .health()
            .await
            .unwrap();
    }
}

/// The token must not cross an HTTP proxy in clear text to reach this very
/// machine; any other host still goes through the proxy the environment names.
#[test]
fn a_loopback_backend_is_reached_without_the_environment_proxy() {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, OK));
    let proxy = MockBackend::start();
    proxy.respond("GET", "http://backend.invalid/health", Reply::json(200, OK));
    let port = backend.base_url().rsplit(':').next().unwrap().to_owned();
    run_child(
        "child_calls_with_an_environment_proxy",
        &[
            ("NYM_TEST_BACKEND_PORT", port),
            ("HTTP_PROXY", proxy.base_url()),
            ("http_proxy", proxy.base_url()),
        ],
    );
    let direct = ("GET".to_owned(), "/health".to_owned());
    assert_eq!(routes(&backend.requests()), [direct.clone(), direct]);
    assert_eq!(
        routes(&proxy.requests()),
        [("GET".to_owned(), "http://backend.invalid/health".to_owned())]
    );
}

#[test]
#[ignore = "run in a child process by each_process_has_its_own_client_id"]
fn child_reports_its_client_id() {
    writeln!(std::io::stdout(), "client-id={}", client_id()).unwrap();
}

/// The account feed drops the events whose origin is this id, so two
/// sessions of one account must never share it.
#[test]
fn each_process_has_its_own_client_id() {
    let ids: Vec<String> = (0..2)
        .map(|_| {
            let stdout = run_child("child_reports_its_client_id", &[]);
            stdout
                .lines()
                .find_map(|line| line.split_once("client-id=").map(|(_, id)| id))
                .unwrap()
                .to_owned()
        })
        .collect();
    for id in &ids {
        let hex = id.strip_prefix("nym-").unwrap();
        assert!(
            hex.len() == 32 && hex.bytes().all(|byte| byte.is_ascii_hexdigit()),
            "{id}"
        );
    }
    assert_ne!(ids[0], ids[1]);
    assert!(!ids.iter().any(|id| id == client_id()), "{ids:?}");
}

// Rejoining a turn, the account feed, `cli_config` answers.

#[tokio::test]
async fn attach_asks_for_the_turn_after_the_cursor_and_streams_it() {
    let backend = MockBackend::start();
    let sent = [
        r#"{"type": "turn_attach", "turn_id": "t 1", "state": "live", "last_seq": 9}"#,
        r#"{"type": "response", "content": "rest", "seq": 8}"#,
    ];
    backend.respond(
        "GET",
        "/threads/a%2Fb/turn/stream",
        Reply::events(script(&sent)),
    );
    let client = client(&backend);
    let (items, end) = drain(&mut client.attach("a/b", Some("t 1"), 7).await.unwrap()).await;
    assert!(end.is_ok(), "{end:?}");
    assert_eq!(texts(&items), sent);
    assert_eq!(payloads(&items)[1].seq, Some(8));

    // Without a turn id, or with an empty one, the server picks the turn.
    for turn_id in [None, Some("")] {
        let (_, end) = drain(&mut client.attach("a/b", turn_id, 0).await.unwrap()).await;
        assert!(end.is_ok(), "{end:?}");
    }
    let requests = backend.requests();
    let asked: Vec<(&str, Option<&str>)> = requests
        .iter()
        .map(|request| (request.method.as_str(), request.query.as_deref()))
        .collect();
    assert_eq!(
        asked,
        [
            ("GET", Some("from_seq=7&turn_id=t+1")),
            ("GET", Some("from_seq=0")),
            ("GET", Some("from_seq=0")),
        ]
    );
    for request in &requests {
        assert_eq!(request.header("accept"), Some("text/event-stream"));
        assert_eq!(request.header("authorization"), Some("Bearer token-1"));
        assert_eq!(request.header("x-nymeria-client-id"), Some(client_id()));
        assert!(
            request.body.is_empty(),
            "a read: nothing sent, nothing claimed"
        );
    }
}

#[tokio::test]
async fn a_turn_that_cannot_be_rejoined_is_told_apart_by_404_or_410() {
    let backend = MockBackend::start();
    let client = client(&backend);
    for (status, code) in [(404, "turn_not_found"), (410, "turn_replay_gap")] {
        backend.respond(
            "GET",
            "/threads/t/turn/stream",
            Reply::json(
                status,
                format!(r#"{{"detail": {{"code": "{code}", "message": "Gone."}}}}"#),
            ),
        );
        let Err(Error::Rejected(rejection)) = client.attach("t", Some("u"), 3).await else {
            panic!("{status} is a rejection");
        };
        assert_eq!(
            (rejection.status, rejection.code.as_deref()),
            (status, Some(code))
        );
    }
    // Any other failure is not one of them.
    backend.respond("GET", "/threads/t/turn/stream", Reply::hang_up());
    let hung_up = client.attach("t", Some("u"), 3).await.unwrap_err();
    assert!(matches!(hung_up, Error::Transport { .. }), "{hung_up:?}");
    backend.respond(
        "GET",
        "/threads/t/turn/stream",
        Reply::json(200, r#"{"not": "a stream"}"#),
    );
    let not_a_stream = client.attach("t", Some("u"), 3).await.unwrap_err();
    assert!(
        matches!(not_a_stream, Error::Protocol(_)),
        "{not_a_stream:?}"
    );
    for id in ["", ".", ".."] {
        assert!(matches!(
            client.attach(id, None, 0).await,
            Err(Error::Invalid(_))
        ));
    }
    assert_eq!(backend.requests().len(), 4, "nothing sent for a bad id");
}

#[tokio::test]
async fn the_feed_subscribes_as_this_process_and_names_the_act_as_user() {
    let backend = MockBackend::start();
    let live = LiveStream::new();
    backend.respond("GET", "/autonomous/stream", Reply::live(&live));
    let mut feed = client(&backend).feed().await.unwrap();
    live.send(r#"{"type": "thread_updated", "thread_id": "t", "title": "New"}"#);
    let item = feed.next().await.unwrap();
    assert_eq!(
        item,
        Some(StreamItem::Payload(Payload {
            text: r#"{"type": "thread_updated", "thread_id": "t", "title": "New"}"#.into(),
            seq: None,
        }))
    );
    live.end();
    assert!(matches!(feed.next().await, Ok(None)));

    // Without an act-as user, the token says whose feed it is.
    let own = Client::new(ClientConfig {
        token: Some("token-1".to_owned()),
        ..ClientConfig::new(backend.base_url())
    })
    .unwrap();
    live.end();
    let (_, end) = drain(&mut own.feed().await.unwrap()).await;
    assert!(end.is_ok(), "{end:?}");

    let requests = backend.requests();
    let expected = [
        format!("user_id=user-1&client_id={}", client_id()),
        format!("client_id={}", client_id()),
    ];
    for (request, query) in requests.iter().zip(&expected) {
        assert_eq!(
            (request.method.as_str(), request.path.as_str()),
            ("GET", "/autonomous/stream")
        );
        assert_eq!(request.query.as_deref(), Some(query.as_str()));
        assert_eq!(request.header("accept"), Some("text/event-stream"));
        assert_eq!(request.header("x-nymeria-client-id"), Some(client_id()));
    }
    assert_eq!(requests.len(), 2);
    assert_eq!(requests[0].header("x-nymeria-act-as"), Some("user-1"));
    assert_eq!(requests[1].header("x-nymeria-act-as"), None);
}

#[tokio::test]
async fn the_feed_has_no_length_bound_only_an_idle_one() {
    let backend = MockBackend::start();
    let live = LiveStream::new();
    backend.respond("GET", "/autonomous/stream", Reply::live(&live));
    let client = bounded_client(&backend, |config| {
        config.request_idle = MS(150);
        config.request_deadline = MS(150);
        config.stream_idle = MS(300);
    });
    let mut feed = client.feed().await.unwrap();
    // Steady events for twice the plain deadline: the feed goes on.
    for index in 0..6 {
        live.send(format!(r#"{{"n": {index}}}"#));
        assert!(matches!(
            feed.next().await,
            Ok(Some(StreamItem::Payload(_)))
        ));
        tokio::time::sleep(MS(50)).await;
    }
    // Then silence past the idle bound.
    let started = Instant::now();
    let silent = feed.next().await;
    assert!(
        matches!(silent, Err(Error::TimedOut { after, answer_began: true }) if after == MS(300)),
        "{silent:?}"
    );
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "{:?}",
        started.elapsed()
    );
}

#[tokio::test]
async fn a_dropped_feed_is_a_transport_failure() {
    let backend = MockBackend::start();
    let live = LiveStream::new();
    backend.respond("GET", "/autonomous/stream", Reply::live(&live));
    let mut feed = client(&backend).feed().await.unwrap();
    live.send(r#"{"a": 1}"#);
    live.cut();
    let (items, end) = drain(&mut feed).await;
    assert_eq!(texts(&items), [r#"{"a": 1}"#]);
    assert!(
        matches!(
            end,
            Err(Error::Transport {
                answer_began: true,
                ..
            })
        ),
        "{end:?}"
    );

    backend.respond(
        "GET",
        "/autonomous/stream",
        Reply::json(401, r#"{"detail": "Invalid API key"}"#),
    );
    let Err(Error::Rejected(rejection)) = client(&backend).feed().await else {
        panic!("a 401 is a rejection");
    };
    assert!(rejection.is_auth());
}

#[tokio::test]
async fn a_cli_config_answer_is_posted_as_given_to_the_commands_own_route() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/cli-config/cmd%2F1%20x/result",
        Reply::json(200, r#"{"received": true, "delivered": false}"#),
    );
    let answer = serde_json::json!({
        "ok": false,
        "status": "error",
        "error": "script: refs cannot be pushed \u{e9}",
    });
    client(&backend)
        .cli_config_result("cmd/1 x", &answer)
        .await
        .unwrap();
    let requests = backend.requests();
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0].method, "POST");
    assert_eq!(requests[0].header("content-type"), Some("application/json"));
    assert_eq!(requests[0].header("x-nymeria-act-as"), Some("user-1"));
    let body: Value = serde_json::from_slice(&requests[0].body).unwrap();
    assert_eq!(body, answer);

    // The schema's refusal, and another user's command, are rejections.
    for (status, detail) in [(422, "status: bad value"), (404, "Command not found")] {
        backend.respond(
            "POST",
            "/cli-config/c/result",
            Reply::json(status, format!(r#"{{"detail": "{detail}"}}"#)),
        );
        let Err(Error::Rejected(rejection)) =
            client(&backend).cli_config_result("c", &answer).await
        else {
            panic!("{status} is a rejection");
        };
        assert_eq!(
            (rejection.status, rejection.message.as_str()),
            (status, detail)
        );
    }
    for id in ["", ".", ".."] {
        let refused = client(&backend).cli_config_result(id, &answer).await;
        assert!(
            matches!(&refused, Err(Error::Invalid(reason)) if reason.contains("command id")),
            "{refused:?}"
        );
    }
    assert_eq!(backend.requests().len(), 3, "nothing sent for a bad id");
}

// The calls of the client's own connection and file commands.

#[tokio::test]
async fn a_titled_claim_names_the_new_thread() {
    // `/import` (I3): only the title and the platform go.
    let backend = MockBackend::start();
    backend.respond("POST", "/threads/*/claim", Reply::json(200, "{}"));
    client(&backend)
        .claim_titled("n-1", "Notes \"from\" June")
        .await
        .unwrap();
    let requests = backend.requests();
    assert_eq!(requests[0].path, "/threads/n-1/claim");
    let body: Value = serde_json::from_slice(&requests[0].body).unwrap();
    assert_eq!(
        body,
        serde_json::json!({"title": "Notes \"from\" June", "platform": "cli"})
    );
}

#[tokio::test]
async fn thread_rows_are_kept_whole() {
    // `/export` (E2) writes the open thread's row as the server sent it.
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads",
        Reply::json(
            200,
            r#"{"threads": [{"thread_id": "t", "title": "T", "extra": {"x": [1]}}, 7, "no"]}"#,
        ),
    );
    let rows = client(&backend).thread_rows().await.unwrap();
    assert_eq!(
        rows,
        [serde_json::json!({"thread_id": "t", "title": "T", "extra": {"x": [1]}})]
    );
    backend.respond("GET", "/threads", Reply::json(200, "[]"));
    assert!(client(&backend).thread_rows().await.unwrap().is_empty());
}

#[tokio::test]
async fn the_token_calls_reach_their_routes_and_a_new_token_stays_out_of_debug() {
    // `/login` (L6): list, issue, revoke.
    let backend = MockBackend::start();
    let listed = r#"[{"token_hash_prefix": "ab12cd34", "label": "x", "created_at": "c", "expires_at": "2026-12-21T00:00:00+00:00", "last_used_at": null, "revoked_at": null}, 5]"#;
    backend.respond("GET", "/me/tokens", Reply::json(200, listed));
    let tokens = client(&backend).my_tokens().await.unwrap();
    assert_eq!(tokens.len(), 1, "a row that is not an object is skipped");
    assert_eq!(tokens[0].token_hash_prefix, "ab12cd34");
    assert_eq!(tokens[0].expires_at, "2026-12-21T00:00:00+00:00");
    backend.respond(
        "GET",
        "/me/tokens",
        Reply::json(200, r#"{"tokens": [{"token_hash_prefix": "ff"}]}"#),
    );
    assert_eq!(
        client(&backend).my_tokens().await.unwrap()[0].token_hash_prefix,
        "ff"
    );

    backend.respond(
        "POST",
        "/me/tokens",
        Reply::json(
            200,
            r#"{"raw_token": "nym_fresh_secret", "metadata": {"token_hash_prefix": "9f8e", "expires_at": "2027-06-01T00:00:00+00:00"}}"#,
        ),
    );
    let issued = client(&backend)
        .issue_token("nymeria-cli box")
        .await
        .unwrap();
    assert_eq!(issued.raw_token, "nym_fresh_secret");
    assert_eq!(issued.metadata.token_hash_prefix, "9f8e");
    let shown = format!("{issued:?}");
    assert!(!shown.contains("nym_fresh_secret"), "{shown}");
    assert!(shown.contains("9f8e"), "{shown}");

    backend.respond(
        "DELETE",
        "/me/tokens/*",
        Reply::json(200, r#"{"revoked": true}"#),
    );
    client(&backend).revoke_token("9f/8e").await.unwrap();
    let requests = backend.requests();
    let posted = requests.iter().find(|r| r.method == "POST").unwrap();
    let body: Value = serde_json::from_slice(&posted.body).unwrap();
    assert_eq!(body, serde_json::json!({"label": "nymeria-cli box"}));
    let deleted = requests.iter().find(|r| r.method == "DELETE").unwrap();
    assert_eq!(deleted.path, "/me/tokens/9f%2F8e", "one escaped segment");
    assert!(matches!(
        client(&backend).revoke_token("..").await,
        Err(Error::Invalid(_))
    ));
}

/// Reads a download to its end: the bytes, then how it ended.
async fn read_all(download: &mut nym_protocol::Download) -> (Vec<u8>, Result<(), Error>) {
    let mut bytes = Vec::new();
    loop {
        match download.chunk().await {
            Ok(Some(chunk)) => bytes.extend_from_slice(&chunk),
            Ok(None) => return (bytes, Ok(())),
            Err(error) => return (bytes, Err(error)),
        }
    }
}

#[tokio::test]
async fn a_download_arrives_in_parts_and_stops_at_its_limit() {
    // `/artifacts download` (A2).
    let backend = MockBackend::start();
    let body = vec![b'x'; 300];
    backend.respond(
        "GET",
        "/workspace/download",
        Reply::raw(200, "text/plain", body.clone()).chunked(64, Duration::ZERO),
    );
    let mut download = client(&backend)
        .download("/workspace/a b&c.txt", 1000)
        .await
        .unwrap();
    assert_eq!(download.content_type, "text/plain");
    let (bytes, end) = read_all(&mut download).await;
    assert!(end.is_ok(), "{end:?}");
    assert_eq!(bytes, body);
    let request = backend.requests().pop().unwrap();
    assert_eq!(
        request.query.as_deref(),
        Some("path=%2Fworkspace%2Fa+b%26c.txt")
    );

    // A body that grows past the limit stops there.
    let mut download = client(&backend).download("/w/f", 100).await.unwrap();
    let (bytes, end) = read_all(&mut download).await;
    assert!(bytes.len() <= 100, "{}", bytes.len());
    assert!(
        matches!(&end, Err(Error::Protocol(reason)) if reason == "the file is larger than 100 bytes"),
        "{end:?}"
    );

    // An announced length past it is refused before any of the body.
    backend.respond(
        "GET",
        "/workspace/download",
        Reply::raw(200, "text/plain", vec![b'y'; 3 << 20]),
    );
    let refused = client(&backend).download("/w/f", 2 << 20).await;
    assert!(
        matches!(&refused, Err(Error::Protocol(reason)) if reason == "the file is larger than 2 MB"),
        "{refused:?}"
    );

    // A refusal is the server's.
    backend.respond(
        "GET",
        "/workspace/download",
        Reply::json(403, r#"{"detail": "Not permitted"}"#),
    );
    let refused = client(&backend).download("/w/f", 100).await;
    assert!(
        matches!(&refused, Err(Error::Rejected(rejection)) if rejection.status == 403),
        "{refused:?}"
    );
}

#[test]
fn an_address_is_checked_without_building_a_client() {
    // `/login` (L1): the address rules of `Client::new`, before anything is
    // sent.
    assert_eq!(
        nym_protocol::check_base_url(" http://localhost:8000/ ").unwrap(),
        "http://localhost:8000"
    );
    assert_eq!(
        nym_protocol::check_base_url("https://example.invalid/prefix/").unwrap(),
        "https://example.invalid/prefix"
    );
    for bad in [
        "localhost:8000",
        "ftp://host",
        "http://host/?a=1",
        "http://host/#x",
        "http://user:pw@host",
        "http://user@host",
        "",
    ] {
        let refused = nym_protocol::check_base_url(bad);
        assert!(matches!(refused, Err(Error::Invalid(_))), "{bad:?}");
        assert!(!format!("{refused:?}").contains("pw"), "{bad:?}");
    }
    assert!(nym_protocol::is_loopback_url("http://127.0.0.1:8010"));
    assert!(nym_protocol::is_loopback_url("http://[::1]:8000/x"));
    assert!(!nym_protocol::is_loopback_url("https://example.invalid"));
    assert!(!nym_protocol::is_loopback_url("not a url"));
}

// ----- `localhost` on Windows ------------------------------------------------

#[cfg(windows)]
#[tokio::test]
async fn localhost_is_reached_at_once_where_the_backend_listens_on_ipv4_only() {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, OK));
    let url = backend.base_url().replace("127.0.0.1", "localhost");
    // The fastest of a few, each its own connection: a busy machine slows
    // one, the wait for the other address slowed every one by 300 ms.
    let mut fastest = Duration::MAX;
    for _ in 0..5 {
        let client = Client::new(config(url.clone())).unwrap();
        let asked = Instant::now();
        client.health().await.unwrap();
        fastest = fastest.min(asked.elapsed());
    }
    assert!(fastest < Duration::from_millis(150), "{fastest:?}");
}

#[cfg(windows)]
#[tokio::test]
async fn localhost_still_reaches_a_backend_that_listens_on_ipv6_only() {
    let listener = TcpListener::bind("[::1]:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    std::thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let _ = stream.read(&mut [0; 4096]);
        let length = OK.len();
        write!(
            stream,
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {length}\r\n\r\n{OK}"
        )
        .unwrap();
    });
    let client = Client::new(config(format!("http://localhost:{port}"))).unwrap();
    client.health().await.unwrap();
}
