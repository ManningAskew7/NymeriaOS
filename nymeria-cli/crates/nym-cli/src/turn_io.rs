//! One message's turn, driven to its end: claim the new thread when asked,
//! send the message, read the turn's stream, and rejoin the turn when the
//! stream is lost. The chat session and the one-shot both run their turns
//! through it, so the protocol (`nym_core::turn`) is driven in one place.
//!
//! The driver is a task of its own that hands out [`TurnUpdate`]s in order,
//! ending with exactly one [`TurnUpdate::Ended`]. It never writes to the
//! terminal or to standard error: every failure reaches the consumer as an
//! error event, reduced like any other, with the Python client's codes
//! (`api_auth_error`, `api_transport_error`, `turn_lost`,
//! `turn_replay_gap`), plus `attachment_error` for a file that cannot be
//! sent.
//!
//! A message's files are read here, off the event loop, just before it is
//! sent (`attach_io`): their bytes go into the request and nowhere else.
//!
//! Updates queue without bound. The driver keeps reading while the consumer
//! is busy (an editor open over the session), so a stream never idles out
//! because its reader was not reading; one turn's events are what can
//! queue.
//!
//! Dropping the [`TurnHandle`] stops the reading. It never stops the turn:
//! the server owns it, and stopping it is a request of its own
//! (`Client::stop`).

use std::path::PathBuf;

use nym_core::event::{Event, JsonMap, Parsed};
use nym_core::text::{sentence, size};
use nym_core::turn::{AttachEnd, Ending, Rejoin, StatusReport, Step, StreamEnd, TurnStream};
use nym_protocol::{Client, Delivery, Error, EventStream, Rejection, StreamItem};
use serde_json::Value;
use tokio::sync::mpsc;
use tokio::task::JoinHandle;

use crate::attach_io;
use crate::login::request_failed;

/// Why a stream that ended without the turn's end is rejoined (Python's
/// wording, kept for the `turn_lost` details).
const ENDED_WITHOUT_TERMINAL: &str = "chat stream ended without a terminal event";

/// One message to send.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TurnRequest {
    pub thread_id: String,
    pub message: String,
    /// Claim the thread first (`POST /threads/{id}/claim`): a thread this
    /// client just named. A refused claim sends nothing.
    pub claim_first: bool,
    /// Sent into a turn already running (the steering's `Send`): a stream
    /// lost before it took the thread is not rejoined, since the turn that
    /// would be found is the one it was sent into. Its end says it.
    pub steered: bool,
    /// Files to attach, read when the request is made. One that cannot be
    /// sent sends nothing.
    pub files: Vec<PathBuf>,
    /// The session's rule: a message that never left goes back to the
    /// composer. Its error says so.
    pub comes_back: bool,
}

/// What the driver hands out, in order.
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // Handed out one at a time.
pub enum TurnUpdate {
    /// The message's files are read (only when it has some): from now on
    /// the request goes out even if the session is left.
    Read,
    /// The new thread id was claimed (only with `claim_first`).
    Claimed,
    /// The backend took the message: its stream opened. Before this, the
    /// request is still on its way, and dropping the handle could cut it
    /// short.
    Sent,
    /// The stream's `turn_started`: the request took the thread. Never
    /// reduced; the session's steering reads it.
    Started(Parsed),
    /// Reduce this.
    Event(Parsed),
    /// An event too large to read was skipped.
    Oversized,
    /// The stream was lost and the driver is rejoining the turn: once per
    /// loss, before the first attempt. Not sent when the turn cannot be
    /// rejoined at all (an error event says so).
    Rejoining { cause: String },
    /// The turn's stream is open again after a loss: what follows continues
    /// the reply where it stopped. Sent when the rejoin stream opens, so a
    /// turn that is quiet for a while (a long tool) does not read as still
    /// rejoining.
    Rejoined,
    /// Always last, exactly once.
    Ended(TurnEnd),
}

/// How a turn's request went.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TurnEnd {
    /// `NotSent` when the backend certainly did not take the message (claim
    /// refused, request refused, never reached it); `Unanswered` when it was
    /// sent and no answer began; `Answered` once the backend took it.
    pub delivery: Delivery,
}

/// The consumer's end of a running driver.
#[derive(Debug)]
pub struct TurnHandle {
    updates: mpsc::UnboundedReceiver<TurnUpdate>,
    task: JoinHandle<()>,
}

impl TurnHandle {
    /// The next update; `None` after [`TurnUpdate::Ended`].
    pub async fn next(&mut self) -> Option<TurnUpdate> {
        self.updates.recv().await
    }
}

impl Drop for TurnHandle {
    fn drop(&mut self) {
        self.task.abort();
    }
}

/// Starts driving `request` on the current runtime.
pub fn spawn(client: Client, request: TurnRequest) -> TurnHandle {
    let (sender, updates) = mpsc::unbounded_channel();
    let task = tokio::spawn(async move {
        let out = Out(sender);
        let delivery = drive(&client, &request, &out).await;
        out.send(TurnUpdate::Ended(TurnEnd { delivery }));
    });
    TurnHandle { updates, task }
}

/// The sending side. A send fails only once the handle is gone, and then
/// the task is being aborted anyway.
struct Out(mpsc::UnboundedSender<TurnUpdate>);

impl Out {
    fn send(&self, update: TurnUpdate) {
        let _ = self.0.send(update);
    }

    fn event(&self, parsed: Parsed) {
        self.send(TurnUpdate::Event(parsed));
    }
}

/// Everything up to `Ended`; returns how the request went.
async fn drive(client: &Client, request: &TurnRequest, out: &Out) -> Delivery {
    let thread_id = request.thread_id.as_str();
    // Read before the claim: a file that cannot be sent leaves no thread.
    let attachments = if request.files.is_empty() {
        Vec::new()
    } else {
        let files = request.files.clone();
        let read = attach_io::off_the_loop(attach_io::DISK_WAIT, move |asking| {
            attach_io::read_files(&files, asking)
        })
        .await;
        match read {
            Ok(attachments) => {
                out.send(TurnUpdate::Read);
                attachments
            }
            Err(reason) => {
                out.event(error_event(thread_id, &reason, ATTACHMENT_ERROR));
                return Delivery::NotSent;
            }
        }
    };
    if request.claim_first {
        if let Err(error) = client.claim(thread_id).await {
            let why = sentence(&request_failed(client.base_url(), &error));
            let lead = "Could not start a new thread, so the message was not sent";
            let content = format!("{lead}: {why}{}", back(request));
            out.event(request_error(thread_id, &content, &error));
            return Delivery::NotSent;
        }
        out.send(TurnUpdate::Claimed);
    }
    let sent = client
        .chat_with_attachments(thread_id, &request.message, &attachments)
        .await;
    drop(attachments);
    let stream = match sent {
        Ok(stream) => stream,
        Err(error) => {
            let content = send_failed(client.base_url(), request, &error);
            out.event(request_error(thread_id, &content, &error));
            return delivery(&error);
        }
    };
    out.send(TurnUpdate::Sent);
    let mut protocol = TurnStream::new(thread_id);
    let (end, cause) = read_chat(stream, &mut protocol, out).await;
    match protocol.finish(end) {
        Ending::Finished | Ending::Recover { turn_id: None, .. } if request.steered => {}
        Ending::Finished => {}
        Ending::LocalDone(done) => out.event(done),
        Ending::Recover { turn_id, from_seq } => {
            rejoin(client, thread_id, turn_id.as_deref(), from_seq, &cause, out).await;
        }
    }
    Delivery::Answered
}

