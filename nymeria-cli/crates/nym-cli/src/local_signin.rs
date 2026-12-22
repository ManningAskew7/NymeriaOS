//! Signing in to a backend on this machine without a pasted token.
//!
//! This client never opens the install's account store. It runs the Python
//! `nymeria cli-token` command once and saves the token that prints: the
//! command mints a token, presents it to the backend, and prints it only
//! after the install's own store confirmed that the backend verified it
//! (`Nymeria/nymeria/triggers/cli/token_helper.py` holds the contract and
//! the exit statuses read here). So a process that merely answers on the
//! port never ends up with a live token.
//!
//! The command is never killed: it holds a token until it has confirmed or
//! revoked it, and it revokes the token itself when nobody is left to read
//! it. A run this client stops waiting for is left to finish.

use std::ffi::OsString;
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::time::Duration;

use nym_core::text::{one_line, sanitize};

use crate::config::{Ambient, Flags};
use crate::files::io_reason;

/// Names the `nymeria` command to run when it is not the one on `PATH`.
pub const COMMAND_VAR: &str = "NYMERIA_CLI_HELPER";
const DEFAULT_COMMAND: &str = "nymeria";
/// Longer than the command's own deadline (20 s) plus a cold Python start.
const WAIT: Duration = Duration::from_secs(60);
/// The command's exit statuses.
const EXIT_BACKEND_DOWN: i32 = 3;
const EXIT_CANNOT_SIGN_IN: i32 = 4;
const EXIT_USAGE: i32 = 2;
/// A reason is one line of a few hundred characters at most.
const REASON_LIMIT: usize = 300;

/// What is needed to run the command for this launch.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LocalSignIn {
    pub command: OsString,
    /// `--root`, when the launch named an install root.
    pub root: Option<PathBuf>,
    /// The saved-login file the token is for.
    pub cli_config: PathBuf,
}

/// How a run ended. Deliberately without `Debug`: one variant holds a token.
#[derive(Clone, PartialEq, Eq)]
pub enum SignIn {
    Token(String),
    /// No backend answers yet: worth trying again later.
    BackendDown(String),
    /// This machine cannot sign the client in; the reason is for the user.
    Cannot(String),
}

impl LocalSignIn {
    pub fn from_settings(flags: &Flags, ambient: &Ambient, cli_config: PathBuf) -> Self {
        let command = ambient
            .env
            .get(COMMAND_VAR)
            .map(|value| value.trim())
            .filter(|value| !value.is_empty())
            .unwrap_or(DEFAULT_COMMAND);
        // The install this launch read its settings from, so the command
        // opens the same one. The default root is named only when it is
        // there: without it the command finds its install its own way.
        let root = crate::config::install_root(flags, ambient).filter(|root| {
            flags.root.is_some() || ambient.var("NYMERIA_PROJECT_ROOT").is_some() || root.is_dir()
        });
        Self {
            command: command.into(),
            root,
            cli_config,
        }
    }

    /// Runs the command for `user_id` against `api_url` and reads its answer.
    pub async fn run(&self, api_url: &str, user_id: &str) -> SignIn {
        let mut command = Command::new(&self.command);
        if let Some(root) = &self.root {
            command.arg("--root").arg(root);
        }
        command
            .args(["cli-token", "--api-url", api_url, "--cli-config"])
            .arg(&self.cli_config)
            .args(["--user-id", user_id])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        // Its own process group: a Ctrl+C or a closing terminal ends this
        // client, not the command in the middle of a sign-in. Left alone it
        // finishes, finds nobody reading, and revokes what it minted.
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt as _;
            command.process_group(0);
        }

        // A plain thread, not the runtime's blocking pool: a runtime that is
        // dropped waits for its pool (the session's and the modes' are shut
        // down without waiting; a test's is dropped), and a thread left
        // behind ends with the process (the command then finds nobody
        // reading and revokes what it minted).
        let (sender, receiver) = tokio::sync::oneshot::channel();
        let spawned = std::thread::Builder::new()
            .name("sign-in".to_owned())
            .spawn(move || {
                let _ = sender.send(command.output());
            });
        if let Err(error) = spawned {
            return SignIn::Cannot(format!(
                "could not start the local sign-in ({})",
                io_reason(&error)
            ));
        }
        match tokio::time::timeout(WAIT, receiver).await {
            Err(_) => SignIn::Cannot(format!(
                "the local sign-in did not finish within {} s",
                WAIT.as_secs()
            )),
            Ok(Err(_)) => SignIn::Cannot("the local sign-in stopped unexpectedly".to_owned()),
            Ok(Ok(Err(error))) if error.kind() == std::io::ErrorKind::NotFound => {
                SignIn::Cannot(format!(
                    "the `{}` command was not found, so nym cannot sign itself in",
                    one_line(&self.command.to_string_lossy())
                ))
            }
            Ok(Ok(Err(error))) => SignIn::Cannot(format!(
                "could not run `{}` ({})",
                one_line(&self.command.to_string_lossy()),
                io_reason(&error)
            )),
            Ok(Ok(Ok(output))) => classify(output.status.code(), &output.stdout, &output.stderr),
        }
    }
}

