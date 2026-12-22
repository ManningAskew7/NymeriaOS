//! A scripted Nymeria backend for end-to-end tests: plain HTTP/1.1 on a
//! loopback port, on its own threads, so an async test in the same process
//! and a test that spawns the real binary use it the same way.
//!
//! ```no_run
//! use nym_testkit::backend::{EventScript, MockBackend, Reply, corpus_stream};
//!
//! let backend = MockBackend::start();
//! backend.respond("GET", "/health", Reply::json(200, r#"{"status": "ok"}"#));
//! let script = EventScript::from_fixture(corpus_stream("plain-reply")).unwrap();
//! backend.respond("POST", "/chat", Reply::events(script));
//! // ... point the client at backend.base_url(), then:
//! let sent = backend.requests();
//! ```
//!
//! Routes match the method and the raw path exactly as the client sent it
//! (still percent-encoded); an unknown route answers 404 like the server.
//! Plain replies keep the connection open for the next request. An event
//! stream is sent chunked, as the server sends it, so a clean end (the last
//! chunk) and a dropped connection are different things on the wire.
//!
//! For a turn whose stream is lost and rejoined, a route can answer each
//! request differently ([`MockBackend::respond_in_order`]), and the rejoin
//! route can replay a turn from whatever `from_seq` the client asks for, as
//! the server's turn buffer does ([`Reply::replay`]):
//!
//! ```no_run
//! # use std::time::Duration;
//! # use nym_testkit::backend::{EventScript, MockBackend, Reply};
//! # let backend = MockBackend::start();
//! # let turn = EventScript::new();
//! backend.respond("POST", "/chat", Reply::events(turn.clone().drop_after(3)));
//! backend.respond_in_order(
//!     "GET",
//!     "/threads/t/status",
//!     vec![
//!         Reply::json(500, r#"{"detail": "busy"}"#),
//!         Reply::json(200, r#"{"processing": true, "turn": {"turn_id": "turn-1"}}"#),
//!     ],
//! );
//! backend.respond("GET", "/threads/t/turn/stream", Reply::replay(turn));
//! ```
//!
//! A stream that stays open while the test decides what it carries (the
//! account feed, or a turn cut at a chosen moment) is a [`LiveStream`]:
//!
//! ```no_run
//! # use nym_testkit::backend::{LiveStream, MockBackend, Reply};
//! # let backend = MockBackend::start();
//! let feed = LiveStream::new();
//! backend.respond("GET", "/autonomous/stream", Reply::live(&feed));
//! // ... once the client is connected:
//! feed.send(r#"{"type": "thread_updated", "thread_id": "t", "title": "New"}"#);
//! feed.cut(); // the connection drops; `feed.end()` would end it cleanly
//! ```
//!
//! A message sent while a turn holds the thread gets a [`QueuedStream`]: its
//! receipt, then what became of it (read by the turn, withdrawn, handed back
//! by a stop, or a turn of its own). Request bodies are logged without their
//! files: [`RecordedRequest::attachments`] says what each attachment was.

use std::collections::{HashMap, VecDeque};
use std::io::{self, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpListener, TcpStream, ToSocketAddrs as _};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, PoisonError};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD;
use serde_json::value::RawValue;
use serde_json::{Map, Value};

mod queued;

pub use queued::QueuedStream;

/// How often a waiting connection thread checks for shutdown and for the
/// client hanging up.
const POLL: Duration = Duration::from_millis(10);
/// A request head larger than this is not a request this backend serves.
const MAX_HEAD: usize = 1 << 20;
/// What the server writes after a silent interval (`api/sse.py`).
const KEEPALIVE: &[u8] = b": keepalive\n\n";

/// The scenario directory of a fixture in the shared conformance corpus.
#[must_use]
pub fn corpus_stream(id: &str) -> PathBuf {
    corpus_streams_dir().join(id)
}

/// `conformance/cli/streams/` at the repository root.
#[must_use]
pub fn corpus_streams_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../conformance/cli/streams")
}

/// `conformance/cli/commands/` at the repository root: the recorded command
/// catalogs and exchanges, and the secret vectors.
#[must_use]
pub fn corpus_commands_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../conformance/cli/commands")
}

/// A running mock backend. Dropping it stops it.
pub struct MockBackend {
    address: SocketAddr,
    shared: Arc<Shared>,
    acceptor: Option<JoinHandle<()>>,
}

#[derive(Default)]
struct Shared {
    routes: Mutex<HashMap<(String, String), Route>>,
    requests: Mutex<Vec<RecordedRequest>>,
    stopping: AtomicBool,
}

/// What one route answers: its replies in order, the last one for good.
struct Route {
    replies: Vec<Reply>,
    answered: usize,
}

impl Route {
    fn next(&mut self) -> Reply {
        let reply = self.replies[self.answered.min(self.replies.len() - 1)].clone();
        self.answered += 1;
        reply
    }
}

