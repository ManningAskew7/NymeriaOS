//! What a launch does: reads the settings, picks the mode, and runs it.

use std::future::Future;
use std::io::{IsTerminal as _, Read as _};
use std::path::PathBuf;
use std::process::ExitCode;

use nym_core::text::sentence;
use nym_protocol::Client;
use nym_term::caps::{Platform, Unusable, unusable};

use crate::args::{Args, Command};
use crate::config::{
    Ambient, CliConfig, Connection, EnvFiles, cli_config_path, install_root, resolve,
};
use crate::connect::{self, Live};
use crate::files::io_reason;
use crate::local_signin::LocalSignIn;
use crate::nearby::{self, Nearby};
use crate::signals::Signals;
use crate::threads::{self, ThreadRef};
use crate::{chat, export_mode, list, oneshot, stdio};

/// Exit status of a launch that failed.
pub const FAILED: u8 = 1;
/// Exit status of a launch asked for something it cannot do as asked, as
/// the parser's own usage errors.
pub const USAGE: u8 = 2;
/// Exit status when the reader of standard output went away
/// (`nym list | head`): the shell's status for a process ended by SIGPIPE.
pub const CLOSED_PIPE: u8 = 128 + 13;

/// Everything read from the surroundings before any I/O with a backend.
#[derive(Debug)]
pub struct Settings {
    pub connection: Connection,
    /// How to sign in to a backend on this machine without a token; `None`
    /// when there is nowhere to save one (no home directory).
    pub local: Option<LocalSignIn>,
    /// Where else on this machine a backend may be, for a hint.
    pub nearby: Nearby,
    /// The saved-login file (`cli.json`), which also holds the status bar
    /// layout and has the composer's history beside it; `None` without a
    /// home directory.
    pub cli_config: Option<PathBuf>,
}

impl Settings {
    /// Reads the environment, the install's env files and the saved login.
    /// Nothing is written, and none of it is network I/O.
    pub fn load(args: &Args) -> Self {
        let ambient = Ambient::from_process();
        let flags = args.flags();
        let env_files = install_root(&flags, &ambient)
            .map(|root| EnvFiles::read(&root))
            .unwrap_or_default();
        let cli_config = cli_config_path(&ambient);
        let saved = cli_config.as_deref().map(CliConfig::load);
        let connection = resolve(
            &flags,
            &ambient,
            &env_files,
            saved.as_ref().and_then(CliConfig::active),
        );
        let local = cli_config
            .clone()
            .map(|path| LocalSignIn::from_settings(&flags, &ambient, path));
        let nearby = Nearby::from_settings(&ambient, &env_files, cli_config.clone());
        Self {
            connection,
            local,
            nearby,
            cli_config,
        }
    }
}

/// Runs the mode the command line asks for.
pub fn run(args: &Args) -> ExitCode {
    let settings = Settings::load(args);
    let status = if args.command == Some(Command::List) {
        block_on(list::run(&settings))
    } else if let Some(message) = &args.message {
        match read_message(message) {
            Ok(message) => block_on(oneshot::run(&settings, args, &message)),
            Err(reason) => fail(&reason),
        }
    } else if let Some(reference) = &args.export {
        block_on(export_mode::run(&settings, args, reference))
    } else {
        return chat::run(args, settings);
    };
    ExitCode::from(status)
}

/// One line on standard error, then the failure status.
pub fn fail(reason: &str) -> u8 {
    stdio::err_line(&format!("Error: {reason}"));
    FAILED
}

/// The process could not set itself up; the failure status.
pub fn cannot_start(error: &std::io::Error) -> u8 {
    fail(&format!("nym could not start: {}.", io_reason(error)))
}

