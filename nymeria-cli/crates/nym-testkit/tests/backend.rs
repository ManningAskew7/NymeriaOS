//! T1: the mock backend serves corpus fixtures byte-exactly as SSE, honors
//! scaled delays, records every request, can drop the connection after N
//! lines, and answers any route with a scripted status and body. Checked
//! with a raw HTTP/1.1 client, so what is asserted is the bytes on the wire.
//! Milestone 2 adds replies in order, the turn replay, and live streams.

use std::io::{BufRead, BufReader, ErrorKind, Read, Write};
use std::net::TcpStream;
use std::time::{Duration, Instant};

use nym_testkit::backend::{
    EventScript, LiveStream, MockBackend, OMITTED, Reply, corpus_stream, corpus_streams_dir,
};

struct Connection {
    reader: BufReader<TcpStream>,
}

#[derive(Debug)]
struct Response {
    status: u16,
    headers: Vec<(String, String)>,
    body: Vec<u8>,
    /// A chunked body ended with its last chunk (or a sized body arrived
    /// whole); false when the connection closed first.
    complete: bool,
    /// The size of each chunk of a chunked body, the last one left out.
    chunks: Vec<usize>,
}

impl Response {
    fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(found, _)| found.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.as_str())
    }
}

impl Connection {
    fn open(backend: &MockBackend) -> Self {
        let address = backend.base_url().trim_start_matches("http://").to_owned();
        let stream = TcpStream::connect(address).expect("connect to the mock backend");
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .expect("set a read timeout");
        Self {
            reader: BufReader::new(stream),
        }
    }

    fn send(&mut self, method: &str, target: &str, headers: &[(&str, &str)], body: &[u8]) {
        let mut request = format!("{method} {target} HTTP/1.1\r\nhost: mock\r\n");
        for (name, value) in headers {
            request.push_str(&format!("{name}: {value}\r\n"));
        }
        request.push_str(&format!("content-length: {}\r\n\r\n", body.len()));
        let stream = self.reader.get_mut();
        stream
            .write_all(request.as_bytes())
            .expect("write the head");
        stream.write_all(body).expect("write the body");
    }

    fn line(&mut self) -> Option<String> {
        let mut line = String::new();
        match self.reader.read_line(&mut line) {
            Ok(0) | Err(_) => None,
            Ok(_) => Some(line.trim_end_matches("\r\n").to_owned()),
        }
    }

    fn response(&mut self) -> Response {
        let status_line = self.line().expect("a status line");
        let status = status_line
            .split(' ')
            .nth(1)
            .and_then(|code| code.parse().ok())
            .expect("a status code");
        let mut headers = Vec::new();
        while let Some(line) = self.line() {
            if line.is_empty() {
                break;
            }
            let (name, value) = line.split_once(':').expect("a header line");
            headers.push((name.trim().to_owned(), value.trim().to_owned()));
        }
        let mut response = Response {
            status,
            headers,
            body: Vec::new(),
            complete: false,
            chunks: Vec::new(),
        };
        if let Some(length) = response.header("content-length") {
            let mut body = vec![0; length.parse().expect("a length")];
            self.reader.read_exact(&mut body).expect("the whole body");
            response.body = body;
            response.complete = true;
            return response;
        }
        assert_eq!(response.header("transfer-encoding"), Some("chunked"));
        while let Some(size) = self.line() {
            let size = usize::from_str_radix(&size, 16).expect("a chunk size");
            let mut data = vec![0; size + 2];
            if self.reader.read_exact(&mut data).is_err() {
                // The connection closed inside a chunk.
                return response;
            }
            if size == 0 {
                response.complete = true;
                return response;
            }
            response.body.extend_from_slice(&data[..size]);
            response.chunks.push(size);
        }
        response
    }
}

/// The frames a fixture must produce, taken from the file the way the corpus
/// README defines it: the bytes after `"data":` up to the line's final `}`.
fn expected_frames(id: &str) -> Vec<u8> {
    let text = std::fs::read_to_string(corpus_stream(id).join("stream.jsonl")).unwrap();
    let mut body = Vec::new();
    for line in text.lines() {
        let start = line.find("\"data\":").expect("a data key") + "\"data\":".len();
        let payload = line[start..].strip_suffix('}').expect("a closing brace");
        body.extend_from_slice(format!("data: {payload}\n\n").as_bytes());
    }
    body
}

