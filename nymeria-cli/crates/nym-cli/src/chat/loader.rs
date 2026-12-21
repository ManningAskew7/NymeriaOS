//! Connecting and opening the thread, beside the session loop: the first
//! frame is painted before anything touches the network, and the keys and
//! the window stay responsive while a backend is slow or absent. A backend
//! that is not there yet is waited for (when the address was not chosen for
//! this run) and connected to when it appears.
//!
//! [`open`] reads one thread (its history and overview); the launch uses it,
//! and so does a thread switch a command asks for.

use std::time::Duration;

use nym_core::history::session_from_history;
use nym_core::text::sanitize;
use nym_protocol::{Client, History};
use serde_json::Value;
use tokio::sync::mpsc;

use super::model::{Connected, Opened};
use crate::app::{self, Target};
use crate::args::Args;
use crate::config::Connection;
use crate::connect::{ProblemKind, connect};
use crate::local_signin::LocalSignIn;
use crate::login::Secret;
use crate::threads::ThreadRef;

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
    /// Connected: the client, the token it carries, and what the model
    /// takes.
    Ready(Box<(Client, Secret, Connected)>),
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
        Target::Existing(thread) => match open(&live.client, thread).await {
            Ok(opened) => Some(opened),
            Err(reason) => {
                let _ = updates.send(Update::Fatal(reason));
                return;
            }
        },
    };
    let _ = syntaxes.await;
    let connected = Connected {
        identity: live.identity,
        latency_ms: live.latency_ms,
        warnings: live.warnings,
        backend_version: live.backend_version,
        opened,
    };
    let _ = updates.send(Update::Ready(Box::new((
        live.client,
        live.token,
        connected,
    ))));
}

/// Reads `thread`: its history as the session's state, and its overview. A
/// history that cannot be read fails the whole; an overview that cannot is
/// carried as its reason (the welcome panel says so).
pub async fn open(client: &Client, thread: ThreadRef) -> Result<Opened, String> {
    let (history, overview) = tokio::join!(
        client.history(&thread.id, false),
        client.overview(&thread.id)
    );
    let history = history
        .map_err(|error| format!("Cannot open thread '{}': {error}", sanitize(&thread.id)))?;
    let session = session_from_history(&messages(&history), Some(&thread.id));
    Ok(Opened {
        thread,
        session,
        overview: overview.map_err(|error| error.to_string()),
    })
}

/// A history's messages as one list; an entry that is not JSON is skipped.
pub fn messages(history: &History) -> Value {
    Value::Array(
        history
            .messages
            .iter()
            .filter_map(|raw| serde_json::from_str(raw.get()).ok())
            .collect(),
    )
}
