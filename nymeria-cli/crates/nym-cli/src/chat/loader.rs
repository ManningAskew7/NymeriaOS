//! Connecting and opening the thread, beside the session loop: the first
//! frame is painted before anything touches the network, and the keys and
//! the window stay responsive while a backend is slow or absent. A backend
//! that is not there yet is waited for (when the address was not chosen for
//! this run) and connected to when it appears.
//!
//! [`open`] reads one thread (its history, status and overview); the launch
//! uses it, and so do a thread switch a command asks for and the watcher's
//! opening the thread again in place.

use std::time::Duration;

use nym_core::text::sanitize;
use nym_protocol::{Client, History};
use serde_json::Value;
use tokio::sync::mpsc;

use super::model::{Connected, Opened};
use super::watch_io;
use crate::app::{self, Target};
use crate::args::Args;
use crate::config::{Connection, Origin, Sourced};
use crate::connect::{Backend, Problem, ProblemKind, connect};
use crate::local_signin::LocalSignIn;
use crate::login::Secret;
use crate::nearby::{self, Nearby};
use crate::threads::ThreadRef;

/// How often a backend that is not there yet is tried again.
const RETRY_EVERY: Duration = Duration::from_secs(2);

/// What the loader reports.
pub enum Update {
    /// Not connected; trying again by itself.
    Waiting(Problem),
    /// Not connected, and only the user can change that.
    Stuck(Problem),
    /// A backend answers at this other address on this machine.
    Nearby(String),
    /// The launch cannot go on.
    Fatal(String),
    /// Connected: the client, the token it carries, and what the model
    /// takes.
    Ready(Box<(Client, Sourced<Secret>, Connected)>),
}

