//! Connecting and opening the thread, beside the session loop: the first
//! frame is painted before anything touches the network, and the keys and
//! the window stay responsive while a backend is slow or absent. A backend
//! that is not there yet is waited for (when the address was not chosen for
//! this run) and connected to when it appears.
//!
//! [`settle`] is the one way a proven connection becomes the session's, the
//! launch's and one a command made alike. [`open`] reads one thread (its
//! history, status and overview); it uses that, and so do a thread switch a
//! command asks for and the watcher's opening the thread again in place.

use std::time::Duration;

use nym_core::text::{sanitize, sentence};
use nym_protocol::{Client, History};
use serde_json::Value;
use tokio::sync::mpsc;

use super::model::{Connected, Opened};
use super::watch_io;
use crate::app::{self, Target};
use crate::args::Args;
use crate::config::{Connection, Origin, Source, Sourced};
use crate::connect::{Backend, Live, Problem, ProblemKind, connect};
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
    /// Connected: the client, the token it carries, what the model takes,
    /// and the address the connection is at.
    Ready(Box<(Client, Sourced<Secret>, Connected, String)>),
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
    let mut looked = false;
    let mut look = async |problem_with: Backend| {
        if problem_with != Backend::Fine
            && !std::mem::replace(&mut looked, true)
            && let Some(address) = nearby
                .look(&connection.api_url.value, None, nearby::BESIDE)
                .await
        {
            let _ = updates.send(Update::Nearby(address));
        }
    };
    let live = loop {
        match connect(&connection, local.as_ref()).await {
            Ok(live) => break live,
            Err(problem) => match problem.kind {
                ProblemKind::Retry => {
                    let backend = problem.backend;
                    if updates.send(Update::Waiting(problem)).is_err() {
                        return;
                    }
                    tokio::join!(tokio::time::sleep(RETRY_EVERY), look(backend));
                }
                ProblemKind::Stuck => {
                    let backend = problem.backend;
                    let _ = updates.send(Update::Stuck(problem));
                    look(backend).await;
                    return;
                }
                ProblemKind::Fatal => {
                    let reason = nearby::last_words(&nearby, &connection, problem).await;
                    let _ = updates.send(Update::Fatal(reason));
                    return;
                }
            },
        }
    };
    let address = live.address(&connection.api_url);
    let settled = settle(live, address.source, Some(&args)).await;
    let _ = updates.send(match settled.unopened {
        Some(reason) => Update::Fatal(reason),
        None => Update::Ready(Box::new((
            settled.client,
            settled.token,
            settled.connected,
            address.value,
        ))),
    });
}

/// A proven connection as the session takes it.
pub struct Settled {
    pub client: Client,
    /// The token the client carries.
    pub token: Sourced<Secret>,
    /// What the model takes.
    pub connected: Connected,
    /// Why the thread the launch asked for is not open.
    pub unopened: Option<String>,
}

/// Makes `live` the session's connection, its address set by `address`.
/// `asked`: the launch, when the thread it asked for is still to be opened.
pub async fn settle(live: Live, address: Source, asked: Option<&Args>) -> Settled {
    // Code is highlighted, in the history and in replies to come: without
    // the syntax definitions a code block that names a language would wait
    // for good, and everything after it (D12). They load beside the
    // requests, once a process.
    let syntaxes = tokio::task::spawn_blocking(nym_render::highlight::load_syntaxes);
    let opened = match asked {
        Some(args) => open_target(&live.client, args).await,
        None => Ok(None),
    };
    let _ = syntaxes.await;
    let (opened, unopened) = match opened {
        Ok(opened) => (opened, None),
        Err(reason) => (None, Some(reason)),
    };
    let connected = Connected {
        identity: live.identity,
        latency_ms: live.latency_ms,
        warnings: live.warnings,
        backend_version: live.backend_version,
        origin: Origin {
            address,
            token: Some(live.token.source.clone()),
        },
        opened,
    };
    Settled {
        client: live.client,
        token: live.token,
        connected,
        unopened,
    }
}

/// The thread the launch asked for (`-r`, `-c`), read; `None` for a new one.
async fn open_target(client: &Client, args: &Args) -> Result<Option<Opened>, String> {
    match app::target(client, args).await? {
        Target::New => Ok(None),
        Target::Existing(thread) => {
            let id = sanitize(&thread.id).into_owned();
            open(client, thread)
                .await
                .map(Some)
                .map_err(|error| sentence(&format!("Could not open thread {id}: {error}")))
        }
    }
}

