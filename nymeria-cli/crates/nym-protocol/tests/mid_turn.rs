//! The calls around a running turn, against the mock backend: files sent
//! with a message and never shown (A1), a refusal for them (A7), a message
//! sent while a turn holds the thread (Q1, Q5), withdrawing it (S5, S6),
//! handing it back by a stop (S1), and rewinding (R1 to R3). The letters
//! mark the same behaviors in the session's own tests (`nym-cli`
//! `chat/model/tests/steering.rs`, `attach.rs`, `rewind.rs`).

use std::time::Duration;

use nym_protocol::{
    Attachment, Client, ClientConfig, Delivery, Error, EventStream, StopStatus, StreamItem,
    Withdrawal,
};
use nym_testkit::backend::{
    LiveStream, MockBackend, OMITTED, QueuedStream, RecordedAttachment, Reply,
};
use serde_json::{Value, json};

fn client(backend: &MockBackend) -> Client {
    Client::new(ClientConfig {
        token: Some("token-1".to_owned()),
        request_idle: Duration::from_secs(5),
        ..ClientConfig::new(backend.base_url())
    })
    .unwrap()
}

/// The next payload, as JSON.
async fn next(stream: &mut EventStream) -> Value {
    match stream.next().await {
        Ok(Some(StreamItem::Payload(payload))) => serde_json::from_str(&payload.text).unwrap(),
        other => panic!("a payload, got {other:?}"),
    }
}

async fn ended(stream: &mut EventStream) -> bool {
    matches!(stream.next().await, Ok(None))
}

fn body(backend: &MockBackend, index: usize) -> Value {
    serde_json::from_slice(&backend.requests()[index].body).unwrap()
}

/// Bytes whose base64 and whose text are easy to look for.
const PNG: &[u8] = b"\x89PNG-secret-pixels-0123456789";
const PDF: &[u8] = b"%PDF-1.7 secret-page-text";

fn files() -> Vec<Attachment> {
    vec![
        Attachment::new("image", "image/png", "photo.png", PNG),
        Attachment::new("document", "application/pdf", "my report.pdf", PDF),
    ]
}

/// Every way a file's content could show: raw, its base64, and a long
/// stretch of the base64 (a cut value would still hold one).
fn traces() -> Vec<String> {
    use base64::Engine as _;
    let mut found = Vec::new();
    for file in [PNG, PDF] {
        let encoded = base64::engine::general_purpose::STANDARD.encode(file);
        found.push(String::from_utf8_lossy(file).into_owned());
        found.push(encoded[4..20].to_owned());
        found.push(encoded);
    }
    found
}

// A1: files go with the message, and nothing prints them.

#[tokio::test]
async fn a_message_with_files_sends_them_and_neither_debug_nor_the_log_holds_a_byte() {
    let backend = MockBackend::start();
    backend.respond("POST", "/chat", Reply::events(Default::default()));
    let client = client(&backend);
    let files = files();
    let mut stream = client
        .chat_with_attachments("thread-1", "compare these", &files)
        .await
        .unwrap();
    assert!(ended(&mut stream).await);

    let request = &backend.requests()[0];
    assert_eq!(
        request.attachments,
        [
            RecordedAttachment {
                file_type: "image".to_owned(),
                mime_type: "image/png".to_owned(),
                file_name: "photo.png".to_owned(),
                data_type: "image/png".to_owned(),
                bytes: Some(PNG.len()),
            },
            RecordedAttachment {
                file_type: "document".to_owned(),
                mime_type: "application/pdf".to_owned(),
                file_name: "my report.pdf".to_owned(),
                data_type: "application/pdf".to_owned(),
                bytes: Some(PDF.len()),
            },
        ]
    );
    assert_eq!(
        body(&backend, 0),
        json!({
            "message": "compare these",
            "thread_id": "thread-1",
            "attachments": [
                {"file_type": "image", "data_url": OMITTED, "mime_type": "image/png",
                 "file_name": "photo.png"},
                {"file_type": "document", "data_url": OMITTED, "mime_type": "application/pdf",
                 "file_name": "my report.pdf"},
            ],
            "client": "cli",
            "supports_reclaim_offers": true,
        })
    );

    let shown = [
        format!("{files:?}"),
        format!("{request:?}"),
        String::from_utf8_lossy(&request.body).into_owned(),
    ];
    for text in &shown {
        for trace in traces() {
            assert!(!text.contains(&trace), "{trace:?} in {text}");
        }
    }
    assert!(shown[0].contains("photo.png") && shown[0].contains(&PNG.len().to_string()));
}