/// Reads the command's answer: a token only from a clean exit that printed
/// exactly one.
fn classify(code: Option<i32>, stdout: &[u8], stderr: &[u8]) -> SignIn {
    let reason = reason(stderr);
    match code {
        Some(0) => match token(stdout) {
            Some(token) => SignIn::Token(token),
            None => SignIn::Cannot(
                "the local sign-in answered with something that is not a token".to_owned(),
            ),
        },
        Some(EXIT_BACKEND_DOWN) => SignIn::BackendDown(
            reason.unwrap_or_else(|| "no Nymeria backend is answering yet".to_owned()),
        ),
        Some(EXIT_CANNOT_SIGN_IN) => SignIn::Cannot(
            reason.unwrap_or_else(|| "this install could not create a token".to_owned()),
        ),
        Some(EXIT_USAGE) => SignIn::Cannot(
            "the installed `nymeria` is too old to sign nym in (it has no cli-token command)"
                .to_owned(),
        ),
        other => SignIn::Cannot(format!(
            "the local sign-in failed ({}){}",
            other.map_or_else(
                || "ended by a signal".to_owned(),
                |code| format!("exit status {code}")
            ),
            reason
                .map(|reason| format!(": {reason}"))
                .unwrap_or_default()
        )),
    }
}

/// The token the command printed: one line of printable ASCII and nothing
/// else. Anything other than that is not trusted to be one.
fn token(stdout: &[u8]) -> Option<String> {
    let text = std::str::from_utf8(stdout).ok()?;
    let line = text.strip_suffix('\n').unwrap_or(text);
    let line = line.strip_suffix('\r').unwrap_or(line);
    let plausible = (16..=512).contains(&line.len()) && line.bytes().all(|b| b.is_ascii_graphic());
    plausible.then(|| line.to_owned())
}