/// Reads the message's own stream to its end: how it ended, and why in
/// words when it did not end with the turn.
async fn read_chat(
    mut stream: EventStream,
    protocol: &mut TurnStream,
    out: &Out,
) -> (StreamEnd, String) {
    loop {
        match stream.next().await {
            Ok(Some(StreamItem::Payload(payload))) => {
                match protocol.accept_all(&payload.text) {
                    Some(parsed) if matches!(parsed.event, Event::TurnStarted { .. }) => {
                        out.send(TurnUpdate::Started(parsed));
                    }
                    Some(parsed) => out.event(parsed),
                    None => {}
                }
                if protocol.stopped() {
                    return (StreamEnd::Clean, String::new());
                }
            }
            Ok(Some(StreamItem::Oversized)) => out.send(TurnUpdate::Oversized),
            Ok(None) => return (StreamEnd::Clean, ENDED_WITHOUT_TERMINAL.to_owned()),
            Err(error) => return (StreamEnd::Dropped, error.to_string()),
        }
    }
}

/// Rejoins a turn whose stream was lost, until it ends or is given up.
async fn rejoin(
    client: &Client,
    thread_id: &str,
    turn_id: Option<&str>,
    from_seq: u64,
    cause: &str,
    out: &Out,
) {
    let (rejoin, step) = Rejoin::begin(thread_id, turn_id, from_seq, client.base_url(), cause);
    follow(client, thread_id, rejoin, step, Some(cause.to_owned()), out).await;
}

/// Why a turn this client did not start is read from where it stands (the
/// `turn_lost` details).
const FOLLOWING: &str = "following the end of a turn nym did not start";

/// Starts reading a turn this client did not start on `thread_id`: from its
/// first payload when `from_seq` is `None` (`Rejoin::watch`: an attached
/// turn, every event handed out to be drawn), else from `from_seq` after a
/// status check (a turn only followed to learn its end). The rejoin rules
/// of an own turn apply either way; `Ended` comes last, as for a message.
pub fn watch(
    client: Client,
    thread_id: String,
    turn_id: String,
    from_seq: Option<u64>,
) -> TurnHandle {
    let (sender, updates) = mpsc::unbounded_channel();
    let task = tokio::spawn(async move {
        let out = Out(sender);
        let (rejoin, step) = match from_seq {
            None => Rejoin::watch(&thread_id, &turn_id, client.base_url()),
            Some(from_seq) => Rejoin::begin(
                &thread_id,
                Some(&turn_id),
                from_seq,
                client.base_url(),
                FOLLOWING,
            ),
        };
        follow(&client, &thread_id, rejoin, step, None, &out).await;
        out.send(TurnUpdate::Ended(TurnEnd {
            delivery: Delivery::Answered,
        }));
    });
    TurnHandle { updates, task }
}

/// Runs [`Rejoin`] from `step` until the turn ends or is given up.
/// `unsaid_loss` is the loss that started it, said before the first status
/// check.
async fn follow(
    client: &Client,
    thread_id: &str,
    mut rejoin: Rejoin,
    mut step: Step,
    mut unsaid_loss: Option<String>,
    out: &Out,
) {
    // `Rejoining` is said before the next status check: first for the loss
    // that started this, then for each rejoined stream that is lost again;
    // `Rejoined` when a stream opens after one was said.
    let mut rejoining = false;
    loop {
        step = match step {
            Step::CheckStatus { after } => {
                if let Some(cause) = unsaid_loss.take() {
                    out.send(TurnUpdate::Rejoining { cause });
                    rejoining = true;
                }
                tokio::time::sleep(after).await;
                let status = client.status(thread_id).await.ok();
                rejoin.status(status.as_ref().map(|status| StatusReport {
                    processing: status.processing,
                    turn_id: status.turn.as_ref().map(|turn| turn.turn_id.as_str()),
                }))
            }
            Step::Attach { turn_id, from_seq } => {
                match client.attach(thread_id, Some(&turn_id), from_seq).await {
                    Ok(stream) => {
                        if std::mem::take(&mut rejoining) {
                            out.send(TurnUpdate::Rejoined);
                        }
                        let (end, lost) = read_attach(stream, &mut rejoin, out).await;
                        unsaid_loss = lost;
                        rejoin.attach_ended(end)
                    }
                    Err(Error::Rejected(rejection)) if matches!(rejection.status, 404 | 410) => {
                        rejoin.attach_ended(AttachEnd::Gone)
                    }
                    Err(_) => rejoin.attach_ended(AttachEnd::Failed),
                }
            }
            Step::Finished => return,
            Step::Lost(error) => {
                out.event(error);
                return;
            }
        };
    }
}

/// Reads a rejoin stream to its end: how it ended, and the reason when the
/// connection failed.
async fn read_attach(
    mut stream: EventStream,
    rejoin: &mut Rejoin,
    out: &Out,
) -> (AttachEnd, Option<String>) {
    loop {
        match stream.next().await {
            Ok(Some(StreamItem::Payload(payload))) => {
                if let Some(parsed) = rejoin.accept(&payload.text) {
                    out.event(parsed);
                }
            }
            Ok(Some(StreamItem::Oversized)) => out.send(TurnUpdate::Oversized),
            Ok(None) => return (AttachEnd::Clean, None),
            Err(error) => return (AttachEnd::Failed, Some(error.to_string())),
        }
    }
}

/// Whether the backend may have taken a message whose request failed. A
/// refusal (4xx) says it did not run the request; a 5xx may come from a
/// proxy while the backend behind it goes on.
pub fn delivery(error: &Error) -> Delivery {
    match error {
        Error::Rejected(rejection) if (400..500).contains(&rejection.status) => Delivery::NotSent,
        _ => error.delivery(),
    }
}