impl Shared {
    fn stopping(&self) -> bool {
        self.stopping.load(Ordering::SeqCst)
    }
}

/// One request as it arrived, except that the log never keeps a file: in a
/// JSON body with an `attachments` list (`POST /chat`), each entry's
/// `data_url` is replaced by [`OMITTED`] and what it held is summed up in
/// [`RecordedRequest::attachments`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecordedRequest {
    pub method: String,
    /// The path as sent, percent-encoding intact.
    pub path: String,
    /// The text after `?`, as sent.
    pub query: Option<String>,
    /// In arrival order, names lowercased.
    pub headers: Vec<(String, String)>,
    /// As sent, but for the data URLs of attachments (the body is then
    /// written again, compact, in its own key order).
    pub body: Vec<u8>,
    /// The body's attachments, in order, without their files.
    pub attachments: Vec<RecordedAttachment>,
}

/// What the request log keeps in place of an attachment's data URL.
pub const OMITTED: &str = "<file omitted from the log>";

/// One attachment of a request body: what was said about the file, and how
/// long it was, never the file.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecordedAttachment {
    pub file_type: String,
    pub mime_type: String,
    pub file_name: String,
    /// The type the data URL names (`data:<type>;base64,...`); empty when it
    /// is not a base64 data URL.
    pub data_type: String,
    /// The file's length, its base64 decoded; `None` when the data URL is
    /// not base64 that decodes.
    pub bytes: Option<usize>,
}

/// Takes the files out of a JSON body's `attachments`, for the log.
fn take_attachments(body: &mut Vec<u8>) -> Vec<RecordedAttachment> {
    let Ok(Value::Object(mut fields)) = serde_json::from_slice::<Value>(body) else {
        return Vec::new();
    };
    let Some(Value::Array(items)) = fields.get_mut("attachments") else {
        return Vec::new();
    };
    let text = |item: &Map<String, Value>, key: &str| {
        item.get(key)
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_owned()
    };
    let mut recorded = Vec::new();
    for item in items.iter_mut().filter_map(Value::as_object_mut) {
        let (data_type, bytes) = match item.get("data_url").and_then(Value::as_str) {
            Some(data_url) => match data_url
                .strip_prefix("data:")
                .and_then(|rest| rest.split_once(";base64,"))
            {
                Some((data_type, data)) => (
                    data_type.to_owned(),
                    STANDARD.decode(data).ok().map(|file| file.len()),
                ),
                None => (String::new(), None),
            },
            None => (String::new(), None),
        };
        recorded.push(RecordedAttachment {
            file_type: text(item, "file_type"),
            mime_type: text(item, "mime_type"),
            file_name: text(item, "file_name"),
            data_type,
            bytes,
        });
        if let Some(data_url) = item.get_mut("data_url") {
            *data_url = Value::from(OMITTED);
        }
    }
    *body = serde_json::to_vec(&fields).unwrap_or_default();
    recorded
}

impl RecordedRequest {
    /// The first value of a header, by case-insensitive name.
    #[must_use]
    pub fn header(&self, name: &str) -> Option<&str> {
        let name = name.to_ascii_lowercase();
        self.headers
            .iter()
            .find(|(found, _)| *found == name)
            .map(|(_, value)| value.as_str())
    }
}

/// What a route answers.
#[derive(Clone, Debug)]
pub struct Reply {
    status: u16,
    headers: Vec<(String, String)>,
    body: Body,
    /// Silence between reading the request and writing the status line.
    delay: Duration,
    /// Send a plain body chunked: this many bytes per chunk, this far apart.
    chunks: Option<(usize, Duration)>,
    /// Given to live streams just before this reply is written, as when the
    /// server's answer to one request ends another request's stream.
    effects: Vec<(LiveStream, Vec<LiveItem>)>,
    /// Nothing is written until the test opens it ([`Reply::after`]).
    gate: Option<Gate>,
}

#[derive(Clone, Debug)]
enum Body {
    Bytes(Vec<u8>),
    Events(EventScript),
    /// The script's payloads after the request's `from_seq`.
    Replay(EventScript),
    Live(LiveStream),
    /// Read the request, then close the connection without a byte of answer.
    HangUp,
}

impl Reply {
    /// A JSON answer; `body` is sent exactly as given.
    #[must_use]
    pub fn json(status: u16, body: impl Into<String>) -> Self {
        Self::raw(status, "application/json", body.into().into_bytes())
    }

    /// Any answer with a body of the given content type.
    #[must_use]
    pub fn raw(status: u16, content_type: &str, body: impl Into<Vec<u8>>) -> Self {
        Self {
            status,
            headers: vec![("content-type".to_owned(), content_type.to_owned())],
            body: Body::Bytes(body.into()),
            delay: Duration::ZERO,
            chunks: None,
            effects: Vec::new(),
            gate: None,
        }
    }

