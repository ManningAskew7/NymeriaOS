//! Startup: from a resolved [`Connection`] to a backend that answered and
//! accepted the token, or a plain statement of why not.
//!
//! The policy follows the Python client (`select_agent_client`): an explicit
//! setting (a flag or the environment) is taken at its word, so a failure
//! with it ends the launch (D17); a saved login that cannot reach its
//! backend, or whose backend answers with a server error, starts
//! disconnected and is retried. With no token and a backend on this machine,
//! the launch signs itself in through the install's own command (D20).

use nym_core::text::{one_line, sanitize, sentence};
use nym_protocol::{Client, ClientConfig, Error, Health, Identity, VersionWarning};

use crate::config::{CliConfig, Connection, Profile, Source, Sourced, save_active_profile};
use crate::local_signin::{LocalSignIn, SignIn};
use crate::login::{Place, Secret, may_not_act_as, no_answer, prove};
use crate::nearby::same_place;

/// A backend that answered and accepted the token.
#[derive(Debug)]
pub struct Live {
    pub client: Client,
    /// The token the client carries, for a later `/account switch` or token
    /// exchange, and where it came from. Never shown: its `Debug` is hidden.
    pub token: Sourced<Secret>,
    pub identity: Identity,
    /// Things to tell the user once (an old backend, for one).
    pub warnings: Vec<String>,
    /// How long the health check took, in milliseconds.
    pub latency_ms: u64,
    /// The version the backend reported (`GET /health`), as sent; empty
    /// when it reported none. Part of the command catalog cache's key.
    pub backend_version: String,
    /// The saved login's own address, when the connection was made with that
    /// login in place of one asked for without a token ([`Self::address`]).
    pub saved_at: Option<String>,
}

impl Live {
    /// Where the connection is, and what named it: `asked`, or the address
    /// of the saved login it was made with, which may spell the same place
    /// another way.
    pub fn address(&self, asked: &Sourced<String>) -> Sourced<String> {
        self.saved_at.as_ref().map_or_else(
            || asked.clone(),
            |saved| Sourced::new(saved.clone(), Source::Saved),
        )
    }
}

/// Why the launch is not connected.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Problem {
    /// One sentence for the user, already cleaned.
    pub message: String,
    pub kind: ProblemKind,
    pub backend: Backend,
}

/// What the backend's address did, for the bar and for whether a backend at
/// another address is worth a look (`nearby.rs`).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Backend {
    /// Not the trouble: it was not asked, or its health check passed.
    Fine,
    /// Nothing answered.
    Silent,
    /// It answered, and the answer was a failure.
    Failing,
}