/// Reads `thread`: its history with the hidden anchors, its status (the
/// watcher's look at a turn running on it) and its overview, side by side.
/// A history that cannot be read fails the whole, with why; a status that cannot is
/// none; an overview that cannot is carried as its reason (the welcome
/// panel says so).
pub async fn open(client: &Client, thread: ThreadRef) -> Result<Opened, String> {
    let (history, status, overview) = tokio::join!(
        client.history_with_anchors(&thread.id),
        watch_io::read_status(client, &thread.id),
        client.overview(&thread.id)
    );
    let history = history.map_err(|error| error.to_string())?;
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

    /// Another backend may be at `url`, and nowhere else.
    fn knowing(url: &str) -> Nearby {
        settings(&[("NYMERIA_API_URL", url), ("NYM_NEARBY_PORT", "1")])
    }

    fn settings(variables: &[(&str, &str)]) -> Nearby {
        let mut ambient = Ambient::default();
        for (name, value) in variables {
            ambient.env.insert((*name).to_owned(), (*value).to_owned());
        }
        Nearby::from_settings(&ambient, &EnvFiles::default(), None)
    }

    /// The saved login's connection, for the backend at `url`.
    fn saved_at(url: &str) -> Connection {
        Connection {
            api_url: Sourced::new(url.to_owned(), Source::Saved),
            token: Some(Sourced::new("nym_saved_secret".to_owned(), Source::Saved)),
            user_id: Sourced::new("sam".to_owned(), Source::Saved),
        }
    }

    fn no_arguments() -> Args {
        Args::try_parse_from(["nym"]).expect("no arguments")
    }

    /// CN20 at startup: a saved login that reaches nobody is waited for, and
    /// a backend elsewhere on this machine is named once, not at each retry.
    #[tokio::test]
    async fn a_launch_that_waits_looks_elsewhere_once() {
        let other = MockBackend::start();
        other.respond("GET", "/health", Reply::json(200, r#"{"status": "ok"}"#));
        let (sender, mut updates) = mpsc::unbounded_channel();
        let loader = tokio::spawn(load(
            saved_at("http://127.0.0.1:1"),
            None,
            knowing(&other.base_url()),
            no_arguments(),
            sender,
        ));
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
        for (at, hinted) in [(&web, true), (&refusing, false)] {
            let (sender, mut updates) = mpsc::unbounded_channel();
            let nearby = knowing(&other.base_url());
            load(
                saved_at(&at.base_url()),
                None,
                nearby,
                no_arguments(),
                sender,
            )
            .await;
            assert!(matches!(updates.recv().await, Some(Update::Stuck(_))));
            let next = updates.recv().await;
            assert_eq!(matches!(next, Some(Update::Nearby(_))), hinted);
        }
        assert_eq!(other.requests().len(), 1);
    }

    /// A launch looks once, whatever it goes through: waiting for a backend
    /// that then turns out to be something else is one launch.
    #[tokio::test]
    async fn a_launch_that_waits_and_is_then_stuck_looks_and_says_so_once() {
        let other = MockBackend::start();
        other.respond("GET", "/health", Reply::json(200, r#"{"status": "ok"}"#));
        // Stopped at first, then something else has the port.
        let own = MockBackend::start();
        own.respond_in_order(
            "GET",
            "/health",
            vec![
                Reply::raw(502, "text/html", "<html>Bad Gateway"),
                Reply::json(404, r#"{"detail": "Not Found"}"#),
            ],
        );
        let (sender, mut updates) = mpsc::unbounded_channel();
        load(
            saved_at(&own.base_url()),
            None,
            knowing(&other.base_url()),
            no_arguments(),
            sender,
        )
        .await;
        let mut seen = Vec::new();
        while let Some(update) = updates.recv().await {
            seen.push(match update {
                Update::Waiting(_) => "waiting",
                Update::Stuck(_) => "stuck",
                Update::Nearby(_) => "nearby",
                _ => "other",
            });
        }
        assert_eq!(seen, ["waiting", "nearby", "stuck"]);
        assert_eq!(other.requests().len(), 1);
    }

    /// The look is beside the pause before the next try, not before it: a
    /// port that never answers does not put off the backend's own.
    #[tokio::test]
    async fn a_look_that_is_held_up_does_not_hold_up_the_next_try() {
        let silent: Vec<_> = (0..3)
            .map(|_| std::net::TcpListener::bind("127.0.0.1:0").expect("a port"))
            .collect();
        let ports: Vec<String> = silent
            .iter()
            .map(|listener| listener.local_addr().expect("bound").port().to_string())
            .collect();
        let url = format!("http://127.0.0.1:{}", ports[0]);
        let nearby = settings(&[
            ("NYMERIA_API_URL", &url),
            ("API_PORT", &ports[1]),
            ("NYM_NEARBY_PORT", &ports[2]),
        ]);
        let own = MockBackend::start();
        own.respond("GET", "/health", Reply::raw(502, "text/html", "<html>"));
        let (sender, mut updates) = mpsc::unbounded_channel();
        let connection = saved_at(&own.base_url());
        let loader = tokio::spawn(load(connection, None, nearby, no_arguments(), sender));
        let mut waiting = async || {
            let update = tokio::time::timeout(Duration::from_secs(30), updates.recv());
            let update = update.await.expect("in time").expect("an update");
            assert!(matches!(update, Update::Waiting(_)));
            std::time::Instant::now()
        };
        let first = waiting().await;
        let took = waiting().await - first;
        loader.abort();
        // Two seconds beside it; one after the other would be nearly four.
        assert!(took < Duration::from_millis(3300), "{took:?}");
    }
}
