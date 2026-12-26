//! The account's live updates, as the session takes them: a rename or a
//! prompt of the open thread, a turn started elsewhere (handed on to the
//! watcher, `model/watching.rs`), an agent's look at this client's status
//! bar. Everything else is another thread's.

use std::time::Duration;

use nym_core::event::{Event, InteractiveKind, JsonMap};
use nym_core::text::sanitize;
use nym_core::watch::FeedEvent;
use serde_json::Value;

use super::{Chat, Effect, WatchEffect};
use crate::connect::Backend;

/// What the account's feed reports, as the model takes it.
#[derive(Clone, Debug, PartialEq)]
#[allow(clippy::large_enum_variant)] // One at a time, passed along and consumed at once.
pub enum FeedItem {
    /// The feed is connected.
    Up,
    /// The feed is down; the listener keeps trying. `Some`: what the last
    /// attempt says of the backend; `None`: the connection was lost, which
    /// says nothing yet.
    Down(Option<Backend>),
    /// One event of the account's feed, with the marks its raw payload
    /// carries (a copy made for a queued prompt's stream, its task).
    Event(FeedEvent),
}

/// Feed events that keep clients in step (threads, messages, queues,
/// notifications, the browser): known, and not this session's to show, so
/// never counted as unknown (`/details diagnostics`).
const FEED_SYNC_TYPES: [&str; 18] = [
    "message_added",
    "thread_updated",
    "thread_created",
    "thread_deleted",
    "thread_rewound",
    "thread_cleared",
    "thread_teams_changed",
    "queue_restored",
    "queue_withdrawn",
    "dream_completed",
    "notification",
    "reaction_request",
    "browser_login_started",
    "browser_login_ended",
    "browser_login_input",
    "browser_command",
    "browser_command_result",
    "browser_session_release",
];

impl Chat {
    /// The account's feed reports. `None` when it changed nothing here (most
    /// of the feed is other threads' traffic), so the loop need not repaint.
    pub fn feed(&mut self, item: FeedItem, now: Duration) -> Option<Vec<Effect>> {
        let effects = match item {
            FeedItem::Up | FeedItem::Down(_) => {
                let down = item != FeedItem::Up;
                let failing = match item {
                    // Only lost: what was last known of the backend stays.
                    FeedItem::Down(None) => self.failing,
                    FeedItem::Down(Some(backend)) => backend == Backend::Failing,
                    _ => false,
                };
                let changed = self.feed_down != down || self.failing != failing;
                self.feed_down = down;
                self.failing = failing;
                let effects = if down {
                    let lost = self.watch.feed_down();
                    self.carry_watch(lost, now)
                } else {
                    // Back (also a new connection's feed): what the loss
                    // hid is looked for, and so are prompts.
                    let back = self.watch.feed_up();
                    let mut effects = self.carry_watch(back, now);
                    if changed {
                        self.poll_soon(now);
                    }
                    if changed || !effects.is_empty() {
                        effects.push(Effect::Watch(WatchEffect::FetchPrompts));
                    }
                    effects
                };
                (changed || !effects.is_empty()).then_some(effects)
            }
            // A copy of another turn's event: the turn itself is the news.
            FeedItem::Event(FeedEvent { fanout: true, .. }) => None,
            FeedItem::Event(item) => self.feed_event(&item, now),
        };
        self.open_waiting_prompt(now);
        effects
    }

    fn feed_event(&mut self, item: &FeedEvent, now: Duration) -> Option<Vec<Effect>> {
        let parsed = &item.parsed;
        // For this client, whatever thread is open.
        if let Event::Interactive {
            kind: InteractiveKind::CliConfig,
            payload,
        } = &parsed.event
        {
            return Self::cli_config(payload);
        }
        // The feed's own trouble, about no thread: said once, wherever the
        // session is.
        if let (None, Event::Error { content, .. }) = (&parsed.thread_id, &parsed.event) {
            let line = content.lines().next().unwrap_or_default().trim();
            if line.is_empty() || self.feed_error.as_deref() == Some(line) {
                return None;
            }
            self.feed_error = Some(line.to_owned());
            self.note_where_shown(format!("Live updates: {line}"));
            return Some(Vec::new());
        }
        // A prompt, for any thread: a form here, a notice for another.
        if parsed.thread_id.is_some() && self.prompt_event(parsed, now) {
            return Some(Vec::new());
        }
        let here = self.thread.as_ref().map(|thread| thread.id.as_str());
        if here.is_none() || parsed.thread_id.as_deref() != here {
            return None;
        }
        let changed = match &parsed.event {
            Event::Diagnostic {
                source_type,
                payload,
                ..
            } if source_type == "thread_updated" => {
                let title = text_of(payload, "title");
                let renamed = title.is_some() && self.title != title;
                if renamed {
                    self.title = title;
                }
                renamed
            }
            Event::Notice { .. } => self.feed_notice(item, now),
            Event::Diagnostic { source_type, .. }
                if !FEED_SYNC_TYPES.contains(&source_type.as_str()) =>
            {
                self.feed_unknown(item, now)
            }
            _ => false,
        };
        let (effects, watched) = self.feed_watch(item, now);
        (changed || watched).then_some(effects)
    }

    /// An agent's tool asked this client to read or change its status bar.
    /// The loop decides it, against the layout as saved (another client of
    /// this account may have changed the file since launch).
    fn cli_config(payload: &JsonMap) -> Option<Vec<Effect>> {
        let command_id = text_of(payload, "command_id")?;
        let command_type = text_of(payload, "command_type").unwrap_or_default();
        let args = payload
            .get("args")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        Some(vec![Effect::CliConfig {
            command_id,
            command_type,
            args,
        }])
    }
}

/// A string field of a payload, cleaned, when it has text.
fn text_of(payload: &JsonMap, key: &str) -> Option<String> {
    payload
        .get(key)
        .and_then(Value::as_str)
        .map(|text| sanitize(text.trim()).into_owned())
        .filter(|text| !text.is_empty())
}