/// What the error of a message whose request failed says: whether the
/// backend has it, why, and where the text is now. For a message sent into
/// a running turn the reason alone: the steering says the rest.
fn send_failed(api_url: &str, request: &TurnRequest, error: &Error) -> String {
    let why = match error {
        Error::Rejected(rejection) if rejection.status == 413 => {
            return format!("{}{}", too_large(rejection), back(request));
        }
        _ => sentence(&request_failed(api_url, error)),
    };
    if request.steered {
        return why;
    }
    if delivery(error) == Delivery::NotSent {
        format!("The message was not sent: {why}{}", back(request))
    } else {
        format!(
            "Could not confirm that the backend took the message: {why} If it did, its reply \
             will be in the thread."
        )
    }
}

/// Where a message that never left is, for the end of its error.
const fn back(request: &TurnRequest) -> &'static str {
    if request.comes_back {
        " It is back in the composer."
    } else {
        ""
    }
}

/// The error event of a request that failed before its stream began, with
/// the Python client's codes.
fn request_error(thread_id: &str, content: &str, error: &Error) -> Parsed {
    let code = match error {
        Error::Rejected(rejection) if matches!(rejection.status, 401 | 403 | 404) => {
            "api_auth_error"
        }
        _ => "api_transport_error",
    };
    error_event(thread_id, content, code)
}

/// The code of the error event for a file this client could not send.
pub const ATTACHMENT_ERROR: &str = "attachment_error";

fn error_event(thread_id: &str, content: &str, code: &str) -> Parsed {
    Parsed {
        thread_id: Some(thread_id.to_owned()),
        seq: None,
        event: Event::Error {
            content: content.to_owned(),
            code: code.to_owned(),
            details: JsonMap::new(),
        },
    }
}

/// A message the backend refused for its files (413). Its detail has a code
/// and limits but no words (`api/routers/chat.py`
/// `_enforce_attachment_caps`), so the sentence is made here from them.
fn too_large(rejection: &Rejection) -> String {
    let detail: Value = serde_json::from_str(&rejection.message).unwrap_or(Value::Null);
    let number = |key: &str| detail.get(key).and_then(Value::as_u64);
    let model = match detail.get("model").and_then(Value::as_str).map(str::trim) {
        Some(model) if !model.is_empty() => format!(" for {model}"),
        _ => String::new(),
    };
    let refused = "The backend refused the message";
    match (
        rejection.code.as_deref(),
        number("limit_bytes"),
        number("limit"),
    ) {
        (Some("attachment_too_large"), Some(limit), _) => {
            let limit = size(limit);
            match detail
                .get("file_name")
                .and_then(Value::as_str)
                .map(str::trim)
            {
                Some(name) if !name.is_empty() => {
                    format!("{refused}: {name} is larger than the {limit} an image may be{model}.")
                }
                _ => format!("{refused}: an image is larger than the {limit} allowed{model}."),
            }
        }
        (Some("too_many_images"), _, Some(limit)) => {
            let carried = number("received").map_or_else(
                || "more images".to_owned(),
                |count| format!("{count} images"),
            );
            format!("{refused}: it carries {carried}, more than the {limit} allowed{model}.")
        }
        (Some("attachments_total_too_large"), Some(limit), _) => format!(
            "{refused}: its files together are larger than the {} allowed{model}.",
            size(limit)
        ),
        _ => format!("{refused} as too large."),
    }
}

/// The driver end to end against the mock backend. The reference for "no
/// event shown twice or missing" is the same turn read uninterrupted.
#[cfg(test)]
mod tests {
    use std::time::{Duration, Instant};

    use nym_core::event::{Event, Parsed};
    use nym_core::turn::{TURN_LOST_MESSAGE, TURN_UNCONFIRMED_MESSAGE, TurnStream};
    use nym_protocol::{Client, ClientConfig, Delivery, Rejection};
    use nym_testkit::backend::{EventScript, LiveStream, MockBackend, RecordedRequest, Reply};
    use serde_json::{Value, json};

    use super::{TurnEnd, TurnHandle, TurnRequest, TurnUpdate, spawn, watch};

    const THREAD: &str = "thread-1";
    const STATUS: &str = "/threads/thread-1/status";
    const ATTACH: &str = "/threads/thread-1/turn/stream";

    fn client(base_url: String) -> Client {
        Client::new(ClientConfig {
            token: Some("token-1".to_owned()),
            ..ClientConfig::new(base_url)
        })
        .unwrap()
    }

    fn request(claim_first: bool) -> TurnRequest {
        TurnRequest {
            thread_id: THREAD.to_owned(),
            message: "hello".to_owned(),
            claim_first,
            steered: false,
            files: Vec::new(),
            comes_back: false,
        }
    }

    /// Every update of one turn, which must end with exactly one `Ended`.
    async fn run(base_url: String, request: TurnRequest) -> Vec<TurnUpdate> {
        drain(spawn(client(base_url), request)).await
    }

    async fn drain(mut handle: TurnHandle) -> Vec<TurnUpdate> {
        let mut updates = Vec::new();
        tokio::time::timeout(Duration::from_secs(30), async {
            while let Some(update) = handle.next().await {
                updates.push(update);
            }
        })
        .await
        .expect("the driver ends");
        let ends = updates
            .iter()
            .filter(|update| matches!(update, TurnUpdate::Ended(_)))
            .count();
        assert_eq!(ends, 1, "{updates:#?}");
        assert!(
            matches!(updates.last(), Some(TurnUpdate::Ended(_))),
            "{updates:#?}"
        );
        updates
    }

    /// A whole turn, `turn_started` to `done`, seq 1 to 8.
    fn turn() -> Vec<String> {
        [
            json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": THREAD, "seq": 1}),
            json!({"type": "llm_call_started", "model": "m", "reasoning": false, "seq": 2}),
            json!({"type": "response", "content": "One ", "seq": 3}),
            json!({"type": "tool_call", "id": "c1", "name": "read", "args": {"path": "a"}, "seq": 4}),
            json!({"type": "tool_result", "id": "c1", "name": "read", "result": "ok", "seq": 5}),
            json!({"type": "response", "content": "two ", "seq": 6}),
            json!({"type": "response", "content": "three.", "seq": 7}),
            json!({"type": "done", "model": "m", "status": "complete", "seq": 8}),
        ]
        .iter()
        .map(Value::to_string)
        .collect()
    }

    fn script(payloads: &[String]) -> EventScript {
        payloads.iter().fold(EventScript::new(), |script, payload| {
            script.payload(Duration::ZERO, payload.clone())
        })
    }

    /// The turn as the server's buffer holds it: the attach frame first.
    fn buffer(payloads: &[String]) -> EventScript {
        let attach = json!({"type": "turn_attach", "thread_id": THREAD, "turn_id": "turn-1",
                            "state": "live", "last_seq": 8, "truncated": false});
        let mut all = vec![attach.to_string()];
        all.extend_from_slice(payloads);
        script(&all)
    }

