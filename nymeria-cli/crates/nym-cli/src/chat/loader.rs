//! Connecting and opening the thread, beside the session loop: the first
//! frame is painted before anything touches the network, and the keys and
//! the window stay responsive while a backend is slow or absent. A backend
//! that is not there yet is waited for (when the address was not chosen for
//! this run) and connected to when it appears.

use std::time::Duration;

use nym_core::history::session_from_history;
use nym_core::text::sanitize;
use nym_protocol::Client;
use serde_json::Value;
use tokio::sync::mpsc;

use super::model::{Connected, Opened};
use crate::app::{self, Target};
use crate::args::Args;
use crate::config::Connection;
use crate::connect::{ProblemKind, connect};
use crate::local_signin::LocalSignIn;

/// How often a backend that is not there yet is tried again.
const RETRY_EVERY: Duration = Duration::from_secs(2);

/// What the loader reports.
pub enum Update {
    /// Not connected; trying again by itself.
    Waiting(String),
    /// Not connected, and only the user can change that.
    Stuck(String),
    /// The launch cannot go on.
    Fatal(String),
    Ready(Box<(Client, Connected)>),
}

/// Connects (waiting for a backend that is not there yet), resolves the
/// thread and reads it.
pub async fn load(
    connection: Connection,
    local: Option<LocalSignIn>,
    args: Args,
    updates: mpsc::UnboundedSender<Update>,
) {
    let live = loop {
        match connect(&connection, local.as_ref()).await {
            Ok(live) => break live,
            Err(problem) => match problem.kind {
                ProblemKind::Retry => {
                    if updates.send(Update::Waiting(problem.message)).is_err() {
                        return;
                    }
                    tokio::time::sleep(RETRY_EVERY).await;
                }
                ProblemKind::Stuck => {
                    let _ = updates.send(Update::Stuck(problem.message));
                    return;
                }
                ProblemKind::Fatal => {
                    let _ = updates.send(Update::Fatal(problem.message));
                    return;
                }
            },
        }
    };
    let target = match app::target(&live.client, &args).await {
        Ok(target) => target,
        Err(reason) => {
            let _ = updates.send(Update::Fatal(reason));
            return;
        }
    };
    // Code is highlighted, in the history and in replies to come; the syntax
    // definitions load beside the requests.
    let syntaxes = tokio::task::spawn_blocking(nym_render::highlight::load_syntaxes);
    let opened = match target {
        Target::New => None,
        Target::Existing(thread) => {
            let (history, overview) = tokio::join!(
                live.client.history(&thread.id, false),
                live.client.overview(&thread.id)
            );
            let history = match history {
                Ok(history) => history,
                Err(error) => {
                    let _ = updates.send(Update::Fatal(format!(
                        "Cannot open thread '{}': {error}",
                        sanitize(&thread.id)
                    )));
                    return;
                }
            };
            let messages: Vec<Value> = history
                .messages
                .iter()
                .filter_map(|raw| serde_json::from_str(raw.get()).ok())
                .collect();
            let session = session_from_history(&Value::Array(messages), Some(&thread.id));
            Some(Opened {
                thread,
                session,
                overview: overview.map_err(|error| error.to_string()),
            })
        }
    };
    let _ = syntaxes.await;
    let connected = Connected {
        identity: live.identity,
        latency_ms: live.latency_ms,
        warnings: live.warnings,
        opened,
    };
    let _ = updates.send(Update::Ready(Box::new((live.client, connected))));
}
