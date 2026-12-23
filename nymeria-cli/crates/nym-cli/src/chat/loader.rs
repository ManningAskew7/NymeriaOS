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
//! With no thread to open, [`read_account`] reads what the welcome panel
//! says instead, and [`read_unstarted`] reads it again after a command.

use std::time::Duration;

use nym_core::text::{sanitize, sentence};
use nym_protocol::{Client, Error, History, Overview};
use serde_json::Value;
use tokio::sync::mpsc;

use super::model::{Connected, Opened, Unstarted, thread_exists};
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
/// How long a connection waits for the account's overview: it is only facts
/// for the welcome panel, and messages typed meanwhile wait with it.
const ACCOUNT_WAIT: Duration = Duration::from_secs(3);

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
    let settled = settle(live, address.source, Opening::Asked(&args)).await;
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

/// The thread a connection comes with.
pub enum Opening<'a> {
    /// The one the launch asks for, still to be opened, or a new one.
    Asked(&'a Args),
    /// A new one.
    New,
    /// The one the session has open, which stays.
    Kept,
}

/// Makes `live` the session's connection, its address set by `address`.
pub async fn settle(live: Live, address: Source, opening: Opening<'_>) -> Settled {
    // Code is highlighted, in the history and in replies to come: without
    // the syntax definitions a code block that names a language would wait
    // for good, and everything after it (D12). They load beside the
    // requests, once a process.
    let syntaxes = tokio::task::spawn_blocking(nym_render::highlight::load_syntaxes);
    let opened = match opening {
        Opening::Asked(args) => open_target(&live.client, args).await,
        Opening::New | Opening::Kept => Ok(None),
    };
    // Not for a thread that did not open: that ends a launch.
    let account = match (&opened, &opening) {
        (Ok(None), Opening::Asked(_) | Opening::New) => read_account(&live.client).await,
        _ => None,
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
        account,
    };
    Settled {
        client: live.client,
        token: live.token,
        connected,
        unopened,
    }
}

/// The account's overview, for a session with no thread open: `Err` is why
/// not (the welcome panel says so), `None` a backend too old to have it.
pub async fn read_account(client: &Client) -> Option<Result<Overview, String>> {
    let read = tokio::time::timeout(ACCOUNT_WAIT, client.account_overview());
    let late = Error::TimedOut {
        after: ACCOUNT_WAIT,
        answer_began: false,
    };
    read.await
        .unwrap_or(Err(late))
        .map_err(|error| error.to_string())
        .transpose()
}