/// Connects (waiting for a backend that is not there yet), resolves the
/// thread and reads it. A connection that fails for its address has
/// `nearby` looked at once, not at every retry.
pub async fn load(
    connection: Connection,
    local: Option<LocalSignIn>,
    nearby: Nearby,
    args: Args,
    updates: mpsc::UnboundedSender<Update>,
) {
    let look = async |problem_with: Backend| {
        if problem_with != Backend::Fine
            && let Some(address) = nearby
                .look(&connection.api_url.value, None, nearby::BESIDE)
                .await
        {
            let _ = updates.send(Update::Nearby(address));
        }
    };
    let mut looked = false;
    let live = loop {
        match connect(&connection, local.as_ref()).await {
            Ok(live) => break live,
            Err(problem) => match problem.kind {
                ProblemKind::Retry => {
                    let backend = problem.backend;
                    if updates.send(Update::Waiting(problem)).is_err() {
                        return;
                    }
                    let pause = tokio::time::sleep(RETRY_EVERY);
                    if std::mem::replace(&mut looked, true) {
                        pause.await;
                    } else {
                        tokio::join!(pause, look(backend));
                    }
                }
                ProblemKind::Stuck => {
                    let backend = problem.backend;
                    let _ = updates.send(Update::Stuck(problem));
                    look(backend).await;
                    return;
                }
                ProblemKind::Fatal => {
                    let address = &connection.api_url.value;
                    let reason = nearby::last_words(&nearby, address, problem).await;
                    let _ = updates.send(Update::Fatal(reason));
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
        origin: Origin {
            address: connection.api_url.source.clone(),
            token: Some(live.token.source.clone()),
        },
        opened,
    };
    let _ = updates.send(Update::Ready(Box::new((
        live.client,
        live.token,
        connected,
    ))));
}

/// Reads `thread`: its history with the hidden anchors, its status (the
/// watcher's look at a turn running on it) and its overview, side by side.
/// A history that cannot be read fails the whole; a status that cannot is
/// none; an overview that cannot is carried as its reason (the welcome
/// panel says so).
pub async fn open(client: &Client, thread: ThreadRef) -> Result<Opened, String> {
    let (history, status, overview) = tokio::join!(
        client.history_with_anchors(&thread.id),
        watch_io::read_status(client, &thread.id),
        client.overview(&thread.id)
    );
    let history = history
        .map_err(|error| format!("Cannot open thread '{}': {error}", sanitize(&thread.id)))?;
    Ok(Opened {
        thread,
        history: messages(&history),
        status,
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

#[cfg(test)]
mod tests {
    use clap::Parser as _;
    use nym_testkit::backend::{MockBackend, Reply};

    use super::*;
    use crate::config::{Ambient, EnvFiles, Source};

    /// CN20 at startup: a saved login that reaches nobody is waited for, and
    /// a backend elsewhere on this machine is named once, not at each retry.
    #[tokio::test]
    async fn a_launch_that_waits_looks_elsewhere_once() {
        let other = MockBackend::start();
        other.respond("GET", "/health", Reply::json(200, r#"{"status": "ok"}"#));
        let connection = Connection {
            api_url: Sourced::new("http://127.0.0.1:1".to_owned(), Source::Saved),
            token: Some(Sourced::new("nym_saved_secret".to_owned(), Source::Saved)),
            user_id: Sourced::new("sam".to_owned(), Source::Saved),
        };
        let mut settings = Ambient::default();
        for (name, value) in [
            ("NYMERIA_API_URL", other.base_url()),
            ("NYM_NEARBY_PORT", "1".to_owned()),
        ] {
            settings.env.insert(name.to_owned(), value);
        }
        let nearby = Nearby::from_settings(&settings, &EnvFiles::default(), None);
        let (sender, mut updates) = mpsc::unbounded_channel();
        let args = Args::try_parse_from(["nym"]).expect("no arguments");
        let loader = tokio::spawn(load(connection, None, nearby, args, sender));
        let mut seen = Vec::new();
        while seen.iter().filter(|name| **name == "waiting").count() < 3 {
            let update = tokio::time::timeout(Duration::from_secs(30), updates.recv());
            seen.push(match update.await.expect("in time").expect("an update") {
                Update::Waiting(problem) => {
                    assert_eq!(problem.backend, Backend::Silent);
                    "waiting"
                }
                Update::Nearby(address) => {
                    assert_eq!(address, other.base_url());
                    "nearby"
                }
                Update::Stuck(problem) => panic!("{problem:?}"),
                Update::Fatal(reason) => panic!("{reason}"),
                Update::Ready(_) => panic!("connected"),
            });
        }
        loader.abort();
        assert_eq!(seen, ["waiting", "nearby", "waiting", "waiting"]);
        let requests = other.requests();
        assert_eq!(requests.len(), 1, "{requests:?}");
        assert_eq!(requests[0].path, "/health");
        assert_eq!(requests[0].header("authorization"), None);
        assert_eq!(requests[0].header("x-nymeria-act-as"), None);
    }

    /// A launch that cannot go on by itself looks too; a refused sign-in
    /// does not, since its backend is there.
    #[tokio::test]
    async fn a_stuck_launch_looks_elsewhere_unless_its_backend_is_fine() {
        let other = MockBackend::start();
        other.respond("GET", "/health", Reply::json(200, r#"{"status": "ok"}"#));
        let web = MockBackend::start();
        web.respond("GET", "/health", Reply::raw(200, "text/html", "<html>hi"));
        let refusing = MockBackend::start();
        refusing.respond("GET", "/health", Reply::json(200, r#"{"status": "ok"}"#));
        refusing.respond("GET", "/me", Reply::json(401, r#"{"detail": "no"}"#));
        let mut settings = Ambient::default();
        for (name, value) in [
            ("NYMERIA_API_URL", other.base_url()),
            ("NYM_NEARBY_PORT", "1".to_owned()),
        ] {
            settings.env.insert(name.to_owned(), value);
        }
        let nearby = Nearby::from_settings(&settings, &EnvFiles::default(), None);
        for (at, hinted) in [(&web, true), (&refusing, false)] {
            let connection = Connection {
                api_url: Sourced::new(at.base_url(), Source::Saved),
                token: Some(Sourced::new("nym_saved_secret".to_owned(), Source::Saved)),
                user_id: Sourced::new("default".to_owned(), Source::Saved),
            };
            let (sender, mut updates) = mpsc::unbounded_channel();
            let args = Args::try_parse_from(["nym"]).expect("no arguments");
            load(connection, None, nearby.clone(), args, sender).await;
            assert!(matches!(updates.recv().await, Some(Update::Stuck(_))));
            let next = updates.recv().await;
            assert_eq!(matches!(next, Some(Update::Nearby(_))), hinted);
        }
        assert_eq!(other.requests().len(), 1);
    }
}
