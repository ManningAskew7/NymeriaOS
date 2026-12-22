//! The account's event feed: a thread's new title, an agent's request to
//! change this client's status bar, a prompt waiting for the user's
//! approval (which opens a form), and turns this client did not start. One
//! of those on the open thread is the watcher's (`model/watching.rs`): it
//! attaches to the turn's own stream, and draws a task from the events here
//! only when there is no such stream. What other threads do changes nothing
//! on screen but a prompt's notice.
//!
//! The listener is one task. It connects, forwards each event, and when the
//! stream ends for any reason connects again, waiting longer each time the
//! backend is not there (1 s doubling to 30 s). The Python client's feed
//! retries every second forever, because its backoff is reset by an error
//! it swallows; this one backs off for real.
//!
//! An idle session wakes for nothing but this stream's keepalives, which
//! end inside the stream reader and never reach the session loop.
//!
//! Each connection has its own [`Feed`]: what an old connection sent and
//! the session had not read yet goes with it, never taken for the new one's.

use std::time::Duration;

use nym_core::watch::FeedEvent;
use nym_protocol::{Client, Error, StreamItem};
use tokio::sync::mpsc;
use tokio::time::Instant;

use super::model::FeedItem;
use crate::connect::Backend;

const FIRST_DELAY: Duration = Duration::from_secs(1);
const MAX_DELAY: Duration = Duration::from_secs(30);
/// A stream that stayed up this long was a working connection: the next
/// attempt starts over at the first delay.
const HEALTHY_AFTER: Duration = Duration::from_secs(10);

/// One connection's feed: its listener, and what it sent that the session
/// has not read yet. Dropping it ends the listener and drops those.
pub struct Feed {
    listener: tokio::task::JoinHandle<()>,
    items: mpsc::UnboundedReceiver<FeedItem>,
}

impl Feed {
    pub fn start(client: Client) -> Self {
        let (sender, items) = mpsc::unbounded_channel();
        Self {
            listener: tokio::spawn(listen(client, sender)),
            items,
        }
    }

    /// The next item; `None` once the listener has ended.
    pub async fn next(&mut self) -> Option<FeedItem> {
        self.items.recv().await
    }
}

impl Drop for Feed {
    fn drop(&mut self) {
        self.listener.abort();
    }
}

/// Listens until the receiver goes away.
async fn listen(client: Client, items: mpsc::UnboundedSender<FeedItem>) {
    let mut delay = FIRST_DELAY;
    // Said only when it changes: a backend that stays away is one piece of
    // news, not one per attempt.
    let mut said: Option<FeedItem> = None;
    let mut say = |state: FeedItem| {
        if said.as_ref() == Some(&state) {
            return !items.is_closed();
        }
        said = Some(state.clone());
        items.send(state).is_ok()
    };
    loop {
        let opened = Instant::now();
        let down = match client.feed().await {
            Ok(mut stream) => {
                if !say(FeedItem::Up) {
                    return;
                }
                // Until the stream ends or fails; either way, connect again.
                while let Ok(Some(item)) = stream.next().await {
                    let StreamItem::Payload(payload) = item else {
                        continue;
                    };
                    if let Some(item) = feed_item(&payload.text)
                        && items.send(item).is_err()
                    {
                        return;
                    }
                }
                None
            }
            Err(error) => Some(attempt(&error)),
        };
        if !say(FeedItem::Down(down)) {
            return;
        }
        if opened.elapsed() >= HEALTHY_AFTER {
            delay = FIRST_DELAY;
        }
        tokio::time::sleep(delay).await;
        delay = next_delay(delay);
    }
}

/// What a failed attempt to connect says of the backend. One that refuses
/// the token works: a new token is what helps (D191).
fn attempt(error: &Error) -> Backend {
    match error {
        Error::Rejected(rejection) if rejection.is_auth() => Backend::Fine,
        error => Backend::after(error),
    }
}

const fn next_delay(delay: Duration) -> Duration {
    let doubled = delay.saturating_mul(2);
    if doubled.as_secs() >= MAX_DELAY.as_secs() {
        MAX_DELAY
    } else {
        doubled
    }
}

/// One payload of the feed as the model takes it: the marks only the raw
/// payload carries (`fanout`, `task_id`) are read before it becomes a typed
/// event (`watch::FeedEvent::read`).
fn feed_item(payload: &str) -> Option<FeedItem> {
    FeedEvent::read(payload).map(FeedItem::Event)
}

#[cfg(test)]
mod tests {
    use nym_core::event::Event;

    use super::*;

    #[test]
    fn the_delay_doubles_up_to_its_cap() {
        let mut delay = FIRST_DELAY;
        let mut seen = Vec::new();
        for _ in 0..7 {
            seen.push(delay.as_secs());
            delay = next_delay(delay);
        }
        assert_eq!(seen, [1, 2, 4, 8, 16, 30, 30]);
    }