/// The facts of a session whose thread has not started, after a command that
/// may have written to it or changed what it starts with.
pub async fn read_unstarted(client: &Client, thread_id: &str) -> Unstarted {
    let thread = client.overview(thread_id).await.ok();
    let account = match thread.as_ref().and_then(thread_exists) {
        Some(true) => None,
        _ => read_account(client).await,
    };
    Unstarted { thread, account }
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
    use crate::test_backend::backend;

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

    /// The connection a launch with `arguments` makes at `own`, or why it
    /// ends.
    async fn launched(own: &MockBackend, arguments: &[&str]) -> Result<Connected, String> {
        let arguments = std::iter::once("nym").chain(arguments.iter().copied());
        let args = Args::try_parse_from(arguments).expect("arguments");
        let (sender, mut updates) = mpsc::unbounded_channel();
        load(
            saved_at(&own.base_url()),
            None,
            Nearby::default(),
            args,
            sender,
        )
        .await;
        match updates.recv().await {
            Some(Update::Ready(ready)) => Ok(ready.2),
            Some(Update::Fatal(reason)) => Err(reason),
            _ => panic!("not connected"),
        }
    }

    fn asked(backend: &MockBackend) -> Vec<String> {
        let requests = backend.requests().into_iter();
        requests
            .map(|request| format!("{} {}", request.method, request.path))
            .collect()
    }

    /// R1, R2: a launch with no thread to open reads the account's overview,
    /// and is a connection whatever becomes of that read.
    #[tokio::test]
    async fn a_launch_without_a_thread_reads_the_account_and_needs_no_answer() {
        let own = backend();
        let read = Reply::json(200, r#"{"threads": {"total_count": 3}}"#);
        own.respond("GET", "/overview", read);
        let account = launched(&own, &[]).await.expect("connected").account;
        let read = account.expect("read").expect("an overview");
        assert_eq!(read.threads["total_count"], 3);
        assert_eq!(asked(&own), ["GET /health", "GET /me", "GET /overview"]);

        let older = backend();
        let connected = launched(&older, &[]).await.expect("connected");
        assert_eq!(connected.account, None, "no route");

        let failing = backend();
        let broken = Reply::json(500, r#"{"detail": "overview exploded"}"#);
        failing.respond("GET", "/overview", broken);
        assert_eq!(
            launched(&failing, &[]).await.expect("connected").account,
            Some(Err("HTTP 500: overview exploded".to_owned()))
        );
    }

    /// R2: the read is for the welcome panel only, so one that hangs is
    /// given up long before a request's own bounds.
    #[tokio::test]
    async fn an_account_overview_that_hangs_does_not_hold_the_launch() {
        let own = backend();
        let late = Reply::json(200, "{}").delay(Duration::from_secs(20));
        own.respond("GET", "/overview", late);
        let began = std::time::Instant::now();
        let account = launched(&own, &[]).await.expect("connected").account;
        assert!(began.elapsed() < Duration::from_secs(10));
        assert_eq!(
            account,
            Some(Err("the backend did not answer within 3 s".to_owned()))
        );
    }

    /// The account is asked about only while there is no thread to speak of.
    #[tokio::test]
    async fn a_thread_not_started_is_read_first_and_the_account_only_without_one() {
        for (thread, account) in [
            (Reply::json(200, r#"{"thread": {"exists": true}}"#), false),
            (Reply::json(200, r#"{"thread": {"exists": false}}"#), true),
            (Reply::json(200, r#"{"thread": {}}"#), true),
            (Reply::json(500, "{}"), true),
        ] {
            let own = backend();
            own.respond("GET", "/threads/new-1/overview", thread.clone());
            own.respond("GET", "/overview", Reply::json(200, "{}"));
            let live = connect(&saved_at(&own.base_url()), None).await;
            let client = live
                .map_err(|problem| problem.message)
                .expect("connected")
                .client;
            let read = read_unstarted(&client, "new-1").await;
            assert_eq!(read.account.is_some(), account, "{thread:?}");
            let asked = asked(&own);
            assert_eq!(asked[2], "GET /threads/new-1/overview");
            assert_eq!(asked.len(), 3 + usize::from(account), "{asked:?}");
        }
    }

    /// A launch asked for a thread asks nothing of the account, whether it
    /// opens it or ends for want of it.
    #[tokio::test]
    async fn a_launch_asked_for_a_thread_does_not_read_the_account() {
        let own = backend();
        let listed = r#"{"threads": [{"thread_id": "thread-1", "title": "Notes"}]}"#;
        own.respond("GET", "/threads", Reply::json(200, listed));
        let empty = Reply::json(200, r#"{"thread_id": "thread-1", "messages": []}"#);
        own.respond("GET", "/threads/thread-1/history", empty);
        own.respond("GET", "/overview", Reply::json(200, "{}"));
        for arguments in [&["-r", "thread-1"][..], &["-c"]] {
            let connected = launched(&own, arguments).await.expect("connected");
            assert!(connected.opened.is_some(), "{arguments:?}");
            assert_eq!(connected.account, None, "{arguments:?}");
        }
        assert!(launched(&own, &["-r", "gone"]).await.is_err());
        let asked = asked(&own);
        assert!(!asked.contains(&"GET /overview".to_owned()), "{asked:?}");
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