impl Backend {
    /// What a request that failed says about the address.
    pub const fn after(error: &Error) -> Self {
        match error {
            Error::Rejected(_) | Error::Protocol(_) => Self::Failing,
            Error::TimedOut { answer_began, .. } | Error::Transport { answer_began, .. } => {
                if *answer_began {
                    Self::Failing
                } else {
                    Self::Silent
                }
            }
            Error::Invalid(_) => Self::Fine,
            // Something may have answered, but nothing that can be talked
            // to: the address or the certificate is what to look at.
            Error::Unreachable(_) | Error::Tls(_) => Self::Silent,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ProblemKind {
    /// Nothing is wrong with the settings, the backend is just not there
    /// yet: start disconnected and keep trying.
    Retry,
    /// Trying again cannot help until the user changes something, but the
    /// settings were not explicit: start disconnected and say so.
    Stuck,
    /// An explicit setting failed: end the launch with exit code 1.
    Fatal,
}

/// Connects once: health, then the identity call that proves the token.
///
/// `local` is how this launch may sign itself in to a backend on this
/// machine (see [`LocalSignIn`]): used when no token is configured, and once
/// when a saved token is refused by the backend the saved login names.
/// A token the user configured for this run is never replaced.
pub async fn connect(
    connection: &Connection,
    local: Option<&LocalSignIn>,
) -> Result<Live, Problem> {
    let url = &connection.api_url;
    let explicit = connection.explicit();
    let configured = connection.token.as_ref().map(|token| token.value.as_str());
    let client = client_for(connection, configured)?;
    // Only for a backend on this machine, and not after a sign-out.
    let local = local
        .filter(|local| client.is_local() && CliConfig::load(&local.cli_config).local_auto_login);
    if configured.is_none() && local.is_none() {
        return Err(not_signed_in(connection));
    }

    let asked = std::time::Instant::now();
    let health = client
        .health()
        .await
        .map_err(|error| unreachable_problem(connection, &error))?;
    let latency_ms = u64::try_from(asked.elapsed().as_millis()).unwrap_or(u64::MAX);
    if !health.is_ok() {
        // A status other than `ok` is a backend still coming up; no status
        // at all is something else answering on the port.
        let starting = !health.status.trim().is_empty();
        return Err(Problem {
            message: if starting {
                format!(
                    "{} is not ready yet (status {}).",
                    addressed(url),
                    sanitize(&health.status)
                )
            } else {
                format!("{} answered, but not as a Nymeria backend.", addressed(url))
            },
            kind: if starting && !explicit {
                ProblemKind::Retry
            } else {
                fatal_if(explicit)
            },
            backend: Backend::Failing,
        });
    }
    let backend_version = health.version.clone().unwrap_or_default();
    let mut warnings = version_warnings(&health);

    let (client, mut token) = match (&connection.token, local) {
        (Some(token), _) => (client, token.clone()),
        (None, Some(local)) => {
            if let Some(live) = saved_meanwhile(connection, local, None).await {
                return Ok(live);
            }
            let issued = sign_in(connection, local, false, &mut warnings).await?;
            (
                client_for(connection, Some(&issued))?,
                Sourced::new(issued, Source::Install),
            )
        }
        (None, None) => return Err(not_signed_in(connection)),
    };
    let (client, identity) = match client.me().await {
        Ok(identity) => (client, identity),
        Err(error) => {
            // A saved login for this machine that its backend no longer
            // knows (the install was set up again): sign in afresh, once.
            let Some(local) = local.filter(|_| saved_login_refused(connection, &error)) else {
                return Err(rejected_problem(connection, &token.source, &error));
            };
            if let Some(live) = saved_meanwhile(connection, local, configured).await {
                return Ok(live);
            }
            let issued = sign_in(connection, local, true, &mut warnings).await?;
            let client = client_for(connection, Some(&issued))?;
            token = Sourced::new(issued, Source::Install);
            match client.me().await {
                Ok(identity) => (client, identity),
                Err(error) => return Err(rejected_problem(connection, &token.source, &error)),
            }
        }
    };
    Ok(Live {
        client,
        token: Sourced::new(Secret::new(token.value), token.source),
        identity,
        warnings,
        latency_ms,
        backend_version,
        saved_at: None,
    })
}

/// What to tell the user once about the backend's version.
pub fn version_warnings(health: &Health) -> Vec<String> {
    match health.version_warning() {
        Some(VersionWarning::Older { backend, minimum }) => vec![format!(
            "The backend runs {}, older than {minimum}, the oldest nym was built for. Some things may not work.",
            sanitize(&backend)
        )],
        Some(VersionWarning::Unreadable { .. }) => vec![
            "The backend did not report a version nym can read. Some things may not work."
                .to_owned(),
        ],
        None => Vec::new(),
    }
}

/// Connects with a token another terminal saved since this launch read its
/// settings, when there is one for this backend and it works. Two clients
/// waiting on one backend then share the token the first one saved, and the
/// second mints none. `refused` is the token this launch already tried.
///
/// The token goes to the address it was saved for, once a backend answers
/// there: the spelling asked for (`localhost` for `127.0.0.1`) may lead to
/// another program (D101).
async fn saved_meanwhile(
    connection: &Connection,
    local: &LocalSignIn,
    refused: Option<&str>,
) -> Option<Live> {
    let config = CliConfig::load(&local.cli_config);
    let saved = config.active()?;
    let here = same_place(&saved.api_url, &connection.api_url.value);
    if saved.api_key.is_empty() || !here || Some(saved.api_key.as_str()) == refused {
        return None;
    }
    let place = Place {
        api_url: saved.api_url.clone(),
        user_id: acting_as(connection).unwrap_or("default").to_owned(),
    };
    let token = Sourced::new(Secret::new(saved.api_key.clone()), Source::Saved);
    let live = prove(&place, &token).await.ok()?;
    Some(Live {
        saved_at: Some(place.api_url),
        ..live
    })
}

const SIGN_IN_ADVICE: &str = "Run /login in nym, pass --api-key, or set NYMERIA_CLI_API_KEY.";

/// The address as a message shows it: it is the user's text, taken as it
/// came, and may hold an escape sequence or a line break.
fn shown(url: &Sourced<String>) -> String {
    one_line(&url.value)
}

/// The address and what set it, for a message about it.
fn addressed(url: &Sourced<String>) -> String {
    let source = match &url.source {
        Source::Saved => "the saved login's address".to_owned(),
        Source::Default => "the default address".to_owned(),
        source => source.phrase(),
    };
    format!("{} ({})", shown(url), one_line(&source))
}

/// No token, and no way for this machine to get one.
fn not_signed_in(connection: &Connection) -> Problem {
    Problem {
        message: format!(
            "Not signed in to {}. {SIGN_IN_ADVICE}",
            addressed(&connection.api_url)
        ),
        kind: ProblemKind::Stuck,
        backend: Backend::Fine,
    }
}

/// The user this connection acts as, when it is not the token's own.
fn acting_as(connection: &Connection) -> Option<&str> {
    let user = &connection.user_id;
    (user.source != Source::Default && user.value != "default").then_some(user.value.as_str())
}

fn client_for(connection: &Connection, token: Option<&str>) -> Result<Client, Problem> {
    let url = &connection.api_url;
    let mut config = ClientConfig::new(url.value.clone());
    config.token = token.map(str::to_owned);
    // The server takes the user from the token; acting as someone else is
    // an admin feature and only asked for when the user named one.
    config.act_as = acting_as(connection).map(str::to_owned);
    Client::new(config).map_err(|error| Problem {
        message: format!(
            "Cannot use the backend address {}: {}",
            one_line(&url.source.phrase()),
            sentence(&error.to_string())
        ),
        kind: fatal_if(connection.explicit()),
        backend: Backend::Fine,
    })
}

/// The saved login's own token, refused by the backend that login names.
/// A token or an address from a flag or the environment is the user's
/// choice for this run and is left alone.
fn saved_login_refused(connection: &Connection, error: &Error) -> bool {
    let refused = matches!(error, Error::Rejected(rejection) if rejection.status == 401);
    let saved_token = connection
        .token
        .as_ref()
        .is_some_and(|token| token.source == Source::Saved);
    refused && saved_token && connection.api_url.source == Source::Saved
}

/// Signs in through the install's own command, saves the token, and says so
/// once. `replacing` when a saved token was refused first.
async fn sign_in(
    connection: &Connection,
    local: &LocalSignIn,
    replacing: bool,
    warnings: &mut Vec<String>,
) -> Result<String, Problem> {
    let url = &connection.api_url;
    let user_id = &connection.user_id.value;
    match local.run(&url.value, user_id).await {
        SignIn::Token(token) => {
            let mut note = String::new();
            if replacing {
                note.push_str("The saved token was refused, so this install created a new one. ");
            }
            note.push_str(&format!(
                "Signed in to the local backend at {} with a token from this install. Not the \
                 one you meant? /login connects to a different backend.",
                shown(url)
            ));
            let saved = save_active_profile(
                &local.cli_config,
                &Profile {
                    api_url: url.value.clone(),
                    api_key: token.clone(),
                    user_id: user_id.clone(),
                },
            );
            if let Err(error) = saved {
                note.push_str(&format!(
                    " It could not be saved ({error}), so the next launch signs in again."
                ));
            }
            warnings.push(note);
            Ok(token)
        }
        SignIn::BackendDown(reason) => Err(Problem {
            message: format!("Could not connect to {}: {reason}.", addressed(url)),
            kind: if connection.explicit() {
                ProblemKind::Fatal
            } else {
                ProblemKind::Retry
            },
            backend: Backend::Silent,
        }),
        SignIn::Cannot(reason) => Err(Problem {
            message: format!(
                "Not signed in to {}: {reason}. {SIGN_IN_ADVICE}",
                shown(url)
            ),
            kind: ProblemKind::Stuck,
            backend: Backend::Fine,
        }),
    }
}

/// A status that says "not now" rather than "no": a server error (a proxy
/// in front of a backend that is restarting answers 502 to 504) or a rate
/// limit.
const fn passing(status: u16) -> bool {
    status >= 500 || status == 429
}

const fn fatal_if(explicit: bool) -> ProblemKind {
    if explicit {
        ProblemKind::Fatal
    } else {
        ProblemKind::Stuck
    }
}

/// The health call failed: the backend is down, unreachable, or not what
/// the address says.
fn unreachable_problem(connection: &Connection, error: &Error) -> Problem {
    let url = &connection.api_url;
    let explicit = connection.explicit();
    let kind = match error {
        // "Nobody is listening" and "the server cannot answer right now" are
        // worth waiting for, when the address is the saved or default one.
        Error::Unreachable(_) | Error::TimedOut { .. } | Error::Transport { .. } if !explicit => {
            ProblemKind::Retry
        }
        Error::Rejected(rejection) if !explicit && passing(rejection.status) => ProblemKind::Retry,
        _ => fatal_if(explicit),
    };
    Problem {
        message: no_answer(&addressed(url), error),
        kind,
        backend: Backend::after(error),
    }
}

/// The identity call failed: usually the token was refused. `token`: where
/// the one presented came from.
fn rejected_problem(connection: &Connection, token: &Source, error: &Error) -> Problem {
    let url = &connection.api_url;
    let Error::Rejected(rejection) = error else {
        return unreachable_problem(connection, error);
    };
    if rejection.status != 401 {
        let explicit = connection.explicit();
        let message = match acting_as(connection) {
            Some(user) if rejection.status == 403 => format!(
                "{} To use this token's own account, pass --user-id default, or run /login \
                 --user-id default in nym.",
                may_not_act_as(&shown(url), &sanitize(user), rejection)
            ),
            _ => format!(
                "Could not check the token at {}: {}",
                shown(url),
                sentence(&rejection.to_string())
            ),
        };
        return Problem {
            message,
            kind: if !explicit && passing(rejection.status) {
                ProblemKind::Retry
            } else {
                fatal_if(explicit)
            },
            // A server error is the backend failing; any other refusal is
            // its answer to this sign-in.
            backend: if passing(rejection.status) {
                Backend::Failing
            } else {
                Backend::Fine
            },
        };
    }
    let (which, advice, kind) = match token {
        Source::Flag(flag) => (
            format!("from {flag}"),
            "Check its value.".to_owned(),
            ProblemKind::Fatal,
        ),
        Source::Env(var) => (
            format!("in {var}"),
            "It is set in the environment; unset it or replace it.".to_owned(),
            ProblemKind::Fatal,
        ),
        Source::EnvFile { var, path } => (
            format!("in {var}"),
            format!(
                "It is set in {}; fix it there or pass --api-key.",
                one_line(&path.display().to_string())
            ),
            ProblemKind::Fatal,
        ),
        login => (
            format!("from {login}"),
            "Run /login in nym with a new token, or pass --api-key.".to_owned(),
            ProblemKind::Stuck,
        ),
    };
    Problem {
        message: format!(
            "{} refused the token {which}: {} {advice}",
            shown(url),
            sentence(&rejection.to_string())
        ),
        kind,
        backend: Backend::Fine,
    }
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use nym_testkit::backend::{MockBackend, Reply};

    use super::*;
    use crate::config::Sourced;

    const HEALTH: &str = r#"{"status": "ok", "version": "0.2.0-beta.8"}"#;
    const ME: &str =
        r#"{"id": "sam", "email": "sam@example.com", "display_name": "Sam", "role": "user"}"#;

    fn backend() -> MockBackend {
        let backend = MockBackend::start();
        backend.respond("GET", "/health", Reply::json(200, HEALTH));
        backend.respond("GET", "/me", Reply::json(200, ME));
        backend
    }

    fn connection(url: &str, url_source: Source, token: Option<Source>) -> Connection {
        Connection {
            api_url: Sourced::new(url.to_owned(), url_source),
            token: token.map(|source| Sourced::new("nym_secret_token".to_owned(), source)),
            user_id: Sourced::new("default".to_owned(), Source::Default),
        }
    }

    /// An address nothing listens on. Port 1 is never handed out to a test
    /// that binds port 0, and binding it needs privileges, so no mock
    /// backend started by a parallel test can take it.
    fn dead_url() -> String {
        "http://127.0.0.1:1".to_owned()
    }

    async fn problem(connection: &Connection) -> Problem {
        connect(connection, None).await.expect_err("not connected")
    }

    #[tokio::test]
    async fn a_backend_that_accepts_the_token_is_live_with_its_identity() {
        let backend = backend();
        let live = connect(
            &connection(&backend.base_url(), Source::Saved, Some(Source::Saved)),
            None,
        )
        .await
        .expect("connected");
        assert_eq!(live.identity.id, "sam");
        assert_eq!(live.client.base_url(), backend.base_url());
        assert!(live.warnings.is_empty(), "{:?}", live.warnings);
        // The command catalog cache is kept per backend version.
        assert_eq!(live.backend_version, "0.2.0-beta.8");

        let requests = backend.requests();
        let paths: Vec<&str> = requests.iter().map(|r| r.path.as_str()).collect();
        assert_eq!(paths, ["/health", "/me"]);
        assert_eq!(
            requests[1].header("authorization"),
            Some("Bearer nym_secret_token")
        );
        // The default user is the token's own: nobody is impersonated.
        assert_eq!(requests[1].header("x-nymeria-act-as"), None);
    }

    #[tokio::test]
    async fn a_named_user_is_acted_as_and_the_default_one_is_not() {
        let backend = backend();
        let mut named = connection(&backend.base_url(), Source::Saved, Some(Source::Saved));
        named.user_id = Sourced::new("kim".to_owned(), Source::Flag("--user-id"));
        connect(&named, None).await.expect("connected");
        assert_eq!(
            backend.requests()[1].header("x-nymeria-act-as"),
            Some("kim")
        );
    }

    #[tokio::test]
    async fn without_a_token_nothing_is_asked_and_the_launch_is_stuck() {
        let backend = backend();
        let problem = problem(&connection(&backend.base_url(), Source::Default, None)).await;
        assert_eq!(problem.kind, ProblemKind::Stuck);
        // CN09: the way to sign in is this client's own.
        let url = backend.base_url();
        assert_eq!(
            problem.message,
            format!(
                "Not signed in to {url} (the default address). Run /login in nym, pass --api-key, \
                 or set NYMERIA_CLI_API_KEY."
            )
        );
        assert!(backend.requests().is_empty());
    }

    #[tokio::test]
    async fn a_silent_address_is_retried_only_when_nobody_chose_it_explicitly() {
        let url = dead_url();
        for (url_source, token_source, kind) in [
            (Source::Saved, Source::Saved, ProblemKind::Retry),
            (Source::Default, Source::Saved, ProblemKind::Retry),
            (Source::Flag("--api-url"), Source::Saved, ProblemKind::Fatal),
            (
                Source::Env("NYMERIA_API_URL"),
                Source::Saved,
                ProblemKind::Fatal,
            ),
            (Source::Saved, Source::Flag("--api-key"), ProblemKind::Fatal),
        ] {
            let problem = problem(&connection(&url, url_source.clone(), Some(token_source))).await;
            assert_eq!(problem.kind, kind, "{url_source:?}: {}", problem.message);
        }
    }

    #[tokio::test]
    async fn a_message_about_the_address_says_once_what_set_it() {
        let file = |var| Source::EnvFile {
            var,
            path: PathBuf::from("/srv/nymeria/.env"),
        };
        let sources = [
            (Source::Flag("--api-url"), "set by --api-url"),
            (Source::Env("NYMERIA_API_URL"), "set by NYMERIA_API_URL"),
            (
                file("NYMERIA_API_URL"),
                "set by NYMERIA_API_URL in /srv/nymeria/.env",
            ),
            (
                Source::Port(Box::new(Source::Env("API_PORT"))),
                "set by API_PORT",
            ),
            (Source::Saved, "the saved login's address"),
            (Source::Login, "from /login"),
            (Source::Default, "the default address"),
        ];
        let (starting, stranger) = (MockBackend::start(), MockBackend::start());
        starting.respond(
            "GET",
            "/health",
            Reply::json(200, r#"{"status": "booting"}"#),
        );
        stranger.respond("GET", "/health", Reply::json(200, r#"{"hello": "world"}"#));
        let (starting, stranger, dead) = (starting.base_url(), stranger.base_url(), dead_url());
        for (source, phrase) in sources {
            let said = async |url: &str, token: Option<Source>| {
                problem(&connection(url, source.clone(), token))
                    .await
                    .message
            };
            let message = said(&dead, Some(Source::Saved)).await;
            assert!(
                message.starts_with(&format!("Nothing answers at {dead} ({phrase}): ")),
                "{message}"
            );
            assert_eq!(
                said(&starting, Some(Source::Saved)).await,
                format!("{starting} ({phrase}) is not ready yet (status booting).")
            );
            assert_eq!(
                said(&stranger, Some(Source::Saved)).await,
                format!("{stranger} ({phrase}) answered, but not as a Nymeria backend.")
            );
            let message = said(&dead, None).await;
            assert!(
                message.starts_with(&format!("Not signed in to {dead} ({phrase}). ")),
                "{message}"
            );
        }
    }

    /// What `connect` says at `<backend>/<ending>`, whichever way it goes
    /// wrong or right, with `ending` also in the paths the messages name.
    async fn everything_said_about(ending: &str) -> Vec<String> {
        // As the URL library sends it: an escape is encoded, a line feed
        // dropped.
        let under = format!("/{}", ending.replace('\u{1b}', "%1B").replace('\n', ""));
        let answering = |health: (u16, &str), me: (u16, &str)| {
            let backend = MockBackend::start();
            backend.respond(
                "GET",
                &format!("{under}/health"),
                Reply::json(health.0, health.1),
            );
            backend.respond("GET", &format!("{under}/me"), Reply::json(me.0, me.1));
            let url = format!("{}/{ending}", backend.base_url());
            (backend, url)
        };
        let file = |var| Source::EnvFile {
            var,
            path: PathBuf::from(format!("/srv/{ending}/.env")),
        };
        let mut said = Vec::new();

        let dead = format!("{}/{ending}", dead_url());
        for token in [None, Some(Source::Saved)] {
            let connection = connection(&dead, file("NYMERIA_API_URL"), token);
            said.push(problem(&connection).await.message);
        }
        // One it cannot use at all: only what set it is named.
        let unusable = connection("http://user:pw@localhost:1", file("NYMERIA_API_URL"), None);
        said.push(problem(&unusable).await.message);
        for (health, me) in [
            ((200, r#"{"status": "booting"}"#), (200, ME)),
            ((200, r#"{"hello": "world"}"#), (200, ME)),
            ((200, HEALTH), (500, r#"{"detail": "broken"}"#)),
            (
                (200, HEALTH),
                (403, r#"{"detail": "Act-As requires admin"}"#),
            ),
            ((200, HEALTH), (401, r#"{"detail": "Invalid API key"}"#)),
        ] {
            let (_backend, url) = answering(health, me);
            let token = file("NYMERIA_SERVICE_TOKEN");
            let mut connection = connection(&url, Source::Flag("--api-url"), Some(token));
            connection.user_id = Sourced::new("kim".to_owned(), Source::Flag("--user-id"));
            said.push(problem(&connection).await.message);
        }
        // This machine's own sign-in: not there, refused, done, and done but
        // not saved (its directory is a file).
        let (_backend, url) = answering((200, HEALTH), (200, ME));
        let mut helper = Helper::new("escapes", PRINT_TOKEN);
        helper.sign_in.command = format!("/nonexistent/{ending}").into();
        let tokenless = connection(&url, Source::Flag("--api-url"), None);
        let gone = connect(&tokenless, Some(&helper.sign_in)).await;
        said.push(gone.expect_err("not connected").message);
        for (body, signs_in, saves) in [
            ("exit 5", false, true),
            (PRINT_TOKEN, true, true),
            (PRINT_TOKEN, false, false),
        ] {
            let (_backend, url) = answering((200, HEALTH), (200, ME));
            let mut helper = Helper::new("escapes", body);
            if !saves {
                let blocked = helper.dir.join(ending.replace('/', "_"));
                std::fs::write(&blocked, "").expect("written");
                helper.sign_in.cli_config = blocked.join("cli.json");
            }
            let connection = connection(&url, Source::Flag("--api-url"), None);
            match connect(&connection, Some(&helper.sign_in)).await {
                Ok(live) => said.extend(live.warnings),
                Err(problem) => said.push(problem.message),
            }
            assert_eq!(helper.saved().is_some(), signs_in);
        }
        said
    }

    #[tokio::test]
    async fn an_escape_sequence_or_a_line_break_in_an_address_never_reaches_the_terminal() {
        // The second one has no end: only itself goes, not the rest of the
        // sentence.
        for (ending, shown) in [
            ("\u{1b}[31mred", "red"),
            ("\u{1b}]0;title", ""),
            ("a\nError:-a-line-of-its-own", "a Error:-a-line-of-its-own"),
        ] {
            let said = everything_said_about(ending).await;
            assert_eq!(said.len(), 12, "{said:#?}");
            // Of a path too only itself goes.
            assert!(
                said[11].contains("(could not write ")
                    && said[11].ends_with(", so the next launch signs in again."),
                "{said:#?}"
            );
            for message in said {
                assert!(!message.contains(['\u{1b}', '\n']), "{message:?}");
                let named = |end| message.contains(&format!("/{shown}{end}"));
                // An address it cannot use is not named, only its file.
                let file = message.starts_with("Cannot use ")
                    && message.contains(&format!(" in /srv/{shown}"));
                assert!(named(' ') || named(':') || file, "{message:?}");
            }
        }
    }

    #[tokio::test]
    async fn an_answer_that_is_not_a_nymeria_backend_is_not_retried() {
        let backend = MockBackend::start();
        backend.respond("GET", "/health", Reply::json(200, r#"{"hello": "world"}"#));
        for (source, kind) in [
            (Source::Saved, ProblemKind::Stuck),
            (Source::Flag("--api-url"), ProblemKind::Fatal),
        ] {
            let problem = problem(&connection(
                &backend.base_url(),
                source,
                Some(Source::Saved),
            ))
            .await;
            assert_eq!(problem.kind, kind);
            assert!(
                problem
                    .message
                    .contains("answered, but not as a Nymeria backend"),
                "{}",
                problem.message
            );
        }
    }

    #[tokio::test]
    async fn a_backend_that_is_still_coming_up_is_waited_for() {
        // EB6: a saved login is retried while its backend, or the proxy in
        // front of it, says "not now".
        let replies = [
            Reply::json(200, r#"{"status": "starting"}"#),
            Reply::json(502, "<html>Bad Gateway</html>"),
            Reply::json(503, r#"{"detail": "starting up"}"#),
            Reply::json(429, r#"{"detail": "slow down"}"#),
        ];
        for reply in replies {
            let backend = MockBackend::start();
            backend.respond("GET", "/health", reply);
            for (source, kind) in [
                (Source::Saved, ProblemKind::Retry),
                (Source::Default, ProblemKind::Retry),
                // Named for this run: taken at its word.
                (Source::Flag("--api-url"), ProblemKind::Fatal),
            ] {
                let problem = problem(&connection(
                    &backend.base_url(),
                    source,
                    Some(Source::Saved),
                ))
                .await;
                assert_eq!(problem.kind, kind, "{}", problem.message);
            }
        }
        // A plain "no" is not waited for.
        let backend = MockBackend::start();
        backend.respond(
            "GET",
            "/health",
            Reply::json(404, r#"{"detail": "Not Found"}"#),
        );
        let problem = problem(&connection(
            &backend.base_url(),
            Source::Saved,
            Some(Source::Saved),
        ))
        .await;
        assert_eq!(problem.kind, ProblemKind::Stuck, "{}", problem.message);
    }

    #[tokio::test]
    async fn a_refused_token_names_where_it_came_from_and_never_the_token() {
        let backend = backend();
        backend.respond(
            "GET",
            "/me",
            Reply::json(401, r#"{"detail": "Invalid API key"}"#),
        );
        let file = Source::EnvFile {
            var: "NYMERIA_SERVICE_TOKEN",
            path: PathBuf::from("/srv/nymeria/.env"),
        };
        let url = backend.base_url();
        for (source, kind, token, advice) in [
            (
                Source::Flag("--api-key"),
                ProblemKind::Fatal,
                "the token from --api-key",
                "Check its value.",
            ),
            (
                Source::Env("NYMERIA_CLI_API_KEY"),
                ProblemKind::Fatal,
                "the token in NYMERIA_CLI_API_KEY",
                "It is set in the environment; unset it or replace it.",
            ),
            (
                file,
                ProblemKind::Fatal,
                "the token in NYMERIA_SERVICE_TOKEN",
                "It is set in /srv/nymeria/.env; fix it there or pass --api-key.",
            ),
            (
                Source::Saved,
                ProblemKind::Stuck,
                "the token from the saved login",
                "Run /login in nym with a new token, or pass --api-key.",
            ),
        ] {
            let problem = problem(&connection(
                &backend.base_url(),
                Source::Saved,
                Some(source),
            ))
            .await;
            assert_eq!(problem.kind, kind, "{}", problem.message);
            // The setting is named once, and the token never.
            assert_eq!(
                problem.message,
                format!("{url} refused {token}: HTTP 401: Invalid API key. {advice}")
            );
        }
    }

    /// CN17: the backend's only 403 at `/me` is a valid token that is not an
    /// admin's acting as somebody else, so no other token is asked for.
    #[tokio::test]
    async fn a_403_is_about_who_the_token_may_act_as_and_never_asks_for_another_token() {
        let backend = backend();
        backend.respond(
            "GET",
            "/me",
            Reply::json(403, r#"{"detail": "Act-As requires admin"}"#),
        );
        let url = backend.base_url();
        let user = |source| Sourced::new("kim".to_owned(), source);
        for (token, user, kind) in [
            (
                Source::Saved,
                user(Source::Flag("--user-id")),
                ProblemKind::Stuck,
            ),
            (Source::Saved, user(Source::Saved), ProblemKind::Stuck),
            (
                Source::Flag("--api-key"),
                user(Source::Saved),
                ProblemKind::Fatal,
            ),
            (
                Source::Env("NYMERIA_CLI_API_KEY"),
                user(Source::Flag("--user-id")),
                ProblemKind::Fatal,
            ),
        ] {
            let mut acting = connection(&url, Source::Saved, Some(token));
            acting.user_id = user;
            let problem = problem(&acting).await;
            assert_eq!(problem.kind, kind, "{}", problem.message);
            assert_eq!(
                problem.message,
                format!(
                    "{url} does not let this token act as kim: HTTP 403: Act-As requires admin. \
                     Acting as somebody else takes an admin's token. To use this token's own \
                     account, pass --user-id default, or run /login --user-id default in nym."
                )
            );
        }
        // Any other refusal while acting as somebody is said as it came:
        // whom the token may act as is not what is wrong.
        for (status, detail) in [(404, "user not found"), (500, "boom")] {
            let body = format!(r#"{{"detail": "{detail}"}}"#);
            backend.respond("GET", "/me", Reply::json(status, body));
            let mut acting = connection(&url, Source::Saved, Some(Source::Saved));
            acting.user_id = user(Source::Saved);
            assert_eq!(
                problem(&acting).await.message,
                format!("Could not check the token at {url}: HTTP {status}: {detail}.")
            );
        }
        backend.respond(
            "GET",
            "/me",
            Reply::json(403, r#"{"detail": "Act-As requires admin"}"#),
        );
        // Acting as nobody else, a 403 is not the backend's own: it is said
        // as it came, and the token is not blamed.
        let problem = problem(&connection(&url, Source::Saved, Some(Source::Saved))).await;
        assert_eq!(
            problem.message,
            format!("Could not check the token at {url}: HTTP 403: Act-As requires admin.")
        );
        assert_eq!(problem.kind, ProblemKind::Stuck);
    }

    /// SB23, CN20: whether the address answered decides what the bar says
    /// and whether another address is worth a look.
    #[tokio::test]
    async fn a_problem_says_whether_the_backend_answered() {
        let backend = MockBackend::start();
        let url = backend.base_url();
        let at = |url: &str| connection(url, Source::Saved, Some(Source::Saved));
        assert_eq!(problem(&at(&dead_url())).await.backend, Backend::Silent);
        backend.respond("GET", "/health", Reply::hang_up());
        assert_eq!(problem(&at(&url)).await.backend, Backend::Silent);
        for reply in [
            Reply::raw(502, "text/html", "<html>Bad Gateway</html>"),
            Reply::json(404, r#"{"detail": "Not Found"}"#),
            Reply::json(200, r#"{"status": "starting"}"#),
            Reply::json(200, r#"{"hello": "world"}"#),
            Reply::raw(200, "text/html", "<html>a web server</html>"),
        ] {
            backend.respond("GET", "/health", reply);
            let problem = problem(&at(&url)).await;
            assert_eq!(problem.backend, Backend::Failing, "{}", problem.message);
        }
        // Healthy: a refused sign-in is not the backend failing, a server
        // error at the sign-in is.
        backend.respond("GET", "/health", Reply::json(200, HEALTH));
        for (status, answered) in [
            (401, Backend::Fine),
            (403, Backend::Fine),
            (500, Backend::Failing),
        ] {
            backend.respond("GET", "/me", Reply::json(status, r#"{"detail": "no"}"#));
            assert_eq!(problem(&at(&url)).await.backend, answered, "{status}");
        }
        let unsigned = connection(&url, Source::Saved, None);
        assert_eq!(problem(&unsigned).await.backend, Backend::Fine);
        // An answer that began and was lost is an answer; a TLS failure is
        // none (D191).
        let cut = |answer_began| Error::Transport {
            reason: "cut".to_owned(),
            answer_began,
        };
        let late = |answer_began| Error::TimedOut {
            after: std::time::Duration::from_secs(1),
            answer_began,
        };
        for (error, says) in [
            (cut(true), Backend::Failing),
            (cut(false), Backend::Silent),
            (late(true), Backend::Failing),
            (late(false), Backend::Silent),
            (Error::Tls("bad certificate".to_owned()), Backend::Silent),
        ] {
            assert_eq!(Backend::after(&error), says, "{error:?}");
        }
    }

    #[tokio::test]
    async fn a_failure_of_the_identity_call_that_is_not_about_the_token_says_so() {
        let backend = backend();
        backend.respond(
            "GET",
            "/me",
            Reply::json(500, r#"{"detail": "database is locked"}"#),
        );
        // A server error may pass: a saved login waits, a setting named for
        // this run ends the launch.
        for (source, kind) in [
            (Source::Saved, ProblemKind::Retry),
            (Source::Flag("--api-url"), ProblemKind::Fatal),
        ] {
            let problem = problem(&connection(
                &backend.base_url(),
                source,
                Some(Source::Saved),
            ))
            .await;
            assert_eq!(problem.kind, kind);
            assert!(
                problem.message.contains("Could not check the token")
                    && problem.message.contains("database is locked"),
                "{}",
                problem.message
            );
        }
        // A refusal that is not about the token and not passing: said, not
        // waited for.
        backend.respond("GET", "/me", Reply::json(404, r#"{"detail": "Not Found"}"#));
        let problem = problem(&connection(
            &backend.base_url(),
            Source::Saved,
            Some(Source::Saved),
        ))
        .await;
        assert_eq!(problem.kind, ProblemKind::Stuck, "{}", problem.message);
    }

    #[tokio::test]
    async fn an_old_or_unreadable_backend_version_is_one_warning() {
        let backend = backend();
        for (health, needle) in [
            (r#"{"status": "ok", "version": "0.1.0"}"#, "0.1.0"),
            (
                r#"{"status": "ok", "version": "0.1.0-\u001b[31mrc"}"#,
                "0.1.0-rc,",
            ),
            (
                r#"{"status": "ok", "version": "\u001b[31mnope"}"#,
                "did not report a version",
            ),
            (r#"{"status": "ok"}"#, "did not report a version"),
        ] {
            backend.respond("GET", "/health", Reply::json(200, health));
            let live = connect(
                &connection(&backend.base_url(), Source::Saved, Some(Source::Saved)),
                None,
            )
            .await
            .expect("connected");
            assert_eq!(live.warnings.len(), 1, "{health}");
            assert!(live.warnings[0].contains(needle), "{:?}", live.warnings);
            assert!(!live.warnings[0].contains('\u{1b}'), "{:?}", live.warnings);
        }
    }

    #[tokio::test]
    async fn an_address_that_cannot_be_used_is_refused_before_any_request() {
        let problem = problem(&connection(
            "http://user:pw@localhost:1",
            Source::Flag("--api-url"),
            Some(Source::Saved),
        ))
        .await;
        assert_eq!(problem.kind, ProblemKind::Fatal);
        assert!(
            problem
                .message
                .starts_with("Cannot use the backend address set by --api-url: "),
            "{}",
            problem.message
        );
        assert!(!problem.message.contains("pw"), "{}", problem.message);
    }

    // ---- signing in to a backend on this machine without a token ----

    /// A scratch directory with a stand-in for the `nymeria` command: a
    /// script that records its arguments and then runs `body`.
    struct Helper {
        dir: crate::test_dir::TestDir,
        sign_in: LocalSignIn,
    }

    impl Helper {
        fn new(test: &str, body: &str) -> Self {
            let dir = crate::test_dir::TestDir::new(&format!("connect-{test}"));
            let script = dir.join("nymeria");
            nym_testkit::script::executable(
                &script,
                &format!("#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$0.args\"\n{body}\n"),
            );
            Self {
                sign_in: LocalSignIn {
                    command: script.into(),
                    root: None,
                    cli_config: dir.join("cli.json"),
                },
                dir,
            }
        }

        /// The arguments the command was run with; `None` when it never ran.
        fn arguments(&self) -> Option<Vec<String>> {
            let text = std::fs::read_to_string(self.dir.join("nymeria.args")).ok()?;
            Some(text.lines().map(str::to_owned).collect())
        }

        fn saved(&self) -> Option<serde_json::Value> {
            let text = std::fs::read_to_string(&self.sign_in.cli_config).ok()?;
            Some(serde_json::from_str(&text).expect("cli.json is JSON"))
        }
    }

    const LOCAL_TOKEN: &str = "nym_issued_by_this_install_0123456789";
    const PRINT_TOKEN: &str = "printf 'nym_issued_by_this_install_0123456789\\n'";

    #[tokio::test]
    async fn without_a_token_a_local_backend_is_signed_in_to_and_the_login_saved() {
        let backend = backend();
        let helper = Helper::new("signs-in", PRINT_TOKEN);
        let url = backend.base_url();
        let live = connect(
            &connection(&url, Source::Default, None),
            Some(&helper.sign_in),
        )
        .await
        .expect("connected");

        assert_eq!(live.identity.id, "sam");
        assert_eq!(
            helper.arguments().expect("the command ran"),
            [
                "cli-token",
                "--api-url",
                url.as_str(),
                "--cli-config",
                helper.sign_in.cli_config.to_str().expect("a UTF-8 path"),
                "--user-id",
                "default",
            ]
        );
        // The command ran only once a backend had answered, and the token it
        // printed is the one presented.
        let requests = backend.requests();
        let paths: Vec<&str> = requests.iter().map(|r| r.path.as_str()).collect();
        assert_eq!(paths, ["/health", "/me"]);
        assert_eq!(requests[0].header("authorization"), None);
        assert_eq!(
            requests[1].header("authorization"),
            Some(format!("Bearer {LOCAL_TOKEN}").as_str())
        );
        let saved = helper.saved().expect("the login was saved");
        let profile = &saved["profiles"][saved["active_profile"].as_str().expect("active")];
        assert_eq!(profile["api_key"], LOCAL_TOKEN);
        assert_eq!(profile["api_url"], url.as_str());
        assert_eq!(live.warnings.len(), 1, "{:?}", live.warnings);
        // CN26: which backend, and what to do when it is the wrong one.
        assert_eq!(
            live.warnings[0],
            format!(
                "Signed in to the local backend at {url} with a token from this install. Not the \
                 one you meant? /login connects to a different backend."
            )
        );
        // CN19: `/doctor api` names it so.
        assert_eq!(live.token.source, Source::Install);
    }

    #[tokio::test]
    async fn the_install_root_of_the_launch_is_passed_on() {
        let backend = backend();
        let mut helper = Helper::new("root", PRINT_TOKEN);
        helper.sign_in.root = Some(PathBuf::from("/srv/my install"));
        let mut connection = connection(&backend.base_url(), Source::Default, None);
        connection.user_id = Sourced::new("ops".to_owned(), Source::Flag("--user-id"));
        connect(&connection, Some(&helper.sign_in))
            .await
            .expect("connected");
        let arguments = helper.arguments().expect("the command ran");
        assert_eq!(arguments[..3], ["--root", "/srv/my install", "cli-token"]);
        // For the account this launch names, and saved as that account's.
        assert_eq!(arguments[arguments.len() - 2..], ["--user-id", "ops"]);
        let saved = helper.saved().expect("saved");
        let profile = &saved["profiles"][saved["active_profile"].as_str().expect("active")];
        assert_eq!(profile["user_id"], "ops");
    }

    #[tokio::test]
    async fn a_backend_that_is_not_on_this_machine_is_never_signed_in_to_this_way() {
        let helper = Helper::new("remote", PRINT_TOKEN);
        // A documentation address: nothing is sent there either.
        let problem = connect(
            &connection("http://192.0.2.1:9", Source::Saved, None),
            Some(&helper.sign_in),
        )
        .await
        .expect_err("not connected");
        assert_eq!(problem.kind, ProblemKind::Stuck);
        assert!(
            problem.message.starts_with("Not signed in to "),
            "{}",
            problem.message
        );
        assert_eq!(helper.arguments(), None, "the command never ran");
    }

    #[tokio::test]
    async fn a_signed_out_profile_is_not_signed_back_in() {
        let backend = backend();
        let helper = Helper::new("signed-out", PRINT_TOKEN);
        std::fs::write(
            &helper.sign_in.cli_config,
            r#"{"version": 1, "active_profile": null, "profiles": {}, "local_auto_login": false}"#,
        )
        .expect("write cli.json");
        let problem = connect(
            &connection(&backend.base_url(), Source::Default, None),
            Some(&helper.sign_in),
        )
        .await
        .expect_err("not connected");
        assert_eq!(problem.kind, ProblemKind::Stuck);
        assert_eq!(helper.arguments(), None, "the command never ran");
        assert!(backend.requests().is_empty());
    }

    #[tokio::test]
    async fn a_local_backend_that_is_down_is_waited_for_without_running_the_command() {
        let helper = Helper::new("down", PRINT_TOKEN);
        let problem = connect(
            &connection(&dead_url(), Source::Default, None),
            Some(&helper.sign_in),
        )
        .await
        .expect_err("not connected");
        assert_eq!(problem.kind, ProblemKind::Retry, "{}", problem.message);
        assert_eq!(
            helper.arguments(),
            None,
            "no Python start for a silent port"
        );
    }

    #[tokio::test]
    async fn the_commands_refusals_are_said_and_no_login_is_saved() {
        let backend = backend();
        for (test, body, kind, needle) in [
            (
                "cannot",
                "echo 'nymeria cli-token: it is probably a different install' >&2; exit 4",
                ProblemKind::Stuck,
                "it is probably a different install. Run /login in nym, pass --api-key",
            ),
            (
                "went-down",
                "echo 'nymeria cli-token: the backend stopped answering' >&2; exit 3",
                ProblemKind::Retry,
                "the backend stopped answering",
            ),
            (
                // A token on stdout does not count when the status says no.
                "lying",
                "printf 'nym_issued_by_this_install_0123456789\\n'; exit 4",
                ProblemKind::Stuck,
                "this install could not create a token",
            ),
            (
                "old",
                "exit 2",
                ProblemKind::Stuck,
                "too old to sign nym in",
            ),
        ] {
            let helper = Helper::new(test, body);
            let problem = connect(
                &connection(&backend.base_url(), Source::Default, None),
                Some(&helper.sign_in),
            )
            .await
            .expect_err("not connected");
            assert_eq!(problem.kind, kind, "{test}: {}", problem.message);
            assert!(
                problem.message.contains(needle),
                "{test}: {}",
                problem.message
            );
            assert_eq!(helper.saved(), None, "{test}: nothing is saved");
            assert!(
                backend.requests().iter().all(|r| r.path == "/health"),
                "{test}: no token was presented"
            );
        }
    }

    #[tokio::test]
    async fn a_missing_command_is_said_plainly() {
        let backend = backend();
        let mut helper = Helper::new("missing", PRINT_TOKEN);
        helper.sign_in.command = helper.dir.join("no-such-command").into();
        let problem = connect(
            &connection(&backend.base_url(), Source::Default, None),
            Some(&helper.sign_in),
        )
        .await
        .expect_err("not connected");
        assert_eq!(problem.kind, ProblemKind::Stuck);
        assert!(
            problem
                .message
                .contains("command was not found, so nym cannot sign itself in"),
            "{}",
            problem.message
        );
    }

    #[tokio::test]
    async fn a_configured_token_is_never_replaced_by_a_local_sign_in() {
        let backend = backend();
        backend.respond(
            "GET",
            "/me",
            Reply::json(401, r#"{"detail": "Invalid API key"}"#),
        );
        for (url_source, token_source) in [
            (Source::Saved, Source::Flag("--api-key")),
            (Source::Saved, Source::Env("NYMERIA_CLI_API_KEY")),
            // The saved token sent to an address the saved login never named.
            (Source::Flag("--api-url"), Source::Saved),
            (Source::Env("NYMERIA_API_URL"), Source::Saved),
        ] {
            let helper = Helper::new("configured", PRINT_TOKEN);
            let problem = connect(
                &connection(&backend.base_url(), url_source, Some(token_source)),
                Some(&helper.sign_in),
            )
            .await
            .expect_err("not connected");
            assert!(
                problem.message.contains("Invalid API key"),
                "{}",
                problem.message
            );
            assert_eq!(helper.arguments(), None, "the command never ran");
            assert_eq!(helper.saved(), None);
        }
    }

    #[tokio::test]
    async fn a_saved_token_its_own_backend_refuses_is_replaced_once_and_said() {
        let backend = std::sync::Arc::new(backend());
        backend.respond(
            "GET",
            "/me",
            Reply::json(401, r#"{"detail": "Invalid API key"}"#),
        );
        // The command takes a moment; meanwhile the backend starts accepting
        // (the mock cannot tell one bearer from another).
        let helper = Helper::new("replaced", &format!("sleep 0.4; {PRINT_TOKEN}"));
        // The login file still holds the token that is about to be refused:
        // it is not tried a second time.
        save_login(&helper, &backend.base_url(), "nym_secret_token");
        let flip = {
            let backend = std::sync::Arc::clone(&backend);
            let ran = helper.dir.join("nymeria.args");
            std::thread::spawn(move || {
                while !ran.exists() {
                    std::thread::sleep(std::time::Duration::from_millis(5));
                }
                backend.respond("GET", "/me", Reply::json(200, ME));
            })
        };
        let live = connect(
            &connection(&backend.base_url(), Source::Saved, Some(Source::Saved)),
            Some(&helper.sign_in),
        )
        .await
        .expect("connected");
        flip.join().expect("the watcher");

        let bearers: Vec<Option<String>> = backend
            .requests()
            .iter()
            .filter(|r| r.path == "/me")
            .map(|r| r.header("authorization").map(str::to_owned))
            .collect();
        assert_eq!(
            bearers,
            [
                Some("Bearer nym_secret_token".to_owned()),
                Some(format!("Bearer {LOCAL_TOKEN}")),
            ]
        );
        assert!(
            live.warnings[0]
                .starts_with("The saved token was refused, so this install created a new one."),
            "{:?}",
            live.warnings
        );
        assert_eq!(live.token.source, Source::Install);
        let saved = helper.saved().expect("the new login was saved");
        assert_eq!(saved["profiles"]["default"]["api_key"], LOCAL_TOKEN);
    }

    #[tokio::test]
    async fn a_login_that_cannot_be_saved_still_connects_and_says_so() {
        let backend = backend();
        let mut helper = Helper::new("unsaved", PRINT_TOKEN);
        // A file where the directory should be.
        std::fs::write(helper.dir.join("blocked"), "x").expect("write");
        helper.sign_in.cli_config = helper.dir.join("blocked").join("cli.json");
        let live = connect(
            &connection(&backend.base_url(), Source::Default, None),
            Some(&helper.sign_in),
        )
        .await
        .expect("connected");
        assert!(
            live.warnings[0]
                .contains("/login connects to a different backend. It could not be saved")
                && live.warnings[0].contains("the next launch signs in again"),
            "{:?}",
            live.warnings
        );
    }

    #[tokio::test]
    async fn a_saved_token_that_fails_for_another_reason_is_kept() {
        for status in [403, 500] {
            let backend = backend();
            backend.respond(
                "GET",
                "/me",
                Reply::json(status, r#"{"detail": "not now"}"#),
            );
            let helper = Helper::new("kept", PRINT_TOKEN);
            let problem = connect(
                &connection(&backend.base_url(), Source::Saved, Some(Source::Saved)),
                Some(&helper.sign_in),
            )
            .await
            .expect_err("not connected");
            assert!(
                problem.message.contains("not now"),
                "{status}: {}",
                problem.message
            );
            assert_eq!(helper.arguments(), None, "{status}: the command never ran");
        }
    }

    #[tokio::test]
    async fn a_new_token_that_is_refused_too_ends_it_there() {
        let backend = backend();
        backend.respond(
            "GET",
            "/me",
            Reply::json(401, r#"{"detail": "Invalid API key"}"#),
        );
        let helper = Helper::new("refused-twice", PRINT_TOKEN);
        let problem = connect(
            &connection(&backend.base_url(), Source::Saved, Some(Source::Saved)),
            Some(&helper.sign_in),
        )
        .await
        .expect_err("not connected");
        assert!(
            problem.message.contains("Invalid API key"),
            "{}",
            problem.message
        );
        let asked = backend
            .requests()
            .iter()
            .filter(|r| r.path == "/me")
            .count();
        assert_eq!(asked, 2, "the saved token, then the new one, and no more");
    }

    #[tokio::test]
    async fn an_address_named_for_this_run_whose_backend_goes_away_ends_the_launch() {
        let backend = backend();
        let helper = Helper::new("explicit-down", "exit 3");
        let problem = connect(
            &connection(&backend.base_url(), Source::Flag("--api-url"), None),
            Some(&helper.sign_in),
        )
        .await
        .expect_err("not connected");
        assert_eq!(problem.kind, ProblemKind::Fatal, "{}", problem.message);
        assert!(
            problem
                .message
                .contains("no Nymeria backend is answering yet")
        );
    }

    // ---- a token another terminal saved since this launch began ----

    fn save_login(helper: &Helper, url: &str, token: &str) {
        save_active_profile(
            &helper.sign_in.cli_config,
            &Profile {
                api_url: url.to_owned(),
                api_key: token.to_owned(),
                user_id: "default".to_owned(),
            },
        )
        .expect("save the login");
    }

    #[tokio::test]
    async fn a_login_another_terminal_saved_meanwhile_is_used_and_none_is_minted() {
        // Spelled the other way, it is the same backend (D101).
        for (saved_at, launched_at) in [
            ("127.0.0.1", "127.0.0.1"),
            ("localhost", "127.0.0.1"),
            ("127.0.0.1", "localhost"),
        ] {
            let backend = backend();
            let helper = Helper::new("shared", PRINT_TOKEN);
            let at = |host: &str| backend.base_url().replace("127.0.0.1", host);
            // This launch found no token; by the time it connects there is
            // one.
            save_login(
                &helper,
                &format!("{}/", at(saved_at)),
                "nym_saved_by_the_other_terminal",
            );
            let live = connect(
                &connection(&at(launched_at), Source::Default, None),
                Some(&helper.sign_in),
            )
            .await
            .expect("connected");

            assert_eq!(live.identity.id, "sam");
            assert_eq!(live.token.source, Source::Saved);
            assert_eq!(helper.arguments(), None, "the command never ran");
            let bearers: Vec<Option<String>> = backend
                .requests()
                .iter()
                .filter(|r| r.path == "/me")
                .map(|r| r.header("authorization").map(str::to_owned))
                .collect();
            assert_eq!(
                bearers,
                [Some("Bearer nym_saved_by_the_other_terminal".to_owned())]
            );
            // The same token again: a later request of this client carries
            // it.
            let _ = live.client.threads().await;
            assert_eq!(
                backend
                    .requests()
                    .last()
                    .expect("a request")
                    .header("authorization"),
                Some("Bearer nym_saved_by_the_other_terminal")
            );
            assert!(live.warnings.is_empty(), "{:?}", live.warnings);
        }
    }

    #[tokio::test]
    async fn a_login_saved_meanwhile_is_used_at_its_own_address_only() {
        // `localhost`, which a launch goes to by default, may be another
        // program than the `127.0.0.1` the login was saved for.
        let Some((backend, stranger)) = MockBackend::start_pair() else {
            return;
        };
        for program in [&backend, &stranger] {
            program.respond("GET", "/health", Reply::json(200, HEALTH));
            program.respond("GET", "/me", Reply::json(200, ME));
        }
        let saved_at = backend.base_url();
        let launched_at = saved_at.replace("127.0.0.1", "localhost");
        let helper = Helper::new("own-address", PRINT_TOKEN);
        save_login(&helper, &saved_at, "nym_saved_by_the_other_terminal");
        let asked = connection(&launched_at, Source::Default, None);
        let live = connect(&asked, Some(&helper.sign_in))
            .await
            .expect("connected");
        assert_eq!(live.client.base_url(), saved_at);
        // What the session holds from now on, and what `/doctor api` says.
        assert_eq!(
            live.address(&asked.api_url),
            Sourced::new(saved_at, Source::Saved)
        );
        assert_eq!(live.token.source, Source::Saved);
        assert_eq!(helper.arguments(), None, "the command never ran");
        // As every later request of the session goes.
        let _ = live.client.threads().await;
        assert!(
            stranger
                .requests()
                .iter()
                .all(|request| request.header("authorization").is_none()),
            "{:?}",
            stranger.requests()
        );
        let last = backend.requests().pop().expect("a request");
        assert_eq!(last.path, "/threads");
        assert_eq!(
            last.header("authorization"),
            Some("Bearer nym_saved_by_the_other_terminal")
        );
    }

    #[tokio::test]
    async fn a_saved_login_for_another_backend_is_not_sent_here() {
        let backend = backend();
        let here = backend.base_url();
        for elsewhere in [
            dead_url(),
            here.replace("http://", "https://"),
            format!("{here}/nymeria"),
            here.replace("127.0.0.1", "127.0.0.2"),
        ] {
            let helper = Helper::new("elsewhere", PRINT_TOKEN);
            save_login(&helper, &elsewhere, "nym_for_the_other_backend");
            connect(
                &connection(&here, Source::Default, None),
                Some(&helper.sign_in),
            )
            .await
            .expect("connected");
            assert!(
                helper.arguments().is_some(),
                "{elsewhere}: it signed in afresh"
            );
        }
        assert!(
            backend
                .requests()
                .iter()
                .all(|r| r.header("authorization") != Some("Bearer nym_for_the_other_backend")),
            "the other backend's token never left for this one"
        );
    }

    #[tokio::test]
    async fn a_refused_login_that_another_terminal_already_replaced_is_reused() {
        let backend = backend();
        // The mock cannot tell bearers apart: it refuses the first request
        // (the old token) and accepts every one after it.
        backend.respond_in_order(
            "GET",
            "/me",
            vec![
                Reply::json(401, r#"{"detail": "Invalid API key"}"#),
                Reply::json(200, ME),
            ],
        );
        let helper = Helper::new("replaced-elsewhere", PRINT_TOKEN);
        // The file already holds the other terminal's new token; this launch
        // read the old one.
        save_login(&helper, &backend.base_url(), "nym_the_new_one");
        let live = connect(
            &connection(&backend.base_url(), Source::Saved, Some(Source::Saved)),
            Some(&helper.sign_in),
        )
        .await
        .expect("connected");

        assert_eq!(helper.arguments(), None, "the command never ran");
        let bearers: Vec<Option<String>> = backend
            .requests()
            .iter()
            .filter(|r| r.path == "/me")
            .map(|r| r.header("authorization").map(str::to_owned))
            .collect();
        assert_eq!(
            bearers,
            [
                Some("Bearer nym_secret_token".to_owned()),
                Some("Bearer nym_the_new_one".to_owned()),
            ]
        );
        assert_eq!(live.identity.id, "sam");
    }

    #[tokio::test]
    async fn the_command_runs_in_a_process_group_of_its_own() {
        // A Ctrl+C or a closing terminal signals this client's group. The
        // command must not be in it: it finishes or cleans up by itself.
        let backend = backend();
        let helper = Helper::new(
            "group",
            &format!("echo \"$$ $(ps -o pgid= -p $$)\" > \"$0.group\"; {PRINT_TOKEN}"),
        );
        connect(
            &connection(&backend.base_url(), Source::Default, None),
            Some(&helper.sign_in),
        )
        .await
        .expect("connected");
        let recorded = std::fs::read_to_string(helper.dir.join("nymeria.group")).expect("it ran");
        let mut fields = recorded.split_whitespace();
        let (pid, group) = (fields.next(), fields.next());
        assert!(pid.is_some() && pid == group, "{recorded:?}");
    }
}