    /// No answer at all: the request is read (and recorded), then the
    /// connection is closed, as when a server or proxy dies mid-request.
    #[must_use]
    pub fn hang_up() -> Self {
        Self {
            status: 0,
            headers: Vec::new(),
            body: Body::HangUp,
            delay: Duration::ZERO,
            chunks: None,
            effects: Vec::new(),
            gate: None,
        }
    }

    /// A corpus scenario's `history.json`, byte for byte, as the 200 answer
    /// to `GET /threads/<id>/history?include_internal=false` (register it on
    /// that path; the thread is the fixture's `request.body.thread_id`).
    ///
    /// # Errors
    ///
    /// When the scenario has no readable `history.json`.
    pub fn history_fixture(dir: impl AsRef<Path>) -> io::Result<Self> {
        let body = std::fs::read(dir.as_ref().join("history.json"))?;
        Ok(Self::raw(200, "application/json", body))
    }

    /// A 200 event stream played from a script.
    #[must_use]
    pub fn events(script: EventScript) -> Self {
        Self::stream(Body::Events(script))
    }

    /// A 200 event stream that rejoins a turn as the server's turn buffer
    /// does (`GET /threads/<id>/turn/stream`): of the script's payloads, only
    /// those whose `seq` is above the request's `from_seq` query parameter
    /// (0 when absent) are sent, and those without a `seq` (put the
    /// `turn_attach` frame first, as the server does). Give it the whole
    /// turn: each request gets the part it asked for. The script's ending
    /// (`drop_after`, `hold_open`, ...) counts the payloads actually sent.
    /// A request naming a `turn_id` other than the script's `turn_attach`
    /// frame's gets the server's 404 `turn_not_found` (a frame without one
    /// holds any turn).
    #[must_use]
    pub fn replay(script: EventScript) -> Self {
        Self::stream(Body::Replay(script))
    }

    /// A 200 event stream whose payloads and ending the test gives while it
    /// is open ([`LiveStream`]).
    #[must_use]
    pub fn live(stream: &LiveStream) -> Self {
        Self::stream(Body::Live(stream.clone()))
    }

    fn stream(body: Body) -> Self {
        Self {
            status: 200,
            headers: vec![
                (
                    "content-type".to_owned(),
                    "text/event-stream; charset=utf-8".to_owned(),
                ),
                ("cache-control".to_owned(), "no-cache".to_owned()),
                ("x-accel-buffering".to_owned(), "no".to_owned()),
            ],
            body,
            delay: Duration::ZERO,
            chunks: None,
            effects: Vec::new(),
            gate: None,
        }
    }

    /// Sets a response header (`Retry-After`, ...), replacing any header of
    /// the same name, whatever its case.
    #[must_use]
    pub fn with_header(mut self, name: &str, value: &str) -> Self {
        self.headers
            .retain(|(existing, _)| !existing.eq_ignore_ascii_case(name));
        self.headers.push((name.to_owned(), value.to_owned()));
        self
    }

    /// Waits this long (real time, not scaled) after reading the request
    /// before writing anything, as the server's admission wait does.
    #[must_use]
    pub fn delay(mut self, delay: Duration) -> Self {
        self.delay = delay;
        self
    }

    /// Writes nothing until `gate` is open, so the test decides when the
    /// answer arrives instead of guessing a delay.
    #[must_use]
    pub fn after(mut self, gate: &Gate) -> Self {
        self.gate = Some(gate.clone());
        self
    }

    /// Sends a plain body chunked, `size` bytes per chunk and `every` apart,
    /// instead of with a length: `chunked(1, gap)` drips it.
    ///
    /// # Panics
    ///
    /// When `size` is zero.
    #[must_use]
    pub fn chunked(mut self, size: usize, every: Duration) -> Self {
        assert!(size > 0, "a chunk holds at least one byte");
        self.chunks = Some((size, every));
        self
    }