    /// What the consumer gets from the whole turn read without a break.
    fn uninterrupted(payloads: &[String]) -> Vec<Parsed> {
        let mut protocol = TurnStream::new(THREAD);
        payloads
            .iter()
            .filter_map(|payload| protocol.accept(payload))
            .collect()
    }

    fn live_status() -> Reply {
        Reply::json(
            200,
            json!({"thread_id": THREAD, "processing": true,
                   "turn": {"turn_id": "turn-1", "state": "live", "last_seq": 8}})
            .to_string(),
        )
    }

    fn events(updates: &[TurnUpdate]) -> Vec<Parsed> {
        updates
            .iter()
            .filter_map(|update| match update {
                TurnUpdate::Event(parsed) => Some(parsed.clone()),
                _ => None,
            })
            .collect()
    }

    /// The updates as words, events by their `seq` (`lost` for an error).
    fn outline(updates: &[TurnUpdate]) -> Vec<String> {
        updates
            .iter()
            .filter(|update| !matches!(update, TurnUpdate::Started(_)))
            .map(|update| match update {
                TurnUpdate::Started(_) => unreachable!("filtered out"),
                TurnUpdate::Read => "read".to_owned(),
                TurnUpdate::Claimed => "claimed".to_owned(),
                TurnUpdate::Sent => "sent".to_owned(),
                TurnUpdate::Event(Parsed {
                    event: Event::Error { code, .. },
                    ..
                }) => code.clone(),
                TurnUpdate::Event(parsed) => {
                    format!(
                        "{}",
                        parsed.seq.map_or(-1, |seq| i64::try_from(seq).unwrap())
                    )
                }
                TurnUpdate::Oversized => "oversized".to_owned(),
                TurnUpdate::Rejoining { .. } => "rejoining".to_owned(),
                TurnUpdate::Rejoined => "rejoined".to_owned(),
                TurnUpdate::Ended(end) => format!("ended {:?}", end.delivery),
            })
            .collect()
    }

