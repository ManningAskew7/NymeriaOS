//! The stream a chat request gets while another turn holds its thread.

use serde_json::{Value, json};

use super::{LiveItem, LiveStream, Reply};

/// The answer to a chat request that arrives while another turn holds the
/// thread (`core/agent.py` `astream`, its busy branch, run by
/// `core/turn_runner.py`): the receipt, then whatever the test says became
/// of the message. Every payload is shaped as the server writes it, the
/// thread id last; none carries a `seq`, as a queued request's never do.
///
/// ```no_run
/// # use nym_testkit::backend::{LiveStream, MockBackend, QueuedStream, Reply};
/// # let backend = MockBackend::start();
/// let holder = LiveStream::new();
/// let queued = QueuedStream::new("thread-1", "prompt-1");
/// backend.respond_in_order("POST", "/chat", vec![Reply::live(&holder), queued.reply()]);
/// backend.respond("DELETE", "/threads/thread-1/queue/prompt-1", queued.withdrawal());
/// // ... once the second request arrived:
/// queued.receipt(1);
/// holder.send(queued.injection("second", Some(7))); // the turn read it
/// queued.injected("second");
/// queued.absorbed();
/// ```
#[derive(Clone, Debug)]
pub struct QueuedStream {
    live: LiveStream,
    thread_id: String,
    prompt_id: String,
}

/// The server's words for a queued message a stop hands back
/// (`RESTORED_ERROR_CONTENT`).
const RESTORED: &str = "Turn stopped; this queued message was returned to you unprocessed.";
/// ... and for one withdrawn (`PendingPromptQueue.withdraw`).
const WITHDRAWN: &str = "Queued prompt withdrawn.";

impl QueuedStream {
    /// A queued request on `thread_id` whose receipt will name `prompt_id`.
    #[must_use]
    pub fn new(thread_id: &str, prompt_id: &str) -> Self {
        Self {
            live: LiveStream::new(),
            thread_id: thread_id.to_owned(),
            prompt_id: prompt_id.to_owned(),
        }
    }

    /// The reply that serves this stream: register it for the request it
    /// answers (`MockBackend::respond_in_order` on `POST /chat`, after the
    /// holder's).
    #[must_use]
    pub fn reply(&self) -> Reply {
        Reply::live(&self.live)
    }

    /// The receipt: the legacy `queued`, then `prompt_queued` with the
    /// prompt id, the queue's thread (`queue_thread_id`) and the place in
    /// the queue (from 1).
    pub fn receipt(&self, position: u32) {
        self.send_value(json!({
            "type": "queued", "content": "Waiting for current turn to halt...",
            "holder": "user", "held_seconds": 1.6,
        }));
        self.send_value(json!({
            "type": "prompt_queued", "prompt_id": self.prompt_id,
            "queue_thread_id": self.thread_id, "position": position,
            "holder": "user", "held_seconds": 1.6, "source": "user",
        }));
    }

    /// The `prompt_injected` that says the running turn read this message
    /// (`text`), as one batch of one: for the holder's stream give its
    /// `seq`, for this stream's mirror none ([`QueuedStream::injected`]).
    #[must_use]
    pub fn injection(&self, text: &str, seq: Option<u64>) -> String {
        let mut payload = json!({
            "type": "prompt_injected", "batch_id": format!("batch-{}", self.prompt_id),
            "count": 1, "prompt_ids": [self.prompt_id], "sources": ["user"],
            "prompts": [{
                "id": format!("entry-{}", self.prompt_id), "position": 1, "total": 1,
                "prompt_id": self.prompt_id, "message_id": format!("message-{}", self.prompt_id),
                "source": "user", "source_label": "default", "user_id": "user-1",
                "enqueued_at": 946_684_800.0, "text": text, "model_content": text,
            }],
            "thread_id": self.thread_id,
        });
        if let Some(seq) = seq {
            payload["seq"] = Value::from(seq);
        }
        payload.to_string()
    }

    /// This stream's mirror of the turn reading the message. The turn's
    /// further output, mirrored, is the test's to [`QueuedStream::send`].
    pub fn injected(&self, text: &str) {
        self.live.send(self.injection(text, None));
    }

    /// The turn that read the message finished: `prompt_absorbed`, `done`,
    /// and a clean end.
    pub fn absorbed(&self) {
        self.send_value(json!({"type": "prompt_absorbed"}));
        self.finish();
    }

    /// The message ended unread: an `error` with `code` and `content`
    /// (`withdrawn`, `restored`, `queue_overflow`, ...), `done`, and a clean
    /// end.
    pub fn refused(&self, code: &str, content: &str) {
        self.send_value(json!({"type": "error", "code": code, "content": content}));
        self.finish();
    }

    /// A stop handed the message back ([`QueuedStream::refused`] with code
    /// `restored` and the server's words).
    pub fn restored(&self) {
        self.refused("restored", RESTORED);
    }

    /// The message became a turn of its own (the thread came free before a
    /// turn read it): `turn_started` with `turn_id`. The turn's payloads
    /// and its end are the test's.
    pub fn took_the_thread(&self, turn_id: &str) {
        self.send_value(json!({"type": "turn_started", "turn_id": turn_id, "seq": 1}));
    }

    /// The withdraw route's answer for this message when it is still
    /// queued: `200 {"withdrawn": true}`, and this stream ends as the server
    /// ends it (`error` code `withdrawn`, `done`), just before the answer is
    /// written.
    #[must_use]
    pub fn withdrawal(&self) -> Reply {
        let mut reply = Reply::withdrawn();
        reply.effects.push((
            self.live.clone(),
            vec![
                LiveItem::Payload(
                    self.stamped(
                        json!({"type": "error", "code": "withdrawn", "content": WITHDRAWN}),
                    ),
                ),
                LiveItem::Payload(self.stamped(self.done())),
                LiveItem::End,
            ],
        ));
        reply
    }

    /// Any payload, as given.
    pub fn send(&self, payload: impl Into<String>) {
        self.live.send(payload);
    }

    /// Ends the stream cleanly.
    pub fn end(&self) {
        self.live.end();
    }

    /// Drops the connection.
    pub fn cut(&self) {
        self.live.cut();
    }

    fn finish(&self) {
        self.send_value(self.done());
        self.live.end();
    }

    fn done(&self) -> Value {
        json!({"type": "done", "context_stats": null, "model": null})
    }

    fn send_value(&self, payload: Value) {
        self.live.send(self.stamped(payload));
    }

    /// `payload` with the thread id the runner adds last.
    fn stamped(&self, mut payload: Value) -> String {
        payload["thread_id"] = Value::from(self.thread_id.as_str());
        payload.to_string()
    }
}