    /// `DELETE /threads/<id>/queue/<prompt_id>` for a prompt still queued:
    /// `200 {"withdrawn": true}` (`api/routers/thread_operations.py`). To
    /// end that prompt's own stream as the server does, answer with
    /// [`QueuedStream::withdrawal`] instead. The other answers of the route:
    /// [`Reply::not_queued`]; a backend without the route gives the unknown
    /// route's 404 (`{"detail": "Not Found"}`), which is not "not queued".
    #[must_use]
    pub fn withdrawn() -> Self {
        Self::json(200, r#"{"withdrawn": true}"#)
    }

    /// The withdraw route's own 404: the prompt is no longer queued.
    #[must_use]
    pub fn not_queued() -> Self {
        Self::json(
            404,
            r#"{"detail": {"code": "prompt_not_queued", "message": "This prompt is no longer queued."}}"#,
        )
    }

    /// `POST /threads/<id>/rewind` that removed `removed` stored messages.
    #[must_use]
    pub fn rewound(thread_id: &str, steps: u32, removed: u64) -> Self {
        let body = serde_json::json!({
            "status": "ok", "thread_id": thread_id, "steps": steps, "removed": removed,
        });
        Self::json(200, body.to_string())
    }

    /// The rewind route's 409 while a turn holds the thread, in its words.
    #[must_use]
    pub fn rewind_busy(holder: &str, held_seconds: u64) -> Self {
        let detail = format!(
            "Thread is busy (held by '{holder}' for {held_seconds}s). \
             Stop the current turn before rewinding."
        );
        Self::json(409, serde_json::json!({ "detail": detail }).to_string())
    }

    /// The rewind route's 404 when the exchange is no longer in the thread's
    /// state, in its words.
    #[must_use]
    pub fn rewind_target_gone() -> Self {
        Self::json(
            404,
            r#"{"detail": "Rewind target not found in thread state. It may have been removed by compaction; refresh the conversation and try again."}"#,
        )
    }

    /// `POST /chat` refused for one image over the model's cap: the 413 of
    /// `_enforce_attachment_caps` (`api/routers/chat.py`), whose detail has
    /// a code and limits but no message.
    #[must_use]
    pub fn attachment_too_large(file_name: &str, limit_bytes: u64, model: &str) -> Self {
        let body = serde_json::json!({"detail": {
            "code": "attachment_too_large", "limit_bytes": limit_bytes,
            "model": model, "file_name": file_name,
        }});
        Self::json(413, body.to_string())
    }
}

/// An event stream to play: payload lines with the gap before each, and how
/// the stream ends.
#[derive(Clone, Debug, Default)]
pub struct EventScript {
    lines: Vec<(Duration, String)>,
    delay_scale: f64,
    keepalive_every: Option<Duration>,
    end: End,
}

#[derive(Clone, Copy, Debug, Default)]
enum End {
    /// The last chunk: a clean end, and the connection stays usable.
    #[default]
    Clean,
    /// Close the connection after `lines` lines, having written the first
    /// `partial` bytes of the next frame.
    Drop { lines: usize, partial: usize },
    /// Stay open and silent (but for keepalives) until the client hangs up
    /// or the backend stops.
    Hold,
}

impl EventScript {
    /// An empty script: a stream that ends at once.
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Loads `stream.jsonl` from a corpus scenario directory. Each payload is
    /// taken byte for byte (the `data` value is never re-serialized) with
    /// its recorded `delay_ms`, or no delay when it has none.
    ///
    /// # Errors
    ///
    /// When the file cannot be read or a line is not a corpus line.
    pub fn from_fixture(dir: impl AsRef<Path>) -> io::Result<Self> {
        let invalid = |line: usize, why: &str| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                format!("stream.jsonl line {}: {why}", line + 1),
            )
        };
        let text = std::fs::read_to_string(dir.as_ref().join("stream.jsonl"))?;
        let mut script = Self::new();
        for (index, line) in text.lines().enumerate() {
            let fields: HashMap<String, Box<RawValue>> =
                serde_json::from_str(line).map_err(|error| invalid(index, &error.to_string()))?;
            if fields.keys().any(|key| key != "data" && key != "delay_ms") {
                return Err(invalid(index, "a key other than delay_ms and data"));
            }
            let data = fields
                .get("data")
                .ok_or_else(|| invalid(index, "no data"))?;
            let delay = match fields.get("delay_ms") {
                Some(raw) => raw
                    .get()
                    .parse()
                    .map_err(|_| invalid(index, "delay_ms is not a whole number"))?,
                None => 0,
            };
            script
                .lines
                .push((Duration::from_millis(delay), data.get().to_owned()));
        }
        Ok(script)
    }

    /// Appends a payload sent `delay` (scaled) after the previous one.
    #[must_use]
    pub fn payload(mut self, delay: Duration, payload: impl Into<String>) -> Self {
        self.lines.push((delay, payload.into()));
        self
    }

    /// Multiplies every gap: 0 (the default) plays instantly, 1 in real time.
    ///
    /// # Panics
    ///
    /// When `scale` is negative or not finite.
    #[must_use]
    pub fn delay_scale(mut self, scale: f64) -> Self {
        assert!(scale >= 0.0 && scale.is_finite(), "delay scale {scale}");
        self.delay_scale = scale;
        self
    }

    /// Writes `: keepalive` whenever the stream has been silent this long,
    /// as the server does.
    #[must_use]
    pub fn keepalive_every(mut self, every: Duration) -> Self {
        self.keepalive_every = Some(every);
        self
    }

    /// Closes the connection, without the last chunk, once `lines` lines
    /// were sent.
    #[must_use]
    pub fn drop_after(self, lines: usize) -> Self {
        self.cut_after(lines, 0)
    }

    /// As [`EventScript::drop_after`], but first writes the first `bytes`
    /// bytes of the next frame (`data: ...`), so the cut falls mid-payload.
    /// Add the payloads first.
    ///
    /// # Panics
    ///
    /// When `bytes` is not zero and there is no line after `lines`.
    #[must_use]
    pub fn cut_after(mut self, lines: usize, bytes: usize) -> Self {
        assert!(
            bytes == 0 || lines < self.lines.len(),
            "cut_after({lines}, {bytes}): the script has {} lines, so there is no next frame to cut",
            self.lines.len()
        );
        self.end = End::Drop {
            lines,
            partial: bytes,
        };
        self
    }

    /// After the last line, keeps the stream open until the client hangs up
    /// or the backend stops.
    #[must_use]
    pub fn hold_open(mut self) -> Self {
        self.end = End::Hold;
        self
    }

    /// The turn its `turn_attach` frame names, if it names one.
    fn turn_id(&self) -> Option<String> {
        self.lines.iter().find_map(|(_, payload)| {
            let value = serde_json::from_str::<serde_json::Value>(payload).ok()?;
            if value.get("type")? != "turn_attach" {
                return None;
            }
            value.get("turn_id")?.as_str().map(str::to_owned)
        })
    }

    /// The part a rejoin from `from_seq` gets: the payloads with a greater
    /// `seq`, and those without one.
    fn after(&self, from_seq: u64) -> Self {
        let mut script = self.clone();
        script.lines.retain(|(_, payload)| {
            serde_json::from_str::<serde_json::Value>(payload)
                .ok()
                .and_then(|value| value.get("seq").and_then(serde_json::Value::as_u64))
                .is_none_or(|seq| seq > from_seq)
        });
        script
    }
}