    /// The next item, or a failure after `within`.
    async fn next(items: &mut mpsc::UnboundedReceiver<FeedItem>, within: Duration) -> FeedItem {
        tokio::time::timeout(within, items.recv())
            .await
            .expect("an item in time")
            .expect("the listener is alive")
    }

    #[tokio::test]
    async fn a_lost_feed_is_said_once_and_reconnected_with_a_growing_wait() {
        use nym_protocol::ClientConfig;
        use nym_testkit::backend::{LiveStream, MockBackend, Reply};

        const FEED: &str = "/autonomous/stream";
        let backend = MockBackend::start();
        let feed = LiveStream::new();
        backend.respond("GET", FEED, Reply::live(&feed));
        let connections = || {
            backend
                .requests()
                .iter()
                .filter(|request| request.path == FEED)
                .count()
        };
        let client = Client::new(ClientConfig {
            token: Some("token-1".to_owned()),
            ..ClientConfig::new(backend.base_url())
        })
        .unwrap();
        let (sender, mut items) = mpsc::unbounded_channel();
        let listener = tokio::spawn(listen(client, sender));
        let soon = Duration::from_secs(5);

        assert_eq!(next(&mut items, soon).await, FeedItem::Up);
        feed.cut();
        assert_eq!(next(&mut items, soon).await, FeedItem::Down(None));
        // Back after the first wait, and said so.
        let lost = Instant::now();
        assert_eq!(next(&mut items, soon).await, FeedItem::Up);
        let first_wait = lost.elapsed();
        assert!(
            first_wait >= Duration::from_millis(900) && first_wait < Duration::from_millis(1900),
            "{first_wait:?}"
        );
        assert_eq!(connections(), 2);
        // The new connection carries events.
        feed.send(r#"{"type":"thread_updated","thread_id":"t1","title":"New"}"#);
        assert!(matches!(
            next(&mut items, soon).await,
            FeedItem::Event(FeedEvent { fanout: false, .. })
        ));

        // Lost again before it had stayed up: the wait has doubled.
        feed.cut();
        assert_eq!(next(&mut items, soon).await, FeedItem::Down(None));
        let lost = Instant::now();
        assert_eq!(next(&mut items, soon).await, FeedItem::Up);
        let second_wait = lost.elapsed();
        assert!(
            second_wait >= Duration::from_millis(1900) && second_wait < Duration::from_millis(2900),
            "{second_wait:?}"
        );
        assert_eq!(connections(), 3);

        // The listener ends with its receiver.
        drop(items);
        feed.cut();
        tokio::time::timeout(soon, listener)
            .await
            .expect("the listener ended")
            .unwrap();
    }

    #[tokio::test]
    async fn a_reconnect_answered_with_a_failure_is_said_until_it_works() {
        use nym_protocol::ClientConfig;
        use nym_testkit::backend::{LiveStream, MockBackend, Reply};

        const FEED: &str = "/autonomous/stream";
        let backend = MockBackend::start();
        let stream = LiveStream::new();
        backend.respond("GET", FEED, Reply::live(&stream));
        let client = Client::new(ClientConfig {
            token: Some("token-1".to_owned()),
            ..ClientConfig::new(backend.base_url())
        })
        .unwrap();
        let mut feed = Feed::start(client);
        let mut next = async || {
            tokio::time::timeout(Duration::from_secs(10), feed.next())
                .await
                .expect("an item in time")
                .expect("the listener is alive")
        };
        assert_eq!(next().await, FeedItem::Up);
        // The backend stops; what stands in front of it goes on answering.
        backend.respond("GET", FEED, Reply::raw(502, "text/html", "<html>"));
        stream.cut();
        assert_eq!(next().await, FeedItem::Down(None), "at once, when lost");
        assert_eq!(next().await, FeedItem::Down(Some(Backend::Failing)));
        let back = LiveStream::new();
        backend.respond("GET", FEED, Reply::live(&back));
        assert_eq!(next().await, FeedItem::Up);
    }

    #[test]
    fn a_refused_token_is_no_failure_of_the_backends() {
        use nym_protocol::Rejection;
        let said = |status| {
            attempt(&Error::Rejected(Rejection {
                status,
                message: String::new(),
                code: None,
                retry_after: None,
            }))
        };
        assert_eq!(said(502), Backend::Failing);
        assert_eq!(said(404), Backend::Failing);
        for refused in [401, 403] {
            assert_eq!(said(refused), Backend::Fine, "{refused}");
        }
    }

    #[tokio::test]
    async fn a_new_connections_feed_never_carries_what_the_old_one_sent() {
        // The old feed's unread items go with it.
        use nym_protocol::ClientConfig;
        use nym_testkit::backend::{LiveStream, MockBackend, Reply};

        let start = |backend: &MockBackend, stream: &LiveStream| {
            backend.respond("GET", "/autonomous/stream", Reply::live(stream));
            Feed::start(
                Client::new(ClientConfig {
                    token: Some("token-1".to_owned()),
                    ..ClientConfig::new(backend.base_url())
                })
                .unwrap(),
            )
        };
        let soon = Duration::from_secs(5);
        let next = async |feed: &mut Feed| {
            tokio::time::timeout(soon, feed.next())
                .await
                .expect("an item in time")
                .expect("the listener is alive")
        };
        let (old_backend, old_stream) = (MockBackend::start(), LiveStream::new());
        let mut feed = start(&old_backend, &old_stream);
        assert_eq!(next(&mut feed).await, FeedItem::Up);
        old_stream.send(r#"{"type":"thread_updated","thread_id":"t1","title":"Old"}"#);
        // Arrived, not read.
        let deadline = Instant::now() + soon;
        while feed.items.is_empty() {
            assert!(Instant::now() < deadline, "the old item arrives");
            tokio::time::sleep(Duration::from_millis(10)).await;
        }

        let (new_backend, new_stream) = (MockBackend::start(), LiveStream::new());
        feed = start(&new_backend, &new_stream);
        assert_eq!(next(&mut feed).await, FeedItem::Up);
        new_stream.send(r#"{"type":"thread_updated","thread_id":"t1","title":"New"}"#);
        let FeedItem::Event(FeedEvent { parsed, .. }) = next(&mut feed).await else {
            panic!("the new connection's event");
        };
        assert!(format!("{parsed:?}").contains("New"), "{parsed:?}");
    }

    #[test]
    fn the_copy_mark_is_read_from_the_raw_payload() {
        let item = |payload: &str| match feed_item(payload) {
            Some(FeedItem::Event(FeedEvent { parsed, fanout, .. })) => (parsed, fanout),
            other => panic!("not an event: {other:?}"),
        };
        let (parsed, fanout) =
            item(r#"{"type":"response","content":"x","thread_id":"t1","fanout":true}"#);
        assert!(fanout);
        assert_eq!(parsed.thread_id.as_deref(), Some("t1"));
        assert!(matches!(parsed.event, Event::Response { .. }));
        for unmarked in [
            r#"{"type":"response","content":"x","thread_id":"t1"}"#,
            r#"{"type":"response","content":"x","thread_id":"t1","fanout":false}"#,
            r#"{"type":"response","content":"x","thread_id":"t1","fanout":null}"#,
            r#"{"type":"response","content":"x","thread_id":"t1","fanout":0}"#,
        ] {
            assert!(!item(unmarked).1, "{unmarked}");
        }
        assert!(item(r#"{"type":"response","content":"x","fanout":1}"#).1);
        // A string marks a copy when it has text, as Python's truth has it.
        assert!(item(r#"{"type":"response","content":"x","fanout":"yes"}"#).1);
        assert!(!item(r#"{"type":"response","content":"x","fanout":""}"#).1);
    }

    #[tokio::test]
    async fn a_payload_too_large_to_read_is_skipped_and_the_feed_goes_on() {
        use nym_protocol::ClientConfig;
        use nym_protocol::sse::DEFAULT_MAX_LINE;
        use nym_testkit::backend::{LiveStream, MockBackend, Reply};

        const FEED: &str = "/autonomous/stream";
        let backend = MockBackend::start();
        let feed = LiveStream::new();
        backend.respond("GET", FEED, Reply::live(&feed));
        let client = Client::new(ClientConfig {
            token: Some("token-1".to_owned()),
            ..ClientConfig::new(backend.base_url())
        })
        .unwrap();
        let (sender, mut items) = mpsc::unbounded_channel();
        let listener = tokio::spawn(listen(client, sender));
        let soon = Duration::from_secs(5);
        assert_eq!(next(&mut items, soon).await, FeedItem::Up);

        // One line longer than the reader takes, then an ordinary event.
        let huge = "x".repeat(DEFAULT_MAX_LINE);
        feed.send(format!(
            r#"{{"type":"response","content":"{huge}","thread_id":"t1"}}"#
        ));
        feed.send(r#"{"type":"thread_updated","thread_id":"t1","title":"After"}"#);
        assert!(matches!(
            next(&mut items, soon).await,
            FeedItem::Event(FeedEvent { fanout: false, .. })
        ));
        let connections = backend
            .requests()
            .iter()
            .filter(|request| request.path == FEED)
            .count();
        assert_eq!(connections, 1, "the same connection");

        drop(items);
        feed.cut();
        tokio::time::timeout(soon, listener)
            .await
            .expect("the listener ended")
            .unwrap();
    }

    #[test]
    fn an_event_without_a_thread_has_none() {
        let Some(FeedItem::Event(FeedEvent { parsed, .. })) =
            feed_item(r#"{"type":"cli_config","command_id":"c1","command_type":"statusbar_get"}"#)
        else {
            panic!("not an event");
        };
        assert_eq!(parsed.thread_id, None);
        assert!(matches!(parsed.event, Event::Interactive { .. }));
    }
}