/// Whether a session can be drawn here, asked before anything is. When not,
/// the reason is said and `Err` carries the exit status.
///
/// The streams come first: without a terminal, what `TERM` says is not what
/// is wrong. Both of them: the input library falls back to the controlling
/// terminal when standard input is not one, and the session would then draw
/// into whatever file or pipe standard output is.
pub fn check_terminal() -> Result<(), u8> {
    if !(std::io::stdin().is_terminal() && std::io::stdout().is_terminal()) {
        return Err(fail(
            "The interactive session needs a terminal on standard input and output. `nym -m TEXT` \
             sends one message without one.",
        ));
    }
    // One that takes no escape sequences would show every frame as text
    // (D182).
    let reason = match unusable(Platform::CURRENT, |name| std::env::var(name).ok()) {
        None => return Ok(()),
        Some(Unusable::Dumb) => {
            "TERM is dumb, so the interactive session cannot be drawn here. `nym -m TEXT` sends \
             one message and `nym list` lists the threads."
        }
        Some(Unusable::Unset) => {
            "TERM is not set, so the interactive session cannot be drawn here. Try \
             `TERM=xterm-256color nym`, or `nym -m TEXT` to send one message."
        }
    };
    fail(reason);
    Err(USAGE)
}

/// The one-shot message: the argument, or all of standard input for `-`,
/// without surrounding whitespace.
fn read_message(argument: &str) -> Result<String, String> {
    let text = if argument == "-" {
        let mut text = String::new();
        std::io::stdin()
            .read_to_string(&mut text)
            .map_err(|error| {
                format!(
                    "Could not read the message from standard input: {}.",
                    io_reason(&error)
                )
            })?;
        text
    } else {
        argument.to_owned()
    };
    let text = text.trim();
    if text.is_empty() {
        return Err("The message is empty.".to_owned());
    }
    Ok(text.to_owned())
}

/// The runtime everything here runs on: one thread.
pub fn runtime() -> std::io::Result<tokio::runtime::Runtime> {
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
}

/// Runs a non-interactive mode on a runtime of its own.
fn block_on(mode: impl Future<Output = u8>) -> u8 {
    match runtime() {
        Ok(runtime) => {
            let status = runtime.block_on(mode);
            // Not waited for: a name lookup in flight runs on a blocking
            // thread that nothing can interrupt, and a signal that ended
            // the mode must end the process.
            runtime.shutdown_background();
            status
        }
        Err(error) => cannot_start(&error),
    }
}

/// Waits for `work`, unless a signal that ends the process arrives first:
/// then `Err` carries the signal's number.
pub async fn unless_signalled<T>(
    signals: &mut Signals,
    work: impl Future<Output = T>,
) -> Result<T, u8> {
    tokio::select! {
        biased;
        number = signals.next() => Err(number),
        value = work => Ok(value),
    }
}

/// Connects for a mode that ends when it cannot, and says what the user
/// should know once. The error is what to show.
pub async fn connect(settings: &Settings) -> Result<Live, String> {
    let connection = &settings.connection;
    let live = match connect::connect(connection, settings.local.as_ref()).await {
        Ok(live) => live,
        Err(problem) => {
            return Err(nearby::last_words(&settings.nearby, connection, problem).await);
        }
    };
    for warning in &live.warnings {
        stdio::err_line(warning);
    }
    Ok(live)
}

/// Which thread a launch works on.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Target {
    /// `-r` or `-c` named a thread that exists.
    Existing(ThreadRef),
    /// Neither flag: a thread that does not exist yet.
    New,
}

/// Resolves `-r` and `-c` against the account's threads. The error is the
/// sentence to show.
pub async fn target(client: &Client, args: &Args) -> Result<Target, String> {
    let found = match (&args.resume, args.continue_last) {
        (Some(reference), _) => named(client, reference).await?,
        (None, true) => threads::most_recent(&account_threads(client).await?)
            .map_err(|error| error.to_string())?
            .clone(),
        (None, false) => return Ok(Target::New),
    };
    Ok(Target::Existing(found))
}

/// The thread `reference` names among the account's.
pub async fn named(client: &Client, reference: &str) -> Result<ThreadRef, String> {
    let listed = account_threads(client).await?;
    threads::resolve(&listed, reference)
        .cloned()
        .map_err(|error| error.to_string())
}

async fn account_threads(client: &Client) -> Result<Vec<ThreadRef>, String> {
    let listed = client
        .threads()
        .await
        .map_err(|error| sentence(&format!("Could not list the threads: {error}")))?;
    Ok(listed
        .into_iter()
        .map(|thread| ThreadRef {
            id: thread.thread_id,
            title: thread.title,
            updated_at: thread.updated_at.unwrap_or_default(),
            created_at: thread.created_at.unwrap_or_default(),
        })
        .collect())
}