fn fixture_ids() -> Vec<String> {
    let mut ids: Vec<String> = std::fs::read_dir(corpus_streams_dir())
        .expect("the corpus directory")
        .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
        .collect();
    ids.sort();
    ids
}

fn chat(backend: &MockBackend) -> (Response, Duration) {
    let started = Instant::now();
    let mut connection = Connection::open(backend);
    connection.send("POST", "/chat", &[], b"{}");
    let response = connection.response();
    (response, started.elapsed())
}

#[test]
fn every_corpus_fixture_is_served_byte_exactly_as_sse_frames() {
    let ids = fixture_ids();
    assert!(ids.len() >= 14, "the corpus has its fixtures: {ids:?}");
    let backend = MockBackend::start();
    for id in ids {
        let script = EventScript::from_fixture(corpus_stream(&id)).unwrap();
        backend.respond("POST", "/chat", Reply::events(script));
        let (response, _) = chat(&backend);
        assert_eq!(response.status, 200, "{id}");
        assert_eq!(
            response.header("content-type"),
            Some("text/event-stream; charset=utf-8"),
            "{id}"
        );
        assert!(response.complete, "{id} ends with the last chunk");
        assert!(
            response.body == expected_frames(&id),
            "{id}: served bytes differ from the fixture"
        );
    }
}

#[test]
fn recorded_delays_are_multiplied_by_the_scale() {
    let script = || {
        EventScript::new()
            .payload(Duration::from_millis(200), "{}")
            .payload(Duration::from_millis(200), "{}")
            .payload(Duration::from_millis(200), "{}")
    };
    let backend = MockBackend::start();

    backend.respond("POST", "/chat", Reply::events(script()));
    let (_, instant) = chat(&backend);
    assert!(
        instant < Duration::from_millis(300),
        "scale 0 is instant, not 600 ms: {instant:?}"
    );

    backend.respond("POST", "/chat", Reply::events(script().delay_scale(0.5)));
    let (response, halved) = chat(&backend);
    assert!(response.complete);
    assert!(
        halved >= Duration::from_millis(300) && halved < Duration::from_millis(550),
        "three 200 ms gaps at scale 0.5: {halved:?}"
    );

    let fixture = EventScript::from_fixture(corpus_stream("plain-reply")).unwrap();
    backend.respond("POST", "/chat", Reply::events(fixture.delay_scale(0.1)));
    let (_, scaled) = chat(&backend);
    // plain-reply records 1445 ms of gaps.
    assert!(
        scaled >= Duration::from_millis(144) && scaled < Duration::from_millis(700),
        "the fixture's own delays, scaled: {scaled:?}"
    );
}

#[test]
fn every_request_is_recorded_with_method_path_query_headers_and_body() {
    let backend = MockBackend::start();
    let mut connection = Connection::open(&backend);
    connection.send(
        "POST",
        "/threads/a%2Fb/history?include_internal=false&x=%20",
        &[("Authorization", "Bearer t"), ("X-Custom", " spaced ")],
        b"{\"k\": 1}",
    );
    assert_eq!(connection.response().status, 404);
    connection.send("GET", "/health", &[], b"");
    connection.response();

    let requests = backend.requests();
    assert_eq!(requests.len(), 2);
    let first = &requests[0];
    assert_eq!(first.method, "POST");
    assert_eq!(first.path, "/threads/a%2Fb/history");
    assert_eq!(first.query.as_deref(), Some("include_internal=false&x=%20"));
    assert_eq!(first.header("authorization"), Some("Bearer t"));
    assert_eq!(first.header("x-custom"), Some("spaced"));
    assert!(first.headers.iter().any(|(name, _)| name == "x-custom"));
    assert_eq!(first.body, b"{\"k\": 1}");
    assert_eq!(
        (requests[1].method.as_str(), requests[1].path.as_str()),
        ("GET", "/health")
    );
    assert_eq!(requests[1].query, None);
}