/// An event stream the test writes while the client reads it. Every
/// connection answered with [`Reply::live`] takes the payloads and endings
/// given here, in order, as they come; given while no connection is open,
/// they wait for the next one. It is one queue: with two connections open
/// at once, each item goes to whichever takes it first, so after a client
/// reconnects, wait for its new request ([`MockBackend::requests`]) before
/// sending more.
#[derive(Clone, Debug, Default)]
pub struct LiveStream {
    queue: Arc<Mutex<VecDeque<LiveItem>>>,
}

#[derive(Clone, Debug)]
enum LiveItem {
    Payload(String),
    End,
    Cut,
}

impl LiveStream {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Sends one payload, as the frame `data: <payload>`.
    pub fn send(&self, payload: impl Into<String>) {
        lock(&self.queue).push_back(LiveItem::Payload(payload.into()));
    }

    /// Ends the stream cleanly with the last chunk; the connection can serve
    /// another request.
    pub fn end(&self) {
        lock(&self.queue).push_back(LiveItem::End);
    }

    /// Closes the connection without the last chunk, as a network failure
    /// does.
    pub fn cut(&self) {
        lock(&self.queue).push_back(LiveItem::Cut);
    }
}

/// A latch the test opens: replies given [`Reply::after`] it wait for it.
#[derive(Clone, Debug, Default)]
pub struct Gate {
    open: Arc<AtomicBool>,
}

impl Gate {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Lets every reply waiting on it go, and any later one at once.
    pub fn open(&self) {
        self.open.store(true, Ordering::SeqCst);
    }

    fn is_open(&self) -> bool {
        self.open.load(Ordering::SeqCst)
    }
}

impl MockBackend {
    /// Starts on a free loopback port.
    ///
    /// # Panics
    ///
    /// When no loopback port can be bound.
    #[must_use]
    pub fn start() -> Self {
        Self::start_on(0)
    }

    /// Starts on a given loopback port: a backend that appears, later, at
    /// an address a client is already trying.
    ///
    /// # Panics
    ///
    /// When the port cannot be bound.
    #[must_use]
    pub fn start_on(port: u16) -> Self {
        Self::serving(TcpListener::bind(("127.0.0.1", port)).expect("bind a loopback port"))
    }

    /// Two programs on one port of this machine: one at `127.0.0.1`, and one
    /// at `[::1]`, which `localhost` reaches first. `None` on a machine where
    /// it does not: there nothing can take the other's place.
    ///
    /// # Panics
    ///
    /// When no port is free at both addresses.
    #[must_use]
    pub fn start_pair() -> Option<(Self, Self)> {
        let first = ("localhost", 0).to_socket_addrs().ok()?.next()?;
        if !first.is_ipv6() || TcpListener::bind(("::1", 0)).is_err() {
            return None;
        }
        for _ in 0..50 {
            let backend = Self::start();
            if let Ok(listener) = TcpListener::bind(("::1", backend.address.port())) {
                return Some((backend, Self::serving(listener)));
            }
        }
        panic!("no port is free at both loopback addresses");
    }

