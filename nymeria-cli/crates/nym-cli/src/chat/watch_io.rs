//! The watcher's and the prompts' requests (`model::WatchEffect`), carried
//! out off the loop: status reads after their wait, the streams of turns
//! this client did not start (`turn_io::watch`, keyed by the watcher's
//! ticket), history reads, the pending prompt lists, and answers over REST.
//! Every answer comes back as a [`Heard`], also without a connection, so
//! nothing waits on a request never made: a status read answers after its
//! wait that it found nothing, the prompt lists come back empty, and every
//! other request fails at once.

use nym_core::prompt::{Answer, Prompt, Sent};
use nym_core::watch::{Status, Ticket, TurnView};
use nym_protocol::{Client, Resolution, ThreadStatus, TurnState};
use tokio::sync::mpsc::UnboundedSender;

use super::loader;
use super::model::{Heard, NOT_CONNECTED, WatchEffect};
use super::stream_io::Streams;
use crate::threads::ThreadRef;
use crate::turn_io;

/// Carries out `effect`.
pub fn carry(
    effect: WatchEffect,
    client: Option<&Client>,
    heard: &UnboundedSender<Heard>,
    streams: &mut Streams<Ticket>,
) {
    let heard = heard.clone();
    let send = move |answer: Heard| {
        let _ = heard.send(answer);
    };
    match (effect, client.cloned()) {
        (WatchEffect::Unread(ticket), _) => streams.release(ticket),
        (
            WatchEffect::Read {
                ticket,
                thread_id,
                turn_id,
                from_seq,
            },
            Some(client),
        ) => streams.start(ticket, turn_io::watch(client, thread_id, turn_id, from_seq)),
        (WatchEffect::Read { ticket, .. }, None) => streams.end_now(ticket),
        (
            WatchEffect::Look {
                ticket,
                thread_id,
                after,
            },
            client,
        ) => {
            tokio::spawn(async move {
                tokio::time::sleep(after).await;
                let status = match client {
                    Some(client) => read_status(&client, &thread_id).await,
                    None => None,
                };
                send(Heard::Looked { ticket, status });
            });
        }
        (WatchEffect::Reload { ticket, thread_id }, client) => {
            tokio::spawn(async move {
                let history = match client {
                    Some(client) => client
                        .history_with_anchors(&thread_id)
                        .await
                        .map(|history| loader::messages(&history))
                        .map_err(|error| error.to_string()),
                    None => Err(NOT_CONNECTED.to_owned()),
                };
                send(Heard::Reloaded { ticket, history });
            });
        }
        (WatchEffect::Reopen { thread_id }, client) => {
            tokio::spawn(async move {
                let answer = match client {
                    Some(client) => loader::open(&client, ThreadRef::unlisted(thread_id)).await,
                    None => Err(NOT_CONNECTED.to_owned()),
                };
                send(Heard::Reopened(Box::new(answer)));
            });
        }
        (WatchEffect::FetchPrompts, client) => {
            tokio::spawn(async move {
                let prompts = match client {
                    Some(client) => pending(&client).await,
                    None => Vec::new(),
                };
                send(Heard::Prompts(prompts));
            });
        }
        (WatchEffect::Answer { prompt, answer }, client) => {
            tokio::spawn(async move {
                let sent = match client {
                    Some(client) => resolve(&client, &prompt, answer).await,
                    None => Sent::Failed(NOT_CONNECTED.to_owned()),
                };
                send(Heard::Answered {
                    prompt,
                    answer,
                    sent,
                });
            });
        }
    }
}

/// The thread's status as the watcher reads it; `None` when it could not
/// be read.
pub async fn read_status(client: &Client, thread_id: &str) -> Option<Status> {
    client.status(thread_id).await.ok().map(status)
}

fn status(status: ThreadStatus) -> Status {
    Status {
        turn: status.turn.map(|turn| TurnView {
            live: turn.state == TurnState::Live,
            anchor: turn.user_message_id.filter(|id| !id.is_empty()),
            autonomous: turn.holder_kind == "autonomous",
            source_label: turn.source_label.unwrap_or_default(),
            turn_id: turn.turn_id,
            last_seq: turn.last_seq,
            truncated: turn.truncated,
        }),
    }
}

/// The prompts waiting for this user, both lists read side by side; a list
/// that cannot be read adds none.
async fn pending(client: &Client) -> Vec<Prompt> {
    let (hooks, swaps) = tokio::join!(client.hook_approvals(), client.fallback_approvals());
    let hooks = hooks.unwrap_or_default();
    let swaps = swaps.unwrap_or_default();
    hooks
        .iter()
        .filter_map(Prompt::hook_entry)
        .chain(swaps.iter().filter_map(Prompt::swap_entry))
        .collect()
}

/// Sends `answer` to `prompt`'s resolve endpoint.
async fn resolve(client: &Client, prompt: &Prompt, answer: Answer) -> Sent {
    let record = prompt.record_id();
    let result = match answer {
        Answer::Hook { approved } => client.resolve_hook_approval(record, approved, None).await,
        Answer::Swap {
            approved,
            hold_seconds,
            hold_permanent,
        } => {
            client
                .resolve_fallback_approval(record, approved, hold_seconds, hold_permanent, None)
                .await
        }
    };
    match result {
        Ok(Resolution::Resolved) => Sent::Taken,
        Ok(Resolution::Gone) => Sent::Gone,
        Ok(Resolution::Stale) => Sent::Stale,
        Err(error) => Sent::Failed(error.to_string()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(body: &str) -> Status {
        status(serde_json::from_str::<ThreadStatus>(body).expect("a status"))
    }

    #[test]
    fn an_empty_message_id_is_no_anchor() {
        let turn = |anchor: &str| {
            format!(
                r#"{{"thread_id": "t", "processing": true, "turn": {{"turn_id": "turn-1",
                "state": "live", "last_seq": 3, "user_message_id": {anchor},
                "holder_kind": "autonomous", "source_label": "Nightly"}}}}"#
            )
        };
        let read_turn = |anchor: &str| read(&turn(anchor)).turn.expect("a turn");
        assert_eq!(read_turn(r#""""#).anchor, None);
        assert_eq!(read_turn("null").anchor, None);
        let named = read_turn(r#""m-1""#);
        assert_eq!(named.anchor.as_deref(), Some("m-1"));
        assert!(named.live && named.autonomous);
        assert_eq!(
            (named.last_seq, named.source_label.as_str()),
            (3, "Nightly")
        );
    }
}