/// The command's reason: its last non-blank line on standard error (Python
/// warnings may come before it), without the command's own prefix.
fn reason(stderr: &[u8]) -> Option<String> {
    let text = String::from_utf8_lossy(stderr);
    let line = text
        .lines()
        .rev()
        .map(str::trim)
        .find(|line| !line.is_empty())?;
    let line = line.strip_prefix("nymeria cli-token: ").unwrap_or(line);
    let clean = sanitize(line);
    let cut: String = clean.chars().take(REASON_LIMIT).collect();
    Some(cut.trim_end_matches('.').to_owned())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn kind(outcome: &SignIn) -> (&'static str, &str) {
        match outcome {
            SignIn::Token(token) => ("token", token),
            SignIn::BackendDown(reason) => ("down", reason),
            SignIn::Cannot(reason) => ("cannot", reason),
        }
    }

    #[test]
    fn a_clean_exit_with_one_printable_line_is_a_token() {
        let printed = b"nym_0123456789abcdefABCDEF-_\n";
        assert_eq!(
            kind(&classify(Some(0), printed, b"")),
            ("token", "nym_0123456789abcdefABCDEF-_")
        );
        assert_eq!(
            kind(&classify(
                Some(0),
                b"nym_0123456789abcdef\r\n",
                b"a warning\n"
            )),
            ("token", "nym_0123456789abcdef")
        );
    }

    #[test]
    fn anything_else_on_a_clean_exit_is_not_trusted() {
        for printed in [
            &b""[..],
            b"\n",
            b"short\n",
            b"nym_0123456789abcdef\nnym_second_line_0123\n",
            b"token: nym_0123456789abcdef\n",
            b"nym_0123456789\x1b[31mabcdef\n",
            b"nym_0123456789abcd\xff\xfe\n",
            b" nym_0123456789abcdef\n",
        ] {
            let outcome = classify(Some(0), printed, b"");
            assert_eq!(
                kind(&outcome),
                (
                    "cannot",
                    "the local sign-in answered with something that is not a token"
                ),
                "{printed:?}"
            );
        }
        assert_eq!(kind(&classify(Some(0), &[b'a'; 513], b"")).0, "cannot");
    }

    #[test]
    fn a_token_on_stdout_is_ignored_unless_the_exit_was_clean() {
        let printed = b"nym_0123456789abcdef\n";
        for code in [Some(1), Some(2), Some(3), Some(4), Some(101), None] {
            assert_ne!(kind(&classify(code, printed, b"")).0, "token", "{code:?}");
        }
    }

    #[test]
    fn the_statuses_map_to_retry_later_and_cannot_with_the_commands_reason() {
        let stderr = b"SomeWarning: noise\nnymeria cli-token: no Nymeria backend is answering at http://localhost:8000\n\n";
        assert_eq!(
            kind(&classify(Some(3), b"", stderr)),
            (
                "down",
                "no Nymeria backend is answering at http://localhost:8000"
            )
        );
        assert_eq!(
            kind(&classify(
                Some(4),
                b"",
                b"nymeria cli-token: it is a different install.\n"
            )),
            ("cannot", "it is a different install")
        );
        assert_eq!(
            kind(&classify(Some(4), b"", b"")),
            ("cannot", "this install could not create a token")
        );
        let (what, reason) = (
            kind(&classify(Some(2), b"", b"usage: nymeria ...\n")).0,
            classify(Some(2), b"", b"usage: nymeria ...\n"),
        );
        assert_eq!(what, "cannot");
        assert!(kind(&reason).1.contains("too old"), "{}", kind(&reason).1);
        assert_eq!(
            kind(&classify(Some(1), b"", b"Traceback\nValueError: boom\n")),
            (
                "cannot",
                "the local sign-in failed (exit status 1): ValueError: boom"
            )
        );
        assert_eq!(
            kind(&classify(None, b"", b"")),
            ("cannot", "the local sign-in failed (ended by a signal)")
        );
    }

    #[test]
    fn a_reason_cannot_drive_the_terminal_or_run_on() {
        let mut stderr =
            b"nymeria cli-token: bad \x1b[31mred\x1b[0m \x1b]0;title\x07thing ".to_vec();
        stderr.extend(std::iter::repeat_n(b'x', 1000));
        let outcome = classify(Some(4), b"", &stderr);
        let (_, reason) = kind(&outcome);
        assert!(reason.starts_with("bad red thing xxx"), "{reason}");
        assert_eq!(reason.chars().count(), REASON_LIMIT);
    }

    #[test]
    fn the_command_comes_from_the_environment_or_is_nymeria() {
        let config = PathBuf::from("/home/u/.nymeria/cli.json");
        let mut ambient = Ambient::default();
        let flags = Flags {
            root: Some("/srv/install".into()),
            ..Flags::default()
        };
        let plain = LocalSignIn::from_settings(&flags, &ambient, config.clone());
        assert_eq!(plain.command, "nymeria");
        assert_eq!(
            plain.root.as_deref(),
            Some(std::path::Path::new("/srv/install"))
        );
        assert_eq!(plain.cli_config, config);

        ambient
            .env
            .insert(COMMAND_VAR.to_owned(), "  /opt/tools/nymeria ".to_owned());
        assert_eq!(
            LocalSignIn::from_settings(&Flags::default(), &ambient, config.clone()).command,
            "/opt/tools/nymeria"
        );
        ambient.env.insert(COMMAND_VAR.to_owned(), "   ".to_owned());
        assert_eq!(
            LocalSignIn::from_settings(&Flags::default(), &ambient, config).command,
            "nymeria"
        );
    }

    #[test]
    fn the_command_is_pointed_at_the_install_this_launch_read() {
        let config = PathBuf::from("/home/u/.nymeria/cli.json");
        let root_of = |ambient: &Ambient| {
            LocalSignIn::from_settings(&Flags::default(), ambient, config.clone()).root
        };
        // The root from the environment, whether or not the directory is
        // there yet.
        let mut ambient = Ambient::default();
        ambient.env.insert(
            "NYMERIA_PROJECT_ROOT".to_owned(),
            "/srv/from-the-environment".to_owned(),
        );
        assert_eq!(
            root_of(&ambient),
            Some(PathBuf::from("/srv/from-the-environment"))
        );
        // The default root only when it exists: otherwise the command finds
        // its install its own way.
        let home = crate::test_dir::TestDir::new("signin-home");
        let ambient = Ambient {
            home: Some(home.to_path_buf()),
            ..Ambient::default()
        };
        assert_eq!(root_of(&ambient), None);
        std::fs::create_dir_all(home.join(".nymeria")).expect("create the default root");
        assert_eq!(root_of(&ambient), Some(home.join(".nymeria")));
    }
}