    fn serving(listener: TcpListener) -> Self {
        let address = listener.local_addr().expect("read the bound address");
        let shared = Arc::new(Shared::default());
        let acceptor = {
            let shared = Arc::clone(&shared);
            thread::Builder::new()
                .name("mock-backend".to_owned())
                .spawn(move || accept(&listener, &shared))
                .expect("start the mock backend")
        };
        Self {
            address,
            shared,
            acceptor: Some(acceptor),
        }
    }

    /// `http://127.0.0.1:<port>` (`http://[::1]:<port>` for the second of
    /// [`MockBackend::start_pair`]).
    #[must_use]
    pub fn base_url(&self) -> String {
        format!("http://{}", self.address)
    }

    /// Answers `method` on `path` (raw, as the client sends it) with
    /// `reply` from now on, replacing what the route answered before.
    ///
    /// A `*` segment in `path` stands for any one segment
    /// (`/threads/*/claim`), for ids the client makes up. A path with no
    /// `*` that matches exactly is preferred.
    pub fn respond(&self, method: &str, path: &str, reply: Reply) {
        self.respond_in_order(method, path, vec![reply]);
    }

    /// Answers `method` on `path` with `replies` in order from now on: the
    /// first request with the first reply, the second with the second, and
    /// every request after the last with the last. Replaces what the route
    /// answered before; `*` segments as in [`MockBackend::respond`].
    ///
    /// # Panics
    ///
    /// When `replies` is empty.
    pub fn respond_in_order(&self, method: &str, path: &str, replies: Vec<Reply>) {
        assert!(
            !replies.is_empty(),
            "a route answers with at least one reply"
        );
        lock(&self.shared.routes).insert(
            (method.to_owned(), path.to_owned()),
            Route {
                replies,
                answered: 0,
            },
        );
    }

    /// Every request received so far, in arrival order.
    #[must_use]
    pub fn requests(&self) -> Vec<RecordedRequest> {
        lock(&self.shared.requests).clone()
    }
}

impl Drop for MockBackend {
    fn drop(&mut self) {
        self.shared.stopping.store(true, Ordering::SeqCst);
        // Wakes the blocking accept; connection threads notice within POLL.
        let _ = TcpStream::connect(self.address);
        if let Some(acceptor) = self.acceptor.take() {
            let _ = acceptor.join();
        }
    }
}

/// A poisoned lock only means another test thread panicked; the data is
/// still the log or route table it was.
fn lock<T>(mutex: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(PoisonError::into_inner)
}

fn accept(listener: &TcpListener, shared: &Arc<Shared>) {
    for stream in listener.incoming() {
        if shared.stopping() {
            return;
        }
        let Ok(stream) = stream else { continue };
        let shared = Arc::clone(shared);
        let _ = thread::Builder::new()
            .name("mock-backend-connection".to_owned())
            .spawn(move || serve(stream, &shared));
    }
}

/// Whether `path` matches a route pattern whose `*` segments stand for any
/// one non-empty segment.
fn matches_pattern(pattern: &str, path: &str) -> bool {
    pattern.contains('*')
        && pattern.split('/').count() == path.split('/').count()
        && pattern.split('/').zip(path.split('/')).all(|(want, got)| {
            if want == "*" {
                !got.is_empty()
            } else {
                want == got
            }
        })
}