#[test]
fn a_bodys_files_are_summed_up_and_never_logged_whatever_their_shape() {
    let backend = MockBackend::start();
    let mut connection = Connection::open(&backend);
    let body = serde_json::json!({
        "message": "m",
        "attachments": [
            {"file_type": "image", "data_url": "data:image/png;base64,c2VjcmV0", "mime_type": "image/png", "file_name": "a.png"},
            {"file_type": "document", "data_url": "data:text/plain;base64,c2VjcmV0!!", "mime_type": "text/plain", "file_name": "b.txt"},
            {"file_type": "document", "data_url": "c2VjcmV0 as plain text"},
            {"file_type": "image", "data_url": 7},
            {"file_type": "image"},
            "c2VjcmV0",
        ],
        "thread_id": "t",
    });
    connection.send("POST", "/chat", &[], body.to_string().as_bytes());
    assert_eq!(connection.response().status, 404);

    let request = &backend.requests()[0];
    let summary: Vec<(&str, &str, &str, &str, Option<usize>)> = request
        .attachments
        .iter()
        .map(|a| {
            (
                a.file_type.as_str(),
                a.mime_type.as_str(),
                a.file_name.as_str(),
                a.data_type.as_str(),
                a.bytes,
            )
        })
        .collect();
    assert_eq!(
        summary,
        [
            ("image", "image/png", "a.png", "image/png", Some(6)),
            ("document", "text/plain", "b.txt", "text/plain", None),
            ("document", "", "", "", None),
            ("image", "", "", "", None),
            ("image", "", "", "", None),
        ]
    );
    let logged: serde_json::Value = serde_json::from_slice(&request.body).unwrap();
    let urls: Vec<&serde_json::Value> = logged["attachments"]
        .as_array()
        .unwrap()
        .iter()
        .map(|item| &item["data_url"])
        .collect();
    let omitted = serde_json::Value::from(OMITTED);
    assert_eq!(
        urls,
        [
            &omitted,
            &omitted,
            &omitted,
            &omitted,
            &serde_json::Value::Null,
            &serde_json::Value::Null
        ],
        "every data URL is gone and none was added"
    );
    assert_eq!(logged["message"], "m");
    // Only a bare string that is not an attachment object stays as sent.
    let text = format!("{request:?} {}", String::from_utf8_lossy(&request.body));
    assert_eq!(text.matches("c2VjcmV0").count(), 1, "{text}");
}