#[tokio::test]
async fn no_files_send_no_attachments_key() {
    let backend = MockBackend::start();
    backend.respond("POST", "/chat", Reply::events(Default::default()));
    let client = client(&backend);
    for mut stream in [
        client.chat("t", "hi").await.unwrap(),
        client.chat_with_attachments("t", "hi", &[]).await.unwrap(),
    ] {
        assert!(ended(&mut stream).await);
    }
    for index in 0..2 {
        assert_eq!(body(&backend, index).get("attachments"), None);
        assert!(backend.requests()[index].attachments.is_empty());
    }
}

// A7: the server refuses the files.

#[tokio::test]
async fn a_refusal_for_the_files_is_the_servers_code_and_detail_and_was_not_run() {
    let backend = MockBackend::start();
    let client = client(&backend);
    backend.respond(
        "POST",
        "/chat",
        Reply::attachment_too_large("photo.png", 5_242_880, "model-x"),
    );
    let Err(error) = client.chat_with_attachments("t", "look", &files()).await else {
        panic!("a 413 is an error");
    };
    assert_eq!(error.delivery(), Delivery::Answered);
    let Error::Rejected(rejection) = &error else {
        panic!("a rejection: {error:?}");
    };
    assert_eq!(rejection.status, 413);
    assert_eq!(rejection.code.as_deref(), Some("attachment_too_large"));
    let detail: Value = serde_json::from_str(&rejection.message).unwrap();
    assert_eq!(
        detail,
        json!({"code": "attachment_too_large", "limit_bytes": 5_242_880, "model": "model-x",
               "file_name": "photo.png"})
    );
    let shown = format!("{error} {error:?}");
    for trace in traces() {
        assert!(!shown.contains(&trace), "{trace:?} in {shown}");
    }

    // A proxy's own 413 has no code: its body is the message.
    backend.respond(
        "POST",
        "/chat",
        Reply::raw(413, "text/html", "<h1>413 Request Entity Too Large</h1>"),
    );
    let Err(Error::Rejected(rejection)) = client.chat_with_attachments("t", "look", &files()).await
    else {
        panic!("a 413 is a rejection");
    };
    assert_eq!(
        (rejection.code, rejection.message.as_str()),
        (None, "<h1>413 Request Entity Too Large</h1>")
    );
}

// Q1, Q5: a message sent while a turn holds the thread.