    fn sent<'a>(
        requests: &'a [RecordedRequest],
        method: &str,
        path: &str,
    ) -> Vec<&'a RecordedRequest> {
        requests
            .iter()
            .filter(|request| request.method == method && request.path == path)
            .collect()
    }

    fn error(parsed: &Parsed) -> (&str, &str, &serde_json::Map<String, Value>) {
        let Event::Error {
            content,
            code,
            details,
        } = &parsed.event
        else {
            panic!("an error: {parsed:?}")
        };
        (content, code, details)
    }

    #[tokio::test]
    async fn a_clean_turn_is_its_events_then_ended_answered() {
        let backend = MockBackend::start();
        backend.respond("POST", "/chat", Reply::events(script(&turn())));
        let updates = run(backend.base_url(), request(false)).await;

        assert_eq!(events(&updates), uninterrupted(&turn()));
        assert_eq!(
            outline(&updates),
            ["sent", "2", "3", "4", "5", "6", "7", "8", "ended Answered"]
        );
        let requests = backend.requests();
        assert_eq!(requests.len(), 1, "nothing but the message: {requests:?}");
        let body: Value = serde_json::from_slice(&requests[0].body).unwrap();
        assert_eq!(
            (body["thread_id"].as_str(), body["message"].as_str()),
            (Some(THREAD), Some("hello"))
        );
    }

    #[tokio::test]
    async fn turn_started_is_handed_out_in_its_place_and_never_as_an_event() {
        let backend = MockBackend::start();
        backend.respond("POST", "/chat", Reply::events(script(&turn())));
        let updates = run(backend.base_url(), request(false)).await;

        let started: Vec<usize> = updates
            .iter()
            .enumerate()
            .filter(|(_, update)| matches!(update, TurnUpdate::Started(_)))
            .map(|(at, _)| at)
            .collect();
        assert_eq!(started, [1], "once, right after sent: {updates:#?}");
        let TurnUpdate::Started(parsed) = &updates[1] else {
            unreachable!()
        };
        assert_eq!(
            parsed.event,
            Event::TurnStarted {
                turn_id: Some("turn-1".to_owned())
            }
        );
        // What is reduced is what it always was.
        assert_eq!(events(&updates), uninterrupted(&turn()));
    }

    /// A message sent into a running turn whose stream drops before it took
    /// the thread: the turn a rejoin would find is the one it was sent into,
    /// so its end is the stream's end.
    #[tokio::test]
    async fn a_steered_stream_lost_before_it_took_the_thread_is_not_rejoined() {
        let backend = MockBackend::start();
        let queued = [json!({"type": "queued", "content": "Waiting", "seq": 1}).to_string()];
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&queued).drop_after(1)),
        );
        backend.respond("GET", STATUS, live_status());
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn())));
        let steered = TurnRequest {
            steered: true,
            ..request(false)
        };
        let updates = run(backend.base_url(), steered).await;
        assert_eq!(outline(&updates), ["sent", "1", "ended Answered"]);
        let requests = backend.requests();
        assert!(sent(&requests, "GET", STATUS).is_empty(), "{requests:?}");
        assert!(sent(&requests, "GET", ATTACH).is_empty(), "{requests:?}");

        // The same stream, not steered: the turn is lost to this client,
        // and an error says so.
        let updates = run(backend.base_url(), request(false)).await;
        assert_eq!(
            outline(&updates),
            ["sent", "1", "turn_lost", "ended Answered"]
        );
    }

    #[tokio::test]
    async fn a_refused_message_is_one_error_and_says_whether_the_backend_took_it() {
        let backend = MockBackend::start();
        let cases = [
            (
                Reply::json(429, r#"{"detail": "At the turn limit; not started."}"#),
                "api_transport_error",
                Delivery::NotSent,
            ),
            (
                Reply::json(401, r#"{"detail": "Invalid API key"}"#),
                "api_auth_error",
                Delivery::NotSent,
            ),
            (
                Reply::json(404, r#"{"detail": "Not your thread"}"#),
                "api_auth_error",
                Delivery::NotSent,
            ),
            (
                Reply::raw(502, "text/html", "bad gateway"),
                "api_transport_error",
                Delivery::Answered,
            ),
            (
                Reply::hang_up(),
                "api_transport_error",
                Delivery::Unanswered,
            ),
        ];
        for (reply, code, delivery) in cases {
            backend.respond("POST", "/chat", reply);
            let updates = run(backend.base_url(), request(false)).await;
            assert_eq!(updates.len(), 2, "{updates:#?}");
            let found = events(&updates);
            assert_eq!(error(&found[0]).1, code, "{updates:#?}");
            assert_eq!(updates[1], TurnUpdate::Ended(TurnEnd { delivery }));
        }
        // The last case again, for its words.
        let typed = TurnRequest {
            comes_back: true,
            ..request(false)
        };
        let hung_up = run(backend.base_url(), typed).await;
        let failed = events(&hung_up);
        let said = error(&failed[0]).0;
        assert!(
            said.starts_with(
                "Could not confirm that the backend took the message: connection lost before the \
                 backend answered"
            ) && said.ends_with(". If it did, its reply will be in the thread."),
            "it may be there, so it is not said to be back: {said}"
        );

        // A dead token says so and how to sign in again, as a command's
        // answer does (SC18).
        backend.respond(
            "POST",
            "/chat",
            Reply::json(401, r#"{"detail": "Invalid API key"}"#),
        );
        let refused = events(&run(backend.base_url(), request(false)).await);
        let said = error(&refused[0]).0;
        assert!(
            said.starts_with(&format!(
                "The message was not sent: {} refused the token (",
                backend.base_url()
            )) && said.contains("Invalid API key")
                && said.contains("Run /login"),
            "{said}"
        );

        backend.respond(
            "POST",
            "/chat",
            Reply::json(429, r#"{"detail": "At the turn limit; not started."}"#),
        );
        let limited = run(backend.base_url(), request(false)).await;
        assert!(
            error(&events(&limited)[0])
                .0
                .contains("At the turn limit; not started.")
        );

        // Nothing listens: the message never left. A sentence says so, with
        // where the text is now when it comes back, and no error number.
        let nowhere = "http://127.0.0.1:1";
        let unreachable = run(nowhere.to_owned(), request(false)).await;
        assert_eq!(
            outline(&unreachable),
            ["api_transport_error", "ended NotSent"]
        );
        let not_sent =
            format!("The message was not sent: nothing answers at {nowhere} (connection refused).");
        assert_eq!(error(&events(&unreachable)[0]).0, not_sent);
        let typed = TurnRequest {
            comes_back: true,
            ..request(false)
        };
        assert_eq!(
            error(&events(&run(nowhere.to_owned(), typed).await)[0]).0,
            format!("{not_sent} It is back in the composer.")
        );
        assert!(
            sent(&backend.requests(), "GET", STATUS).is_empty(),
            "a refusal is never rejoined"
        );
    }

    /// EB28.
    #[tokio::test]
    async fn a_lost_stream_is_rejoined_from_the_last_payload_shown() {
        let backend = MockBackend::start();
        // Five payloads arrive, then the connection drops inside the sixth.
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&turn()).cut_after(5, 12)),
        );
        backend.respond("GET", STATUS, live_status());
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn())));
        let updates = run(backend.base_url(), request(false)).await;

        assert_eq!(events(&updates), uninterrupted(&turn()));
        assert_eq!(
            outline(&updates),
            [
                "sent",
                "2",
                "3",
                "4",
                "5",
                "rejoining",
                "rejoined",
                "6",
                "7",
                "8",
                "ended Answered"
            ]
        );
        let Some(TurnUpdate::Rejoining { cause }) = updates
            .iter()
            .find(|update| matches!(update, TurnUpdate::Rejoining { .. }))
        else {
            panic!("rejoining")
        };
        assert!(cause.starts_with("connection lost"), "{cause}");
        let requests = backend.requests();
        let attaches = sent(&requests, "GET", ATTACH);
        assert_eq!(attaches.len(), 1);
        assert_eq!(
            attaches[0].query.as_deref(),
            Some("from_seq=5&turn_id=turn-1")
        );
        assert_eq!(attaches[0].header("accept"), Some("text/event-stream"));
        assert!(
            sent(&requests, "POST", "/chat").len() == 1,
            "the message is never sent again"
        );
    }

    #[tokio::test]
    async fn a_rejoined_stream_lost_again_is_rejoined_at_once_where_it_stopped() {
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&turn()).drop_after(5)),
        );
        backend.respond("GET", STATUS, live_status());
        backend.respond_in_order(
            "GET",
            ATTACH,
            vec![
                // The attach frame and seq 6, then the connection drops.
                Reply::replay(buffer(&turn()).drop_after(2)),
                Reply::replay(buffer(&turn())),
            ],
        );
        let started = Instant::now();
        let updates = run(backend.base_url(), request(false)).await;

        assert_eq!(events(&updates), uninterrupted(&turn()));
        assert_eq!(
            outline(&updates),
            [
                "sent",
                "2",
                "3",
                "4",
                "5",
                "rejoining",
                "rejoined",
                "6",
                "rejoining",
                "rejoined",
                "7",
                "8",
                "ended Answered"
            ]
        );
        let requests = backend.requests();
        let queries: Vec<Option<&str>> = sent(&requests, "GET", ATTACH)
            .iter()
            .map(|request| request.query.as_deref())
            .collect();
        assert_eq!(
            queries,
            [
                Some("from_seq=5&turn_id=turn-1"),
                Some("from_seq=6&turn_id=turn-1")
            ]
        );
        // Events had flowed, so the second attempt did not wait 2 s.
        assert!(
            started.elapsed() < Duration::from_millis(1800),
            "{:?}",
            started.elapsed()
        );
    }

    /// The message's own stream: the error, and nothing more is read, even
    /// with the stream left open.
    #[tokio::test]
    async fn a_replay_gap_on_the_message_stream_ends_the_turn_at_once() {
        let backend = MockBackend::start();
        let mut payloads = turn()[..3].to_vec();
        payloads.push(json!({"type": "turn_replay_gap", "turn_id": "turn-1"}).to_string());
        payloads.push(turn()[3].clone());
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&payloads).hold_open()),
        );
        backend.respond("GET", STATUS, live_status());
        let started = Instant::now();
        let updates = run(backend.base_url(), request(false)).await;
        assert_eq!(
            outline(&updates),
            ["sent", "2", "3", "turn_replay_gap", "ended Answered"]
        );
        assert!(
            started.elapsed() < Duration::from_secs(5),
            "{:?}",
            started.elapsed()
        );
        assert!(
            sent(&backend.requests(), "GET", STATUS).is_empty(),
            "not rejoined"
        );
    }

    /// EB29: the server's turn buffers do not survive a restart.
    #[tokio::test]
    async fn a_restarted_backend_loses_the_turn_after_one_status_check() {
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&turn()).drop_after(3)),
        );
        backend.respond(
            "GET",
            STATUS,
            Reply::json(
                200,
                r#"{"thread_id": "thread-1", "processing": false, "turn": null}"#,
            ),
        );
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn())));
        let updates = run(backend.base_url(), request(false)).await;

        assert_eq!(
            outline(&updates),
            ["sent", "2", "3", "rejoining", "turn_lost", "ended Answered"]
        );
        let found = events(&updates);
        let (content, _, details) = error(&found[2]);
        assert_eq!(content, TURN_LOST_MESSAGE);
        assert_eq!(details["api_url"], backend.base_url());
        assert!(
            details["cause"]
                .as_str()
                .unwrap()
                .starts_with("connection lost"),
            "{details:?}"
        );
        let requests = backend.requests();
        assert_eq!(sent(&requests, "GET", STATUS).len(), 1);
        assert!(sent(&requests, "GET", ATTACH).is_empty());
    }

    /// Deviation D67.
    #[tokio::test]
    async fn a_stream_lost_before_its_turn_was_named_is_never_rejoined() {
        let backend = MockBackend::start();
        let queued = json!({"type": "queued", "message": "Waiting for the thread"}).to_string();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&[queued]).drop_after(1)),
        );
        // A live turn is there to adopt, and must not be.
        backend.respond("GET", STATUS, live_status());
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn())));
        let updates = run(backend.base_url(), request(false)).await;

        assert_eq!(
            outline(&updates),
            ["sent", "-1", "turn_lost", "ended Answered"]
        );
        let found = events(&updates);
        let (content, code, details) = error(&found[1]);
        assert_eq!((content, code), (TURN_UNCONFIRMED_MESSAGE, "turn_lost"));
        assert!(
            details["cause"]
                .as_str()
                .unwrap()
                .starts_with("connection lost")
        );
        let requests = backend.requests();
        assert!(sent(&requests, "GET", STATUS).is_empty(), "{requests:?}");
        assert!(sent(&requests, "GET", ATTACH).is_empty(), "{requests:?}");
    }

    #[tokio::test]
    async fn a_queued_message_whose_stream_drops_is_over_and_is_not_called_lost() {
        let backend = MockBackend::start();
        let payloads = [
            json!({"type": "queued", "message": "Waiting for the thread"}).to_string(),
            json!({"type": "prompt_queued", "prompt_id": "p1", "content": "hi"}).to_string(),
            // A copy of the running turn's output, as the queuer gets it.
            json!({"type": "response", "content": "another turn", "fanout": true}).to_string(),
        ];
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&payloads).drop_after(3)),
        );
        backend.respond("GET", STATUS, live_status());
        let updates = run(backend.base_url(), request(false)).await;

        // The server keeps the queued message: nothing says it was lost.
        assert_eq!(
            outline(&updates),
            ["sent", "-1", "-1", "-1", "ended Answered"]
        );
        let requests = backend.requests();
        assert!(sent(&requests, "GET", STATUS).is_empty(), "{requests:?}");
        assert!(sent(&requests, "GET", ATTACH).is_empty(), "{requests:?}");
    }

    /// Deviation D70.
    #[tokio::test]
    async fn another_turn_holding_the_thread_ends_the_rejoin_after_one_check() {
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&turn()).drop_after(3)),
        );
        backend.respond(
            "GET",
            STATUS,
            Reply::json(
                200,
                json!({"thread_id": THREAD, "processing": true,
                       "turn": {"turn_id": "turn-2", "state": "live", "last_seq": 4}})
                .to_string(),
            ),
        );
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn())));
        let started = std::time::Instant::now();
        let updates = run(backend.base_url(), request(false)).await;

        assert_eq!(
            outline(&updates),
            ["sent", "2", "3", "rejoining", "turn_lost", "ended Answered"]
        );
        // No waiting on a turn that can no longer be read.
        assert!(
            started.elapsed() < Duration::from_millis(1500),
            "{:?}",
            started.elapsed()
        );
        let requests = backend.requests();
        assert_eq!(sent(&requests, "GET", STATUS).len(), 1);
        assert!(sent(&requests, "GET", ATTACH).is_empty(), "{requests:?}");
    }

    #[tokio::test]
    async fn a_dispatched_turn_ends_on_a_local_done_naming_its_thread() {
        let backend = MockBackend::start();
        let target = json!({"thread_id": "thread-2", "title": "Other"});
        let payloads: Vec<String> = [
            json!({"type": "turn_started", "turn_id": "turn-1", "seq": 1}),
            json!({"type": "dispatched", "target_thread_id": "thread-2", "dispatched_to": target}),
            json!({"type": "response", "content": "From there."}),
        ]
        .iter()
        .map(Value::to_string)
        .collect();
        backend.respond("POST", "/chat", Reply::events(script(&payloads)));
        backend.respond("GET", STATUS, live_status());
        let updates = run(backend.base_url(), request(false)).await;

        let found = events(&updates);
        assert_eq!(found.len(), 3, "{updates:#?}");
        let Event::Done {
            status,
            dispatched_to,
            ..
        } = &found[2].event
        else {
            panic!("a local done: {updates:#?}")
        };
        assert_eq!(
            (status.as_str(), Value::Object(dispatched_to.clone())),
            ("complete", target)
        );
        assert_eq!(
            updates.last(),
            Some(&TurnUpdate::Ended(TurnEnd {
                delivery: Delivery::Answered
            }))
        );
        assert!(
            sent(&backend.requests(), "GET", STATUS).is_empty(),
            "not rejoined"
        );
    }

    #[tokio::test]
    async fn a_refused_claim_sends_nothing_and_an_accepted_one_comes_first() {
        let backend = MockBackend::start();
        backend.respond("POST", "/chat", Reply::events(script(&turn())));
        backend.respond(
            "POST",
            "/threads/thread-1/claim",
            Reply::json(404, r#"{"detail": "Not found"}"#),
        );
        let refused = run(backend.base_url(), request(true)).await;
        assert_eq!(outline(&refused), ["api_auth_error", "ended NotSent"]);
        assert_eq!(
            error(&events(&refused)[0]).0,
            "Could not start a new thread, so the message was not sent: HTTP 404: Not found."
        );
        assert!(sent(&backend.requests(), "POST", "/chat").is_empty());
        // A dead token is said as one, with what to do about it.
        backend.respond(
            "POST",
            "/threads/thread-1/claim",
            Reply::json(401, r#"{"detail": "Token expired"}"#),
        );
        let refused = run(backend.base_url(), request(true)).await;
        let said = error(&events(&refused)[0]).0.to_owned();
        assert!(
            said.starts_with(&format!(
                "Could not start a new thread, so the message was not sent: {} refused the token \
                 (HTTP 401: Token expired)",
                backend.base_url()
            )) && said.contains("Run /login"),
            "{said}"
        );

        backend.respond(
            "POST",
            "/threads/thread-1/claim",
            Reply::json(200, r#"{"owner": "default"}"#),
        );
        let claimed = run(backend.base_url(), request(true)).await;
        assert_eq!(outline(&claimed)[..2], ["claimed", "sent"]);
        assert_eq!(events(&claimed), uninterrupted(&turn()));
        let order: Vec<String> = backend
            .requests()
            .into_iter()
            .map(|request| request.path)
            .collect();
        assert_eq!(
            order,
            [
                "/threads/thread-1/claim",
                "/threads/thread-1/claim",
                "/threads/thread-1/claim",
                "/chat"
            ]
        );

        // Without `claim_first`, nothing is claimed.
        let plain = run(backend.base_url(), request(false)).await;
        assert_eq!(outline(&plain)[..2], ["sent", "2"]);
        assert_eq!(
            sent(&backend.requests(), "POST", "/threads/thread-1/claim").len(),
            3
        );
    }

    /// Deviation D68: Python's client rejoins once more here, finds nothing
    /// after the end, and reports the finished turn as lost.
    #[tokio::test]
    async fn the_turns_end_is_final_however_its_rejoin_stream_then_ends() {
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&turn()).drop_after(5)),
        );
        backend.respond("GET", STATUS, live_status());
        // From seq 5: the attach frame, 6, 7 and the done; then a drop.
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn()).drop_after(4)));
        let updates = run(backend.base_url(), request(false)).await;

        assert_eq!(events(&updates), uninterrupted(&turn()));
        assert_eq!(sent(&backend.requests(), "GET", ATTACH).len(), 1);
        assert_eq!(sent(&backend.requests(), "GET", STATUS).len(), 1);
    }

    #[tokio::test]
    async fn a_turn_the_server_cannot_replay_whole_is_lost() {
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&turn()).drop_after(5)),
        );
        backend.respond("GET", STATUS, live_status());
        let mut gapped = turn()[..6].to_vec();
        gapped.push(json!({"type": "turn_replay_gap", "turn_id": "turn-1"}).to_string());
        // Never sent by a server after a gap; ignored if it were.
        gapped.push(turn()[6].clone());
        backend.respond("GET", ATTACH, Reply::replay(buffer(&gapped)));
        let updates = run(backend.base_url(), request(false)).await;
        assert_eq!(
            outline(&updates),
            [
                "sent",
                "2",
                "3",
                "4",
                "5",
                "rejoining",
                "rejoined",
                "6",
                "turn_lost",
                "ended Answered"
            ]
        );

        for (status, code) in [(410, "turn_replay_gap"), (404, "turn_not_found")] {
            let backend = MockBackend::start();
            backend.respond(
                "POST",
                "/chat",
                Reply::events(script(&turn()).drop_after(5)),
            );
            backend.respond("GET", STATUS, live_status());
            backend.respond(
                "GET",
                ATTACH,
                Reply::json(
                    status,
                    json!({"detail": {"code": code, "message": "no"}}).to_string(),
                ),
            );
            let updates = run(backend.base_url(), request(false)).await;
            assert_eq!(
                outline(&updates),
                [
                    "sent",
                    "2",
                    "3",
                    "4",
                    "5",
                    "rejoining",
                    "turn_lost",
                    "ended Answered"
                ],
                "{status}"
            );
            assert_eq!(
                sent(&backend.requests(), "GET", ATTACH).len(),
                1,
                "{status}"
            );
        }
    }

    #[tokio::test]
    async fn another_turn_on_an_idle_thread_is_never_joined() {
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&turn()).drop_after(3)),
        );
        backend.respond(
            "GET",
            STATUS,
            Reply::json(
                200,
                r#"{"thread_id": "thread-1", "processing": false, "turn": {"turn_id": "turn-2", "state": "done"}}"#,
            ),
        );
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn())));
        let updates = run(backend.base_url(), request(false)).await;
        assert_eq!(
            outline(&updates),
            ["sent", "2", "3", "rejoining", "turn_lost", "ended Answered"]
        );
        assert!(sent(&backend.requests(), "GET", ATTACH).is_empty());
    }

    #[tokio::test]
    async fn a_status_that_cannot_be_read_is_asked_again_two_seconds_later() {
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/chat",
            Reply::events(script(&turn()).drop_after(5)),
        );
        backend.respond_in_order(
            "GET",
            STATUS,
            vec![Reply::json(500, r#"{"detail": "busy"}"#), live_status()],
        );
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn())));
        let started = Instant::now();
        let updates = run(backend.base_url(), request(false)).await;
        let took = started.elapsed();

        assert_eq!(events(&updates), uninterrupted(&turn()));
        assert_eq!(
            outline(&updates),
            [
                "sent",
                "2",
                "3",
                "4",
                "5",
                "rejoining",
                "rejoined",
                "6",
                "7",
                "8",
                "ended Answered"
            ],
            "one loss, said once"
        );
        assert_eq!(sent(&backend.requests(), "GET", STATUS).len(), 2);
        assert!(
            took >= Duration::from_secs(2) && took < Duration::from_secs(4),
            "{took:?}"
        );
    }

    #[tokio::test]
    async fn dropping_the_handle_stops_reading_and_never_stops_the_turn() {
        let backend = MockBackend::start();
        let stream = LiveStream::new();
        backend.respond("POST", "/chat", Reply::live(&stream));
        backend.respond("GET", STATUS, live_status());
        let mut handle = spawn(client(backend.base_url()), request(false));
        for payload in &turn()[..3] {
            stream.send(payload.clone());
        }
        let sent = tokio::time::timeout(Duration::from_secs(10), handle.next()).await;
        assert!(matches!(sent, Ok(Some(TurnUpdate::Sent))), "{sent:?}");
        let first = tokio::time::timeout(Duration::from_secs(10), handle.next()).await;
        assert!(
            matches!(first, Ok(Some(TurnUpdate::Started(_)))),
            "{first:?}"
        );
        let second = tokio::time::timeout(Duration::from_secs(10), handle.next()).await;
        assert!(
            matches!(second, Ok(Some(TurnUpdate::Event(_)))),
            "{second:?}"
        );
        drop(handle);
        // A driver still reading would see this drop and start rejoining.
        stream.cut();
        tokio::time::sleep(Duration::from_millis(400)).await;
        let paths: Vec<String> = backend
            .requests()
            .into_iter()
            .map(|request| request.path)
            .collect();
        assert_eq!(paths, ["/chat"], "no status check, and no stop");
    }

    // ----- files: read when sent (A1, A7, Q4) ------------------------------

    #[tokio::test]
    async fn a_messages_files_are_read_when_it_is_sent_and_go_in_its_request() {
        let backend = MockBackend::start();
        backend.respond("POST", "/chat", Reply::events(script(&turn())));
        let dir = crate::test_dir::TestDir::new("turn-files");
        std::fs::write(dir.join("notes.md"), "# twelve byte").expect("written");
        std::fs::write(dir.join("p.png"), [0x89, b'P', b'N', b'G']).expect("written");
        let request = TurnRequest {
            message: "see".to_owned(),
            files: vec![dir.join("notes.md"), dir.join("p.png")],
            ..request(false)
        };
        let updates = run(backend.base_url(), request).await;
        let outline = outline(&updates);
        assert_eq!(
            (outline.first(), outline.get(1)),
            (Some(&"read".to_owned()), Some(&"sent".to_owned())),
            "read, then sent: {outline:?}"
        );
        assert_eq!(outline.last().map(String::as_str), Some("ended Answered"));
        let requests = backend.requests();
        let chat = sent(&requests, "POST", "/chat");
        assert_eq!(chat.len(), 1);
        let files: Vec<(&str, &str, &str, &str, Option<usize>)> = chat[0]
            .attachments
            .iter()
            .map(|file| {
                (
                    file.file_type.as_str(),
                    file.mime_type.as_str(),
                    file.file_name.as_str(),
                    file.data_type.as_str(),
                    file.bytes,
                )
            })
            .collect();
        assert_eq!(
            files,
            [
                (
                    "document",
                    "text/markdown",
                    "notes.md",
                    "text/markdown",
                    Some(13)
                ),
                ("image", "image/png", "p.png", "image/png", Some(4)),
            ]
        );
        let body: Value = serde_json::from_slice(&chat[0].body).expect("a JSON body");
        assert_eq!(body["message"], "see");
    }

    #[tokio::test]
    async fn a_file_that_cannot_be_read_sends_nothing_and_says_why() {
        // Not even the claim: no thread is left behind.
        let backend = MockBackend::start();
        let dir = crate::test_dir::TestDir::new("turn-gone");
        let gone = dir.join("gone.md");
        let request = TurnRequest {
            files: vec![gone.clone()],
            ..request(true)
        };
        let updates = run(backend.base_url(), request).await;
        assert_eq!(outline(&updates), ["attachment_error", "ended NotSent"]);
        let reason = nym_core::attach::not_found(&gone.display().to_string());
        assert_eq!(error(&events(&updates)[0]).0, reason);
        assert!(backend.requests().is_empty(), "{:?}", backend.requests());
    }

    #[tokio::test]
    async fn a_message_the_server_refuses_for_its_files_says_so_from_the_code() {
        // A7: the 413's detail has a code and limits, no words.
        let backend = MockBackend::start();
        backend.respond(
            "POST",
            "/chat",
            Reply::attachment_too_large("big.png", 5 * 1024 * 1024, "claude-x"),
        );
        let updates = run(backend.base_url(), request(false)).await;
        assert_eq!(outline(&updates), ["api_transport_error", "ended NotSent"]);
        assert_eq!(
            error(&events(&updates)[0]).0,
            "The backend refused the message: big.png is larger than the 5 MB an image may be for \
             claude-x."
        );
    }

    #[test]
    fn each_refusal_code_has_its_sentence_and_a_limit_reads_as_a_size() {
        let rejection = |code: &str, detail: Value| Rejection {
            status: 413,
            message: detail.to_string(),
            code: Some(code.to_owned()),
            retry_after: None,
        };
        assert_eq!(
            super::too_large(&rejection(
                "too_many_images",
                json!({"code": "too_many_images", "limit": 4, "received": 6, "model": "m"})
            )),
            "The backend refused the message: it carries 6 images, more than the 4 allowed for m."
        );
        assert_eq!(
            super::too_large(&rejection(
                "attachments_total_too_large",
                json!({"code": "attachments_total_too_large", "limit_bytes": 33_554_432})
            )),
            "The backend refused the message: its files together are larger than the 32 MB \
             allowed."
        );
        assert_eq!(
            super::too_large(&rejection(
                "attachment_too_large",
                json!({"code": "attachment_too_large", "limit_bytes": 3_932_160, "model": ""})
            )),
            "The backend refused the message: an image is larger than the 3.8 MB allowed."
        );
        assert_eq!(
            super::too_large(&rejection("other", json!({}))),
            "The backend refused the message as too large."
        );
    }

    // A turn this client did not start (`watch`): drawn from its first
    // payload, or only followed to its end; the rejoin rules either way.

    #[tokio::test]
    async fn a_watched_turn_is_read_from_its_first_payload_and_a_loss_is_rejoined() {
        let backend = MockBackend::start();
        backend.respond("GET", STATUS, live_status());
        backend.respond_in_order(
            "GET",
            ATTACH,
            vec![
                // The attach frame and seq 1 to 4, then the connection drops.
                Reply::replay(buffer(&turn()).drop_after(5)),
                Reply::replay(buffer(&turn())),
            ],
        );
        let handle = watch(
            client(backend.base_url()),
            THREAD.to_owned(),
            "turn-1".to_owned(),
            None,
        );
        let updates = drain(handle).await;
        // `turn_started` is not handed out: the watcher knows the turn.
        assert_eq!(
            outline(&updates),
            [
                "2",
                "3",
                "4",
                "rejoining",
                "rejoined",
                "5",
                "6",
                "7",
                "8",
                "ended Answered"
            ]
        );
        let requests = backend.requests();
        let queries: Vec<Option<&str>> = sent(&requests, "GET", ATTACH)
            .iter()
            .map(|request| request.query.as_deref())
            .collect();
        assert_eq!(
            queries,
            [
                Some("from_seq=0&turn_id=turn-1"),
                Some("from_seq=4&turn_id=turn-1")
            ]
        );
        assert_eq!(
            sent(&requests, "GET", STATUS).len(),
            1,
            "after the loss only"
        );
    }

    #[tokio::test]
    async fn a_followed_turn_is_read_from_where_it_stands_after_a_status_check() {
        let backend = MockBackend::start();
        backend.respond("GET", STATUS, live_status());
        backend.respond("GET", ATTACH, Reply::replay(buffer(&turn())));
        let handle = watch(
            client(backend.base_url()),
            THREAD.to_owned(),
            "turn-1".to_owned(),
            Some(6),
        );
        let updates = drain(handle).await;
        assert_eq!(
            outline(&updates),
            ["7", "8", "ended Answered"],
            "nothing said"
        );
        let requests = backend.requests();
        let attach = sent(&requests, "GET", ATTACH);
        assert_eq!(attach.len(), 1);
        assert_eq!(
            attach[0].query.as_deref(),
            Some("from_seq=6&turn_id=turn-1")
        );
    }

    #[tokio::test]
    async fn a_watched_turn_the_server_no_longer_holds_ends_with_turn_lost() {
        let backend = MockBackend::start();
        backend.respond(
            "GET",
            STATUS,
            Reply::json(200, json!({"processing": false}).to_string()),
        );
        let handle = watch(
            client(backend.base_url()),
            THREAD.to_owned(),
            "turn-1".to_owned(),
            None,
        );
        let updates = drain(handle).await;
        assert_eq!(
            outline(&updates),
            ["turn_lost", "ended Answered"],
            "{updates:#?}"
        );
    }
}