fn serve(mut stream: TcpStream, shared: &Shared) {
    let _ = stream.set_nodelay(true);
    let mut buffer = Vec::new();
    while let Some(request) = read_request(&mut stream, &mut buffer, shared) {
        let route = (request.method.clone(), request.path.clone());
        let from_seq = request
            .query
            .as_deref()
            .and_then(|query| query_value(query, "from_seq"))
            .and_then(|value| value.parse().ok())
            .unwrap_or(0);
        let turn_id = request
            .query
            .as_deref()
            .and_then(|query| query_value(query, "turn_id"))
            .map(form_decode);
        lock(&shared.requests).push(request);
        let reply = {
            let mut routes = lock(&shared.routes);
            let key = if routes.contains_key(&route) {
                Some(route)
            } else {
                routes
                    .keys()
                    .find(|(method, pattern)| {
                        *method == route.0 && matches_pattern(pattern, &route.1)
                    })
                    .cloned()
            };
            key.and_then(|key| routes.get_mut(&key).map(Route::next))
                .unwrap_or_else(|| Reply::json(404, r#"{"detail":"Not Found"}"#))
        };
        let mut last_write = Instant::now();
        if !wait(
            &mut stream,
            Some(Instant::now() + reply.delay),
            None,
            &mut last_write,
            shared,
        ) {
            return;
        }
        while reply.gate.as_ref().is_some_and(|gate| !gate.is_open()) {
            let until = Some(Instant::now() + POLL);
            if !wait(&mut stream, until, None, &mut last_write, shared) {
                return;
            }
        }
        for (live, items) in &reply.effects {
            lock(&live.queue).extend(items.iter().cloned());
        }
        let keep_open = match (&reply.body, reply.chunks) {
            (Body::Bytes(body), None) => write_head(&mut stream, &reply, Some(body.len()))
                .and_then(|()| stream.write_all(body))
                .is_ok(),
            (Body::Bytes(body), Some((size, every))) => {
                write_head(&mut stream, &reply, None).is_ok()
                    && body.chunks(size).all(|chunk| {
                        wait(
                            &mut stream,
                            Some(Instant::now() + every),
                            None,
                            &mut last_write,
                            shared,
                        ) && write_chunk(&mut stream, chunk).is_ok()
                    })
                    && write_chunk(&mut stream, b"").is_ok()
            }
            (Body::Events(script), _) => {
                write_head(&mut stream, &reply, None).is_ok() && play(&mut stream, script, shared)
            }
            (Body::Replay(script), _) => match (script.turn_id(), &turn_id) {
                (Some(held), Some(asked)) if held != *asked => {
                    let body = TURN_NOT_FOUND.as_bytes();
                    let refusal = Reply::json(404, TURN_NOT_FOUND);
                    write_head(&mut stream, &refusal, Some(body.len()))
                        .and_then(|()| stream.write_all(body))
                        .is_ok()
                }
                _ => {
                    write_head(&mut stream, &reply, None).is_ok()
                        && play(&mut stream, &script.after(from_seq), shared)
                }
            },
            (Body::Live(live), _) => {
                write_head(&mut stream, &reply, None).is_ok()
                    && play_live(&mut stream, live, shared)
            }
            (Body::HangUp, _) => {
                let _ = stream.shutdown(Shutdown::Both);
                false
            }
        };
        if !keep_open {
            return;
        }
    }
}

/// Reads one request; `None` when the client hung up, the backend is
/// stopping, or the bytes are not a request this backend understands.
fn read_request(
    stream: &mut TcpStream,
    buffer: &mut Vec<u8>,
    shared: &Shared,
) -> Option<RecordedRequest> {
    let head_end = loop {
        if let Some(end) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break end;
        }
        if buffer.len() > MAX_HEAD || !fill(stream, buffer, shared) {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).into_owned();
    let mut lines = head.split("\r\n");
    let mut request_line = lines.next()?.split(' ');
    let (method, target) = (request_line.next()?, request_line.next()?);
    let (path, query) = match target.split_once('?') {
        Some((path, query)) => (path, Some(query.to_owned())),
        None => (target, None),
    };
    let headers: Vec<(String, String)> = lines
        .filter_map(|line| line.split_once(':'))
        .map(|(name, value)| (name.trim().to_ascii_lowercase(), value.trim().to_owned()))
        .collect();
    let length: usize = headers
        .iter()
        .find(|(name, _)| name == "content-length")
        .map_or(Some(0), |(_, value)| value.parse().ok())?;
    let body_start = head_end + 4;
    while buffer.len() < body_start + length {
        if !fill(stream, buffer, shared) {
            return None;
        }
    }
    let mut body = buffer[body_start..body_start + length].to_vec();
    buffer.drain(..body_start + length);
    let attachments = take_attachments(&mut body);
    Some(RecordedRequest {
        method: method.to_owned(),
        path: path.to_owned(),
        query,
        headers,
        body,
        attachments,
    })
}

/// Reads what is available, waiting up to [`POLL`]. False when the client
/// hung up or the backend is stopping.
fn fill(stream: &mut TcpStream, buffer: &mut Vec<u8>, shared: &Shared) -> bool {
    let mut chunk = [0; 8192];
    loop {
        if shared.stopping() {
            return false;
        }
        let _ = stream.set_read_timeout(Some(POLL));
        match stream.read(&mut chunk) {
            Ok(0) => return false,
            Ok(read) => {
                buffer.extend_from_slice(&chunk[..read]);
                return true;
            }
            Err(error) if is_wait(&error) => {}
            Err(_) => return false,
        }
    }
}

fn is_wait(error: &io::Error) -> bool {
    matches!(
        error.kind(),
        io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut | io::ErrorKind::Interrupted
    )
}

fn write_head(stream: &mut TcpStream, reply: &Reply, length: Option<usize>) -> io::Result<()> {
    let mut head = format!("HTTP/1.1 {} \r\n", reply.status);
    for (name, value) in &reply.headers {
        head.push_str(&format!("{name}: {value}\r\n"));
    }
    match length {
        Some(length) => head.push_str(&format!("content-length: {length}\r\n")),
        None => head.push_str("transfer-encoding: chunked\r\n"),
    }
    head.push_str("\r\n");
    stream.write_all(head.as_bytes())
}

fn write_chunk(stream: &mut TcpStream, data: &[u8]) -> io::Result<()> {
    let mut chunk = format!("{:X}\r\n", data.len()).into_bytes();
    chunk.extend_from_slice(data);
    chunk.extend_from_slice(b"\r\n");
    stream.write_all(&chunk)
}

/// Plays a script after its head was written. True when the stream ended
/// cleanly and the connection can serve another request.
fn play(stream: &mut TcpStream, script: &EventScript, shared: &Shared) -> bool {
    let mut last_write = Instant::now();
    for (index, (delay, payload)) in script.lines.iter().enumerate() {
        let frame = format!("data: {payload}\n\n").into_bytes();
        if let End::Drop { lines, partial } = script.end
            && index == lines
        {
            if partial > 0 {
                let _ = write_chunk(stream, &frame[..partial.min(frame.len())]);
            }
            let _ = stream.shutdown(Shutdown::Both);
            return false;
        }
        let until = Instant::now() + delay.mul_f64(script.delay_scale);
        if !wait(
            stream,
            Some(until),
            script.keepalive_every,
            &mut last_write,
            shared,
        ) || write_chunk(stream, &frame).is_err()
        {
            return false;
        }
        last_write = Instant::now();
    }
    match script.end {
        End::Clean => write_chunk(stream, b"").is_ok(),
        End::Drop { .. } => {
            let _ = stream.shutdown(Shutdown::Both);
            false
        }
        End::Hold => {
            wait(
                stream,
                None,
                script.keepalive_every,
                &mut last_write,
                shared,
            );
            false
        }
    }
}

/// Plays a live stream after its head was written, taking what the test
/// gives as it comes. True when the test ended it cleanly.
fn play_live(stream: &mut TcpStream, live: &LiveStream, shared: &Shared) -> bool {
    let mut last_write = Instant::now();
    loop {
        let item = lock(&live.queue).pop_front();
        match item {
            Some(LiveItem::Payload(payload)) => {
                if write_chunk(stream, format!("data: {payload}\n\n").as_bytes()).is_err() {
                    return false;
                }
            }
            Some(LiveItem::End) => return write_chunk(stream, b"").is_ok(),
            Some(LiveItem::Cut) => {
                let _ = stream.shutdown(Shutdown::Both);
                return false;
            }
            None => {
                if !wait(
                    stream,
                    Some(Instant::now() + POLL),
                    None,
                    &mut last_write,
                    shared,
                ) {
                    return false;
                }
            }
        }
    }
}

/// The raw value of the first `name=value` pair of a query.
/// The server's answer to a rejoin naming a turn it does not hold.
const TURN_NOT_FOUND: &str =
    r#"{"detail": {"code": "turn_not_found", "message": "No attachable turn for this thread."}}"#;

/// A form-encoded query value as text: `+` is a space, `%XX` a byte.
fn form_decode(value: &str) -> String {
    let bytes = value.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut index = 0;
    while index < bytes.len() {
        let hex = bytes
            .get(index + 1..index + 3)
            .and_then(|hex| std::str::from_utf8(hex).ok())
            .and_then(|hex| u8::from_str_radix(hex, 16).ok());
        match (bytes[index], hex) {
            (b'%', Some(byte)) => {
                out.push(byte);
                index += 3;
            }
            (b'+', _) => {
                out.push(b' ');
                index += 1;
            }
            (byte, _) => {
                out.push(byte);
                index += 1;
            }
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn query_value<'a>(query: &'a str, name: &str) -> Option<&'a str> {
    query
        .split('&')
        .filter_map(|pair| pair.split_once('='))
        .find_map(|(key, value)| (key == name).then_some(value))
}

/// Waits until `until` (forever when `None`), writing keepalives as due.
/// False when the client hung up or the backend is stopping.
fn wait(
    stream: &mut TcpStream,
    until: Option<Instant>,
    keepalive_every: Option<Duration>,
    last_write: &mut Instant,
    shared: &Shared,
) -> bool {
    let mut probe = [0; 1024];
    loop {
        let now = Instant::now();
        if until.is_some_and(|until| now >= until) {
            return true;
        }
        if shared.stopping() {
            return false;
        }
        if let Some(every) = keepalive_every
            && now >= *last_write + every
        {
            if write_chunk(stream, KEEPALIVE).is_err() {
                return false;
            }
            *last_write = now;
        }
        // Reading doubles as the sleep and notices a client that hung up.
        // Anything the client sends meanwhile is discarded: fine while no
        // client pipelines a second request behind an unfinished answer.
        let step = until.map_or(POLL, |until| (until - now).min(POLL));
        let _ = stream.set_read_timeout(Some(step.max(Duration::from_millis(1))));
        match stream.read(&mut probe) {
            Ok(0) => return false,
            Ok(_) => {}
            Err(error) if is_wait(&error) => {}
            Err(_) => return false,
        }
    }
}