#[tokio::test]
async fn a_message_sent_while_a_turn_holds_the_thread_streams_beside_that_turn() {
    let backend = MockBackend::start();
    let holder = LiveStream::new();
    let queued = QueuedStream::new("thread-1", "prompt-1");
    backend.respond_in_order("POST", "/chat", vec![Reply::live(&holder), queued.reply()]);
    let client = client(&backend);
    let mut turn = client.chat("thread-1", "first").await.unwrap();
    holder.send(
        r#"{"type": "turn_started", "turn_id": "turn-1", "thread_id": "thread-1", "seq": 1}"#,
    );
    assert_eq!(next(&mut turn).await["type"], "turn_started");

    // The turn's stream stays open while the second request is answered.
    let mut second = client.chat("thread-1", "second").await.unwrap();
    queued.receipt(1);
    assert_eq!(next(&mut second).await["type"], "queued");
    let receipt = next(&mut second).await;
    assert_eq!(
        (
            &receipt["type"],
            &receipt["prompt_id"],
            &receipt["queue_thread_id"],
            &receipt["position"],
            receipt.get("seq"),
        ),
        (
            &json!("prompt_queued"),
            &json!("prompt-1"),
            &json!("thread-1"),
            &json!(1),
            None
        )
    );

    // The turn reads it: the holder's stream says so (with its seq), and
    // the second stream mirrors it, then ends.
    holder.send(queued.injection("second", Some(2)));
    let injected = next(&mut turn).await;
    assert_eq!(
        (
            &injected["prompt_ids"],
            &injected["seq"],
            &injected["prompts"][0]["text"]
        ),
        (&json!(["prompt-1"]), &json!(2), &json!("second"))
    );
    queued.injected("second");
    let mirrored = next(&mut second).await;
    assert_eq!(
        (&mirrored["type"], mirrored.get("seq")),
        (&json!("prompt_injected"), None)
    );
    queued.absorbed();
    assert_eq!(next(&mut second).await["type"], "prompt_absorbed");
    assert_eq!(next(&mut second).await["type"], "done");
    assert!(ended(&mut second).await);

    holder.send(r#"{"type": "done", "thread_id": "thread-1", "seq": 3}"#);
    holder.end();
    assert_eq!(next(&mut turn).await["type"], "done");
    assert!(ended(&mut turn).await);
    for index in 0..2 {
        assert_eq!(body(&backend, index).get("attachments"), None);
    }
    assert_eq!(body(&backend, 1)["message"], "second");
}

#[tokio::test]
async fn a_queued_message_can_become_a_turn_of_its_own_on_its_stream() {
    let backend = MockBackend::start();
    let queued = QueuedStream::new("thread-1", "prompt-1");
    backend.respond("POST", "/chat", queued.reply());
    let mut stream = client(&backend).chat("thread-1", "second").await.unwrap();
    queued.receipt(1);
    queued.took_the_thread("turn-2");
    queued.send(r#"{"type": "done", "thread_id": "thread-1", "seq": 2}"#);
    queued.end();
    let types: Vec<Value> = [
        next(&mut stream).await,
        next(&mut stream).await,
        next(&mut stream).await,
        next(&mut stream).await,
    ]
    .iter()
    .map(|payload| payload["type"].clone())
    .collect();
    assert_eq!(types, ["queued", "prompt_queued", "turn_started", "done"]);
    assert!(ended(&mut stream).await);
}

// S5, S6: withdrawing a queued message.

#[tokio::test]
async fn withdraw_tells_withdrawn_from_not_queued_and_any_other_answer_is_an_error() {
    let backend = MockBackend::start();
    let client = client(&backend);
    let path = "/threads/thread-1/queue/prompt-1";

    backend.respond("DELETE", path, Reply::withdrawn());
    assert_eq!(
        client.withdraw("thread-1", "prompt-1").await.unwrap(),
        Withdrawal::Withdrawn
    );
    backend.respond("DELETE", path, Reply::not_queued());
    assert_eq!(
        client.withdraw("thread-1", "prompt-1").await.unwrap(),
        Withdrawal::NotQueued
    );

    let errors = [
        // A backend without the route: the unknown route's 404.
        (Reply::json(404, r#"{"detail": "Not Found"}"#), Some(404)),
        // An unknown user, or any other 404 with a code of its own.
        (
            Reply::json(
                404,
                r#"{"detail": {"code": "user_not_found", "message": "No such user."}}"#,
            ),
            Some(404),
        ),
        // The code alone is not enough: only the route's own 404 counts.
        (
            Reply::json(
                409,
                r#"{"detail": {"code": "prompt_not_queued", "message": "?"}}"#,
            ),
            Some(409),
        ),
        (Reply::json(500, r#"{"detail": "boom"}"#), Some(500)),
        (Reply::hang_up(), None),
    ];
    for (reply, status) in errors {
        backend.respond("DELETE", path, reply);
        let outcome = client.withdraw("thread-1", "prompt-1").await;
        match (&outcome, status) {
            (Err(Error::Rejected(rejection)), Some(status)) => {
                assert_eq!(rejection.status, status);
            }
            (Err(error), None) => assert_eq!(error.delivery(), Delivery::Unanswered),
            _ => panic!("{status:?} is an error: {outcome:?}"),
        }
    }

    let requests = backend.requests();
    assert_eq!(requests.len(), 7);
    for request in &requests {
        assert_eq!(
            (request.method.as_str(), request.path.as_str()),
            ("DELETE", path)
        );
        assert!(request.body.is_empty());
        assert_eq!(request.header("authorization"), Some("Bearer token-1"));
    }
}

#[tokio::test]
async fn withdraw_goes_to_the_queue_thread_with_each_id_one_escaped_segment() {
    let backend = MockBackend::start();
    // A `/` or `%` in an id is the part the URL itself would leave alone.
    backend.respond(
        "DELETE",
        "/threads/other%2Fthread/queue/p%2F1%3F%23%25x",
        Reply::withdrawn(),
    );
    assert_eq!(
        client(&backend)
            .withdraw("other/thread", "p/1?#%x")
            .await
            .unwrap(),
        Withdrawal::Withdrawn
    );
}

#[tokio::test]
async fn a_withdrawal_ends_the_messages_own_stream_as_the_server_does() {
    let backend = MockBackend::start();
    let queued = QueuedStream::new("thread-1", "prompt-1");
    backend.respond("POST", "/chat", queued.reply());
    backend.respond(
        "DELETE",
        "/threads/thread-1/queue/prompt-1",
        queued.withdrawal(),
    );
    let client = client(&backend);
    let mut stream = client.chat("thread-1", "second").await.unwrap();
    queued.receipt(1);
    next(&mut stream).await;
    assert_eq!(next(&mut stream).await["type"], "prompt_queued");

    assert_eq!(
        client.withdraw("thread-1", "prompt-1").await.unwrap(),
        Withdrawal::Withdrawn
    );
    let error = next(&mut stream).await;
    assert_eq!(
        error,
        json!({"type": "error", "code": "withdrawn", "content": "Queued prompt withdrawn.",
               "thread_id": "thread-1"})
    );
    assert_eq!(next(&mut stream).await["type"], "done");
    assert!(ended(&mut stream).await);
}

// S1: a stop hands queued messages back, other users' included.

#[tokio::test]
async fn a_stop_names_each_restored_message_its_prompt_and_its_user() {
    let backend = MockBackend::start();
    let queued = QueuedStream::new("thread-1", "prompt-1");
    backend.respond("POST", "/chat", queued.reply());
    backend.respond(
        "POST",
        "/threads/thread-1/stop",
        Reply::json(
            200,
            json!({"status": "stopping", "thread_id": "thread-1", "restored_prompts": [
                {"text": "second", "prompt_id": "prompt-1", "source_label": "default",
                 "user_id": "user-1", "enqueued_at": 1.5},
                {"text": "theirs", "prompt_id": "prompt-9", "source_label": "bob",
                 "user_id": "bob", "enqueued_at": 2.5},
                {"text": "old backend", "user_id": 7},
            ]})
            .to_string(),
        ),
    );
    let client = client(&backend);
    let mut stream = client.chat("thread-1", "second").await.unwrap();
    queued.receipt(1);
    let stop = client.stop("thread-1").await.unwrap();
    queued.restored();

    assert_eq!(stop.status, StopStatus::Stopping);
    let restored: Vec<(&str, Option<&str>, Option<&str>)> = stop
        .restored_prompts
        .iter()
        .map(|p| {
            (
                p.text.as_str(),
                p.prompt_id.as_deref(),
                p.user_id.as_deref(),
            )
        })
        .collect();
    assert_eq!(
        restored,
        [
            ("second", Some("prompt-1"), Some("user-1")),
            ("theirs", Some("prompt-9"), Some("bob")),
            ("old backend", None, None),
        ]
    );
    next(&mut stream).await;
    next(&mut stream).await;
    let error = next(&mut stream).await;
    assert_eq!(
        (&error["code"], &error["content"]),
        (
            &json!("restored"),
            &json!("Turn stopped; this queued message was returned to you unprocessed.")
        )
    );
    assert_eq!(next(&mut stream).await["type"], "done");
    assert!(ended(&mut stream).await);
}

// R1 to R3: rewinding.

#[tokio::test]
async fn rewind_names_its_message_and_reads_what_was_removed() {
    let backend = MockBackend::start();
    let client = client(&backend);
    backend.respond("POST", "/threads/a%2Fb/rewind", Reply::rewound("a/b", 1, 3));
    assert_eq!(client.rewind_to("a/b", "m-1").await.unwrap(), 3);
    backend.respond(
        "POST",
        "/threads/a%2Fb/rewind",
        Reply::json(200, r#"{"status": "ok", "removed": "many"}"#),
    );
    assert_eq!(
        client.rewind_to("a/b", "m-2").await.unwrap(),
        0,
        "a wrong type reads as none"
    );

    let requests = backend.requests();
    assert_eq!(requests[0].header("content-type"), Some("application/json"));
    assert_eq!(
        body(&backend, 0),
        json!({"to_message_id": "m-1"}),
        "the message alone names the cut: no count of steps"
    );
    assert_eq!(body(&backend, 1), json!({"to_message_id": "m-2"}));
}

#[tokio::test]
async fn a_refused_rewind_is_the_servers_sentence() {
    let backend = MockBackend::start();
    let client = client(&backend);
    let cases = [
        (
            Reply::rewind_busy("user", 12),
            409,
            "Thread is busy (held by 'user' for 12s). Stop the current turn before rewinding.",
        ),
        (
            Reply::rewind_target_gone(),
            404,
            "Rewind target not found in thread state. It may have been removed by compaction; \
             refresh the conversation and try again.",
        ),
    ];
    for (reply, status, sentence) in cases {
        backend.respond("POST", "/threads/t/rewind", reply);
        let Err(Error::Rejected(rejection)) = client.rewind_to("t", "m-1").await else {
            panic!("{status} is a rejection");
        };
        assert_eq!(
            (rejection.status, rejection.message.as_str()),
            (status, sentence)
        );
    }
}
