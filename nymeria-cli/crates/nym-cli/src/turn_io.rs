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
//! `turn_replay_gap`).
//!
//! Updates queue without bound. The driver keeps reading while the consumer
//! is busy (an editor open over the session), so a stream never idles out
//! because its reader was not reading; one turn's events are what can
//! queue.
//!
//! Dropping the [`TurnHandle`] stops the reading. It never stops the turn:
//! the server owns it, and stopping it is a request of its own
//! (`Client::stop`).

use nym_core::event::{Event, JsonMap, Parsed};
use nym_core::turn::{AttachEnd, Ending, Rejoin, StatusReport, Step, StreamEnd, TurnStream};
use nym_protocol::{Client, Delivery, Error, EventStream, StreamItem};
use tokio::sync::mpsc;
use tokio::task::JoinHandle;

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
}

/// What the driver hands out, in order.
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // Handed out one at a time.
pub enum TurnUpdate {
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
    if request.claim_first {
        if let Err(error) = client.claim(thread_id).await {
            let content = format!("Cannot start a new thread: {error}");
            out.event(request_error(thread_id, &content, &error));
            return Delivery::NotSent;
        }
        out.send(TurnUpdate::Claimed);
    }
    let stream = match client.chat(thread_id, &request.message).await {
        Ok(stream) => stream,
        Err(error) => {
            out.event(request_error(thread_id, &error.to_string(), &error));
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

/// Runs [`Rejoin`] until the turn ends or is given up.
async fn rejoin(
    client: &Client,
    thread_id: &str,
    turn_id: Option<&str>,
    from_seq: u64,
    cause: &str,
    out: &Out,
) {
    let (mut rejoin, mut step) =
        Rejoin::begin(thread_id, turn_id, from_seq, client.base_url(), cause);
    // `Rejoining` is said before the next status check: first for the loss
    // that started this, then for each rejoined stream that is lost again.
    let mut unsaid_loss = Some(cause.to_owned());
    loop {
        step = match step {
            Step::CheckStatus { after } => {
                if let Some(cause) = unsaid_loss.take() {
                    out.send(TurnUpdate::Rejoining { cause });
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
                        out.send(TurnUpdate::Rejoined);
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
fn delivery(error: &Error) -> Delivery {
    match error {
        Error::Rejected(rejection) if (400..500).contains(&rejection.status) => Delivery::NotSent,
        _ => error.delivery(),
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

/// The driver end to end against the mock backend. The reference for "no
/// event shown twice or missing" is the same turn read uninterrupted.
#[cfg(test)]
mod tests {
    use std::time::{Duration, Instant};

    use nym_core::event::{Event, Parsed};
    use nym_core::turn::{TURN_LOST_MESSAGE, TURN_UNCONFIRMED_MESSAGE, TurnStream};
    use nym_protocol::{Client, ClientConfig, Delivery};
    use nym_testkit::backend::{EventScript, LiveStream, MockBackend, RecordedRequest, Reply};
    use serde_json::{Value, json};

    use super::{TurnEnd, TurnRequest, TurnUpdate, spawn};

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
        }
    }

    /// Every update of one turn, which must end with exactly one `Ended`.
    async fn run(base_url: String, request: TurnRequest) -> Vec<TurnUpdate> {
        let mut handle = spawn(client(base_url), request);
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
        let hung_up = run(backend.base_url(), request(false)).await;
        assert!(
            error(&events(&hung_up)[0])
                .0
                .contains("connection lost before the backend answered")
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

        // Nothing listens: the message never left.
        let unreachable = run("http://127.0.0.1:1".to_owned(), request(false)).await;
        assert_eq!(
            outline(&unreachable),
            ["api_transport_error", "ended NotSent"]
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
            "Cannot start a new thread: HTTP 404: Not found"
        );
        assert!(sent(&backend.requests(), "POST", "/chat").is_empty());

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
                "/chat"
            ]
        );

        // Without `claim_first`, nothing is claimed.
        let plain = run(backend.base_url(), request(false)).await;
        assert_eq!(outline(&plain)[..2], ["sent", "2"]);
        assert_eq!(
            sent(&backend.requests(), "POST", "/threads/thread-1/claim").len(),
            2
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
}