#[test]
fn any_route_answers_its_scripted_status_headers_and_body() {
    let backend = MockBackend::start();
    let body = r#"{"detail": {"code": "x", "message": "y"}}"#;
    backend.respond(
        "DELETE",
        "/threads/a%2Fb",
        Reply::json(418, body).with_header("Retry-After", "7"),
    );
    backend.respond("GET", "/page", Reply::raw(502, "text/html", "<p>bad</p>"));

    let mut connection = Connection::open(&backend);
    connection.send("DELETE", "/threads/a%2Fb", &[], b"");
    let scripted = connection.response();
    assert_eq!(scripted.status, 418);
    assert_eq!(scripted.header("retry-after"), Some("7"));
    assert_eq!(scripted.header("content-type"), Some("application/json"));
    assert_eq!(scripted.body, body.as_bytes());

    // The same route under another method, or another spelling of the path,
    // is a different route.
    connection.send("GET", "/threads/a%2Fb", &[], b"");
    let other_method = connection.response();
    assert_eq!(
        (other_method.status, other_method.body.as_slice()),
        (404, &br#"{"detail":"Not Found"}"#[..])
    );
    connection.send("DELETE", "/threads/a/b", &[], b"");
    assert_eq!(connection.response().status, 404);

    connection.send("GET", "/page", &[], b"");
    let html = connection.response();
    assert_eq!(
        (html.status, html.body.as_slice()),
        (502, &b"<p>bad</p>"[..])
    );
}

#[test]
fn a_star_segment_matches_any_one_segment_and_an_exact_route_wins() {
    let backend = MockBackend::start();
    backend.respond("POST", "/threads/*/claim", Reply::json(200, "{}"));
    backend.respond("POST", "/threads/taken/claim", Reply::json(409, "{}"));

    let mut connection = Connection::open(&backend);
    for (method, path, status) in [
        ("POST", "/threads/1a2b3c4d/claim", 200),
        ("POST", "/threads/a%2Fb/claim", 200),
        ("POST", "/threads/taken/claim", 409),
        // Another method, a missing segment, an extra segment, another tail.
        ("GET", "/threads/1a2b3c4d/claim", 404),
        ("POST", "/threads//claim", 404),
        ("POST", "/threads/a/b/claim", 404),
        ("POST", "/threads/1a2b3c4d/stop", 404),
    ] {
        connection.send(method, path, &[], b"");
        assert_eq!(connection.response().status, status, "{method} {path}");
    }
}

#[test]
fn plain_replies_and_clean_streams_keep_the_connection_for_the_next_request() {
    let backend = MockBackend::start();
    backend.respond("GET", "/health", Reply::json(200, "{}"));
    let script = EventScript::new().payload(Duration::ZERO, r#"{"type":"done"}"#);
    backend.respond("POST", "/chat", Reply::events(script));

    let mut connection = Connection::open(&backend);
    connection.send("GET", "/health", &[], b"");
    assert_eq!(connection.response().status, 200);
    connection.send("POST", "/chat", &[], b"{}");
    assert!(connection.response().complete);
    connection.send("GET", "/health", &[], b"");
    assert_eq!(connection.response().status, 200);
    assert_eq!(backend.requests().len(), 3);
}

#[test]
fn drop_after_n_lines_closes_the_connection_without_the_last_chunk() {
    let backend = MockBackend::start();
    let script = EventScript::from_fixture(corpus_stream("tool-call"))
        .unwrap()
        .drop_after(2);
    backend.respond("POST", "/chat", Reply::events(script));
    let (response, _) = chat(&backend);

    let expected = expected_frames("tool-call");
    let two_frames: Vec<u8> = split_frames(&expected)
        .into_iter()
        .take(2)
        .flatten()
        .collect();
    assert!(!response.complete, "no last chunk");
    assert_eq!(response.body, two_frames);
}

#[test]
fn cut_after_ends_the_connection_inside_the_next_payload() {
    let backend = MockBackend::start();
    let script = EventScript::new()
        .payload(Duration::ZERO, r#"{"seq":1}"#)
        .payload(Duration::ZERO, r#"{"seq":2,"type":"response"}"#)
        .cut_after(1, 12);
    backend.respond("POST", "/chat", Reply::events(script));
    let (response, _) = chat(&backend);
    assert!(!response.complete);
    assert_eq!(response.body, b"data: {\"seq\":1}\n\ndata: {\"seq\"");
}

#[test]
fn keepalive_comments_fill_a_silence_and_only_when_asked() {
    let backend = MockBackend::start();
    let script = || {
        EventScript::new()
            .payload(Duration::from_millis(260), r#"{"seq":1}"#)
            .delay_scale(1.0)
    };
    backend.respond(
        "POST",
        "/chat",
        Reply::events(script().keepalive_every(Duration::from_millis(50))),
    );
    let (with, _) = chat(&backend);
    let text = String::from_utf8(with.body).unwrap();
    let keepalives = text.matches(": keepalive\n\n").count();
    assert!(
        (2..=6).contains(&keepalives),
        "about one per 50 ms of 260, a stall may skip some: {text:?}"
    );
    assert!(text.ends_with("data: {\"seq\":1}\n\n"));
    assert_eq!(text.replace(": keepalive\n\n", ""), "data: {\"seq\":1}\n\n");

    backend.respond("POST", "/chat", Reply::events(script()));
    let (without, _) = chat(&backend);
    assert_eq!(without.body, b"data: {\"seq\":1}\n\n");
}

#[test]
fn a_held_stream_stays_open_until_the_backend_stops() {
    let backend = MockBackend::start();
    let script = EventScript::new()
        .payload(Duration::ZERO, r#"{"seq":1}"#)
        .keepalive_every(Duration::from_millis(40))
        .hold_open();
    backend.respond("POST", "/chat", Reply::events(script));

    let mut connection = Connection::open(&backend);
    connection.send("POST", "/chat", &[], b"{}");
    assert_eq!(connection.line().as_deref(), Some("HTTP/1.1 200 "));
    let mut received = Vec::new();
    connection
        .reader
        .get_ref()
        .set_read_timeout(Some(Duration::from_millis(300)))
        .unwrap();
    let deadline = Instant::now() + Duration::from_millis(300);
    let mut buffer = [0; 4096];
    while Instant::now() < deadline {
        // Through the reader: it holds what arrived with the status line.
        match connection.reader.read(&mut buffer) {
            Ok(0) => panic!("the held stream closed"),
            Ok(read) => received.extend_from_slice(&buffer[..read]),
            Err(error) if matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {}
            Err(error) => panic!("{error}"),
        }
    }
    let text = String::from_utf8_lossy(&received);
    assert!(text.contains("data: {\"seq\":1}\n\n"));
    assert!(text.matches(": keepalive").count() >= 4, "{text:?}");
    assert!(!text.contains("\r\n0\r\n\r\n"), "no last chunk while held");

    let stopping = Instant::now();
    drop(backend);
    assert!(stopping.elapsed() < Duration::from_secs(1));
    connection
        .reader
        .get_ref()
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let mut rest = Vec::new();
    let _ = connection.reader.read_to_end(&mut rest);
    assert!(
        !String::from_utf8_lossy(&rest).contains("\r\n0\r\n\r\n"),
        "stopping drops the held stream rather than ending it cleanly"
    );
}

#[test]
fn a_fixture_history_is_served_byte_exactly() {
    let backend = MockBackend::start();
    let dir = corpus_stream("resume-plain-reply");
    backend.respond(
        "GET",
        "/threads/thread-1/history",
        Reply::history_fixture(&dir).unwrap(),
    );
    let mut connection = Connection::open(&backend);
    connection.send(
        "GET",
        "/threads/thread-1/history?include_internal=false",
        &[],
        b"",
    );
    let response = connection.response();
    assert_eq!(response.status, 200);
    assert_eq!(response.header("content-type"), Some("application/json"));
    assert_eq!(
        response.body,
        std::fs::read(dir.join("history.json")).unwrap()
    );
    assert!(Reply::history_fixture(corpus_stream("plain-reply")).is_err());
}

fn split_frames(body: &[u8]) -> Vec<Vec<u8>> {
    let text = std::str::from_utf8(body).unwrap();
    text.split_inclusive("\n\n")
        .map(|frame| frame.as_bytes().to_vec())
        .collect()
}

/// A cut "inside the next payload" needs a next payload: asking for one
/// past the last line is a test bug, reported at once.
#[test]
#[should_panic(expected = "no next frame")]
fn cutting_inside_a_frame_that_does_not_exist_is_refused() {
    let _ = EventScript::new()
        .payload(Duration::ZERO, r#"{"seq":1}"#)
        .cut_after(1, 5);
}

#[test]
fn a_header_set_twice_keeps_the_last_value_only() {
    let backend = MockBackend::start();
    let reply = Reply::events(EventScript::new())
        .with_header("Content-Type", "Text/Event-Stream")
        .with_header("retry-after", "1")
        .with_header("Retry-After", "2");
    backend.respond("POST", "/chat", reply);
    let (response, _) = chat(&backend);
    let named = |name: &str| {
        response
            .headers
            .iter()
            .filter(|(found, _)| found.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.as_str())
            .collect::<Vec<_>>()
    };
    assert_eq!(named("content-type"), ["Text/Event-Stream"]);
    assert_eq!(named("retry-after"), ["2"]);
}

#[test]
fn a_delay_holds_the_whole_answer_back() {
    let backend = MockBackend::start();
    backend.respond(
        "POST",
        "/chat",
        Reply::events(EventScript::new()).delay(Duration::from_millis(300)),
    );
    let (response, waited) = chat(&backend);
    assert!(response.complete);
    assert!(
        waited >= Duration::from_millis(300) && waited < Duration::from_millis(900),
        "{waited:?}"
    );
}

#[test]
fn a_chunked_reply_sends_its_body_in_spaced_chunks_of_the_given_size() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/health",
        Reply::raw(200, "text/plain", "abcdefg").chunked(3, Duration::from_millis(100)),
    );
    let started = Instant::now();
    let mut connection = Connection::open(&backend);
    connection.send("GET", "/health", &[], b"");
    let response = connection.response();
    let took = started.elapsed();
    assert!(response.complete);
    assert_eq!(
        (response.body.as_slice(), response.chunks),
        (&b"abcdefg"[..], vec![3, 3, 1])
    );
    assert!(
        took >= Duration::from_millis(300) && took < Duration::from_millis(900),
        "three chunks 100 ms apart: {took:?}"
    );
}

#[test]
fn a_hang_up_reads_and_records_the_request_then_answers_nothing() {
    let backend = MockBackend::start();
    backend.respond("POST", "/chat", Reply::hang_up());
    let mut connection = Connection::open(&backend);
    connection.send("POST", "/chat", &[], b"{\"message\": \"hi\"}");
    assert_eq!(connection.line(), None, "closed without a status line");
    let requests = backend.requests();
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0].body, b"{\"message\": \"hi\"}");
}

#[test]
fn replies_in_order_answer_one_request_each_and_the_last_one_stays() {
    let backend = MockBackend::start();
    backend.respond_in_order(
        "GET",
        "/threads/*/status",
        vec![
            Reply::json(500, "first"),
            Reply::json(200, "second"),
            Reply::json(200, "third"),
        ],
    );
    let mut connection = Connection::open(&backend);
    let mut answers = Vec::new();
    for id in ["a", "b", "a", "c", "a"] {
        connection.send("GET", &format!("/threads/{id}/status"), &[], b"");
        let response = connection.response();
        answers.push((response.status, String::from_utf8(response.body).unwrap()));
    }
    let expected = [
        (500, "first"),
        (200, "second"),
        (200, "third"),
        (200, "third"),
        (200, "third"),
    ];
    assert_eq!(
        answers,
        expected.map(|(status, body)| (status, body.to_owned()))
    );

    // `respond` starts the route over with one reply.
    backend.respond("GET", "/threads/*/status", Reply::json(200, "only"));
    connection.send("GET", "/threads/a/status", &[], b"");
    assert_eq!(connection.response().body, b"only");
}

#[test]
#[should_panic(expected = "at least one reply")]
fn a_route_without_replies_is_refused() {
    MockBackend::start().respond_in_order("GET", "/x", Vec::new());
}

/// A turn as the server's buffer holds it.
fn buffered_turn() -> EventScript {
    EventScript::new()
        .payload(Duration::ZERO, r#"{"type":"turn_attach","last_seq":3}"#)
        .payload(Duration::ZERO, r#"{"seq":1,"type":"turn_started"}"#)
        .payload(Duration::ZERO, r#"{"seq":2,"type":"response"}"#)
        .payload(Duration::ZERO, r#"{"type":"no seq"}"#)
        .payload(Duration::ZERO, r#"{"seq":3,"type":"done"}"#)
}

fn attach(connection: &mut Connection, query: &str) -> Response {
    connection.send("GET", &format!("/threads/t/turn/stream{query}"), &[], b"");
    connection.response()
}

#[test]
fn a_replay_sends_what_comes_after_the_requests_from_seq() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/t/turn/stream",
        Reply::replay(buffered_turn()),
    );
    let mut connection = Connection::open(&backend);
    let frames = |response: Response| {
        assert!(response.complete);
        assert_eq!(
            response.header("content-type"),
            Some("text/event-stream; charset=utf-8")
        );
        String::from_utf8(response.body).unwrap()
    };
    let attach_frame = "data: {\"type\":\"turn_attach\",\"last_seq\":3}\n\n";
    let no_seq = "data: {\"type\":\"no seq\"}\n\n";
    let done = "data: {\"seq\":3,\"type\":\"done\"}\n\n";
    assert_eq!(
        frames(attach(&mut connection, "?from_seq=2&turn_id=u")),
        format!("{attach_frame}{no_seq}{done}")
    );
    assert_eq!(
        frames(attach(&mut connection, "?turn_id=u&from_seq=3")),
        format!("{attach_frame}{no_seq}")
    );
    let whole = frames(attach(&mut connection, ""));
    assert_eq!(whole.matches("data: ").count(), 5, "no from_seq: from 0");
}

#[test]
fn a_replay_refuses_a_turn_id_other_than_its_own_as_the_server_does() {
    let backend = MockBackend::start();
    let turn = EventScript::new()
        .payload(
            Duration::ZERO,
            r#"{"type":"turn_attach","turn_id":"turn 1/a","last_seq":1}"#,
        )
        .payload(Duration::ZERO, r#"{"seq":1,"type":"done"}"#);
    backend.respond("GET", "/threads/t/turn/stream", Reply::replay(turn));
    let mut connection = Connection::open(&backend);
    let refused = attach(&mut connection, "?from_seq=0&turn_id=turn-2");
    assert_eq!(refused.status, 404);
    assert_eq!(
        String::from_utf8(refused.body).unwrap(),
        r#"{"detail": {"code": "turn_not_found", "message": "No attachable turn for this thread."}}"#
    );
    for query in [
        "?from_seq=0&turn_id=turn+1%2Fa",
        "?from_seq=0&turn_id=turn%201/a",
        "?from_seq=0",
    ] {
        let held = attach(&mut connection, query);
        assert_eq!(held.status, 200, "{query}");
        assert!(
            String::from_utf8(held.body).unwrap().contains("done"),
            "{query}"
        );
    }
    // A turn without its id in the frame holds any turn, as before.
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/t/turn/stream",
        Reply::replay(buffered_turn()),
    );
    let mut connection = Connection::open(&backend);
    assert_eq!(attach(&mut connection, "?turn_id=anything").status, 200);
}

#[test]
fn a_replays_ending_counts_the_payloads_it_sends() {
    let backend = MockBackend::start();
    backend.respond(
        "GET",
        "/threads/t/turn/stream",
        Reply::replay(buffered_turn().drop_after(2)),
    );
    let mut connection = Connection::open(&backend);
    let response = attach(&mut connection, "?from_seq=1");
    assert!(!response.complete, "dropped");
    assert_eq!(
        String::from_utf8(response.body).unwrap(),
        "data: {\"type\":\"turn_attach\",\"last_seq\":3}\n\ndata: {\"seq\":2,\"type\":\"response\"}\n\n"
    );
}

/// Reads whatever arrives on a raw connection for `window`.
fn read_for(connection: &mut Connection, window: Duration) -> (String, bool) {
    connection
        .reader
        .get_ref()
        .set_read_timeout(Some(Duration::from_millis(20)))
        .unwrap();
    let deadline = Instant::now() + window;
    let mut received = Vec::new();
    let mut buffer = [0; 4096];
    let mut closed = false;
    while Instant::now() < deadline {
        match connection.reader.read(&mut buffer) {
            Ok(0) => {
                closed = true;
                break;
            }
            Ok(read) => received.extend_from_slice(&buffer[..read]),
            Err(error) if matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut) => {}
            Err(error) => panic!("{error}"),
        }
    }
    (String::from_utf8(received).unwrap(), closed)
}

#[test]
fn a_live_stream_carries_what_the_test_sends_while_it_is_open() {
    let backend = MockBackend::start();
    let live = LiveStream::new();
    backend.respond("GET", "/autonomous/stream", Reply::live(&live));
    live.send(r#"{"n":1}"#);

    let mut connection = Connection::open(&backend);
    connection.send("GET", "/autonomous/stream?client_id=x", &[], b"");
    assert_eq!(connection.line().as_deref(), Some("HTTP/1.1 200 "));
    let (early, closed) = read_for(&mut connection, Duration::from_millis(200));
    assert!(!closed);
    assert!(
        early.contains("data: {\"n\":1}\n\n"),
        "sent before the client came: {early:?}"
    );

    live.send(r#"{"n":2}"#);
    let (later, closed) = read_for(&mut connection, Duration::from_millis(200));
    assert!(!closed);
    assert!(later.contains("data: {\"n\":2}\n\n"), "{later:?}");
    assert!(!later.contains("0\r\n\r\n"), "still open: {later:?}");

    // A clean end: the last chunk, and the connection serves on.
    live.end();
    let (ended, _) = read_for(&mut connection, Duration::from_millis(200));
    assert!(
        ended.ends_with("0\r\n\r\n") && !ended.contains("data:"),
        "only the last chunk: {ended:?}"
    );
    backend.respond("GET", "/health", Reply::json(200, "{}"));
    connection.send("GET", "/health", &[], b"");
    assert_eq!(connection.response().status, 200);
}

#[test]
fn a_cut_live_stream_drops_the_connection_and_the_next_one_reads_on() {
    let backend = MockBackend::start();
    let live = LiveStream::new();
    backend.respond("GET", "/autonomous/stream", Reply::live(&live));
    let mut first = Connection::open(&backend);
    first.send("GET", "/autonomous/stream", &[], b"");
    assert_eq!(first.line().as_deref(), Some("HTTP/1.1 200 "));
    live.send(r#"{"n":1}"#);
    live.cut();
    live.send(r#"{"n":2}"#);
    let (received, closed) = read_for(&mut first, Duration::from_secs(1));
    assert!(closed, "dropped");
    assert!(
        received.contains("{\"n\":1}") && !received.contains("{\"n\":2}"),
        "{received:?}"
    );
    assert!(
        !received.contains("0\r\n\r\n"),
        "no last chunk: {received:?}"
    );

    let mut second = Connection::open(&backend);
    second.send("GET", "/autonomous/stream", &[], b"");
    assert_eq!(second.line().as_deref(), Some("HTTP/1.1 200 "));
    let (received, _) = read_for(&mut second, Duration::from_millis(300));
    assert!(
        received.contains("{\"n\":2}"),
        "what the cut left waits for the next: {received:?}"
    );
}
