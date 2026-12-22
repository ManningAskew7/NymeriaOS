//! The pager `/transcript` hands the terminal to (deviation D100).
//!
//! Which pager: `$PAGER`, a command line run by the shell with the file as
//! one argument it never parses, through `exec` so the pager itself is the
//! process this client waits for (and can ask to end); the program it
//! names must be there, or the session says so instead of a shell. Else
//! `less` from `PATH`. Either way `less` keeps to its own screen whatever
//! `LESS` says (`-+X`, against the common `-FRX`), shows even a transcript
//! that fits on one screen (`-+F`), and has colors (`-R`, or `LESS=R` for
//! `$PAGER`); options written in `$PAGER` itself still win. No pager: the
//! session says how to scroll instead.

use std::borrow::Cow;
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::mpsc::{Receiver, RecvTimeoutError};
use std::time::Duration;

use super::handoff::Ran;
use crate::files::io_reason;

/// The file the transcript is written to.
pub const FILE: &str = "transcript.txt";

/// What the session says when there is no pager.
pub const NO_PAGER: &str = "No pager to show the transcript in: set $PAGER, or install less. \
                            What this session printed is in the terminal's scrollback above \
                            (Shift+Page Up in most terminals, copy mode in tmux).";

/// How often a running pager is checked on: how soon its end is noticed.
const CHECK_EVERY: Duration = Duration::from_millis(50);

#[cfg(windows)]
const LESS: &str = "less.exe";
#[cfg(not(windows))]
const LESS: &str = "less";

/// The pager to run.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Pager {
    /// `$PAGER`, a command line.
    Configured(String),
    /// `less`, found here.
    Less(PathBuf),
}

impl Pager {
    /// How a message names it.
    fn name(&self) -> String {
        match self {
            Self::Configured(line) => line.clone(),
            Self::Less(path) => path.display().to_string(),
        }
    }
}

/// What the session asks of a running pager.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Ask {
    /// To put the terminal back and end (`SIGTERM`).
    End,
    /// To end now (`SIGKILL`).
    Kill,
}

/// The pager from the environment (`var` looks a variable up). `Err` is
/// what the session says instead.
pub fn choose(var: impl Fn(&str) -> Option<String>) -> Result<Pager, String> {
    let path = var("PATH");
    if let Some(line) = var("PAGER")
        .map(|line| line.trim().to_owned())
        .filter(|line| !line.is_empty())
    {
        let program = line.split_whitespace().next().unwrap_or_default();
        return if found(program, path.as_deref()) {
            Ok(Pager::Configured(line))
        } else {
            Err(format!("The pager `{line}` in $PAGER was not found."))
        };
    }
    path.and_then(|path| {
        std::env::split_paths(&path)
            .map(|directory| directory.join(LESS))
            .find(|candidate| executable(candidate))
    })
    .map(Pager::Less)
    .ok_or_else(|| NO_PAGER.to_owned())
}

/// Whether the shell would find `program` (the first word of `$PAGER`):
/// one with a separator as a file, another on `path`. A word the shell
/// would read first (quoted, a variable, an assignment) is its to find.
fn found(program: &str, path: Option<&str>) -> bool {
    if cfg!(not(unix)) || program.contains(['\'', '"', '\\', '$', '`', '=']) {
        return true;
    }
    if program.contains('/') {
        return executable(Path::new(program));
    }
    path.is_none_or(|path| {
        std::env::split_paths(path).any(|directory| executable(&directory.join(program)))
    })
}

/// Whether `path` is a file this process may run.
pub(super) fn executable(path: &Path) -> bool {
    let Ok(metadata) = std::fs::metadata(path) else {
        return false;
    };
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt as _;
        metadata.is_file() && metadata.permissions().mode() & 0o111 != 0
    }
    #[cfg(not(unix))]
    {
        metadata.is_file()
    }
}

/// Runs the pager on `file` until it ends; it has the terminal meanwhile.
/// What `asks` says is done to it while it runs, and only then: a pager
/// already waited for is never signalled (its process id may be another
/// process's by then).
pub fn run(pager: &Pager, file: &Path, asks: &Receiver<Ask>) -> Ran {
    let mut child = match command(pager, file).spawn() {
        Ok(child) => child,
        Err(error) => {
            return Ran::failed(format!(
                "Could not run the pager `{}`: {}.",
                pager.name(),
                io_reason(&error)
            ));
        }
    };
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Ok(status),
            Ok(None) => {}
            Err(error) => break Err(error),
        }
        match asks.recv_timeout(CHECK_EVERY) {
            Ok(Ask::End) => end(&child),
            Ok(Ask::Kill) => {
                let _ = child.kill();
            }
            Err(RecvTimeoutError::Timeout) => {}
            // Nobody to ask anything any more: wait for it.
            Err(RecvTimeoutError::Disconnected) => break child.wait(),
        }
    };
    match status {
        Ok(status) => Ran::ended(status, |ending| {
            format!("The pager `{}` {ending}.", pager.name())
        }),
        Err(error) => Ran::failed(format!(
            "Lost track of the pager `{}`: {}.",
            pager.name(),
            io_reason(&error)
        )),
    }
}

/// Asks the pager to end (`SIGTERM`), so that it puts the terminal back
/// itself (its own screen, its modes). Not waited for yet, so its process
/// id is still its own.
fn end(child: &Child) {
    #[cfg(unix)]
    {
        let pid = rustix::process::Pid::from_child(child);
        let _ = rustix::process::kill_process(pid, rustix::process::Signal::TERM);
    }
    #[cfg(not(unix))]
    let _ = child;
}

fn command(pager: &Pager, file: &Path) -> Command {
    match pager {
        Pager::Less(path) => {
            let mut command = Command::new(path);
            command.args(["-R", "-+X", "-+F"]).arg(file);
            command
        }
        Pager::Configured(line) => {
            let mut command = configured(&own_screen(line), file);
            // `less` named in `$PAGER` shows the colors too, unless the user
            // set its options.
            if std::env::var_os("LESS").is_none() {
                command.env("LESS", "R");
            }
            command
        }
    }
}

/// `$PAGER` with `-+X -+F` after a `less` it names, as the bare `less` gets
/// them: before the line's own options, so those still win over them, and
/// after `LESS`'s, which they override.
fn own_screen(line: &str) -> Cow<'_, str> {
    let program = line.split_whitespace().next().unwrap_or_default();
    let name = Path::new(program)
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or_default();
    if name == "less" || name.eq_ignore_ascii_case("less.exe") {
        Cow::Owned(format!("{program} -+X -+F{}", &line[program.len()..]))
    } else {
        Cow::Borrowed(line)
    }
}

#[cfg(unix)]
fn configured(line: &str, file: &Path) -> Command {
    let mut command = Command::new("sh");
    command
        .arg("-c")
        .arg(format!("exec {line} \"$1\""))
        .arg("sh")
        .arg(file);
    command
}

#[cfg(windows)]
fn configured(line: &str, file: &Path) -> Command {
    use std::os::windows::process::CommandExt as _;
    // As for the editor: `cmd /C` takes the rest of the line as written.
    let mut command = Command::new("cmd");
    command
        .arg("/C")
        .raw_arg(format!("\"{line} \"{}\"\"", file.display()));
    command
}

#[cfg(not(any(unix, windows)))]
fn configured(line: &str, file: &Path) -> Command {
    let mut command = Command::new(line);
    command.arg(file);
    command
}

#[cfg(all(test, unix))]
mod tests {
    use std::sync::mpsc::{self, Sender};
    use std::time::{Duration, Instant};

    use super::*;
    use crate::test_dir::TestDir;

    /// Longer than any of these pagers runs when it works.
    const DEADLINE: Duration = Duration::from_secs(10);

    fn env(pairs: &[(&'static str, String)]) -> impl Fn(&str) -> Option<String> {
        move |name: &str| {
            pairs
                .iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| value.clone())
        }
    }

    fn script(path: &Path, body: &str) {
        nym_testkit::script::executable(path, &format!("#!/bin/sh\n{body}\n"));
    }

    /// Runs the pager on its own thread. The sender asks it things; the
    /// receiver gets how it ended.
    fn start(pager: Pager, file: PathBuf) -> (Sender<Ask>, mpsc::Receiver<Ran>) {
        let (asks, asked) = mpsc::channel();
        let (done, ended) = mpsc::channel();
        std::thread::spawn(move || {
            let ran = run(&pager, &file, &asked);
            let _ = done.send(ran);
        });
        (asks, ended)
    }

    /// How it ended, or a failure (never a hang) when it did not end in
    /// time: it is then ended so the test run goes on.
    fn ended(asks: &Sender<Ask>, ended: &mpsc::Receiver<Ran>) -> Ran {
        ended.recv_timeout(DEADLINE).unwrap_or_else(|_| {
            let _ = asks.send(Ask::Kill);
            panic!("the pager did not end in time")
        })
    }

    /// Waits for `file`: a stand-in makes it once a signal would find it
    /// ready for one.
    fn made(file: &Path) {
        let asked = Instant::now();
        while !file.exists() {
            assert!(asked.elapsed() < DEADLINE, "the pager never got going");
            std::thread::sleep(Duration::from_millis(5));
        }
    }

    fn run_to_end(pager: Pager, file: PathBuf) -> Ran {
        let (asks, done) = start(pager, file);
        ended(&asks, &done)
    }

    #[test]
    fn pager_wins_then_less_on_the_path_then_none() {
        let empty = TestDir::new("pager-none");
        let with_less = TestDir::new("pager-less");
        script(&with_less.join("less"), "exit 0");
        script(&with_less.join("most"), "exit 0");
        let not_executable = TestDir::new("pager-plain");
        std::fs::write(not_executable.join("less"), "").expect("write");
        let path = std::env::join_paths([&*empty, &*not_executable, &*with_less])
            .expect("a PATH")
            .into_string()
            .expect("UTF-8");

        assert_eq!(
            choose(env(&[
                ("PAGER", " most -s ".into()),
                ("PATH", path.clone())
            ])),
            Ok(Pager::Configured("most -s".into()))
        );
        assert_eq!(
            choose(env(&[("PAGER", "  ".into()), ("PATH", path.clone())])),
            Ok(Pager::Less(with_less.join("less"))),
            "a blank PAGER is no setting, and a file that cannot run is not less"
        );
        let nowhere = empty.to_str().expect("UTF-8").to_owned();
        assert_eq!(choose(env(&[("PATH", nowhere)])), Err(NO_PAGER.to_owned()));
        assert_eq!(choose(env(&[])), Err(NO_PAGER.to_owned()));
    }

    #[test]
    fn a_pager_that_is_not_there_is_said_before_any_shell_runs() {
        // The shell's own "not found" would land on screen.
        let bin = TestDir::new("pager-found");
        script(&bin.join("most"), "exit 0");
        let path = bin.to_str().expect("UTF-8").to_owned();
        let chosen =
            |pager: &str| choose(env(&[("PAGER", pager.to_owned()), ("PATH", path.clone())]));
        assert_eq!(
            chosen("no-such-pager -R"),
            Err("The pager `no-such-pager -R` in $PAGER was not found.".to_owned())
        );
        assert_eq!(
            chosen("/nowhere/most"),
            Err("The pager `/nowhere/most` in $PAGER was not found.".to_owned())
        );
        let full = format!("{} -s", bin.join("most").display());
        assert_eq!(chosen(&full), Ok(Pager::Configured(full.clone())));
        // What the shell reads first is the shell's to find.
        for line in ["LESS=R most", "'most' -s", "$HOME/most"] {
            assert_eq!(
                chosen(line),
                Ok(Pager::Configured(line.to_owned())),
                "{line}"
            );
        }
    }

    #[test]
    fn less_gets_its_own_screen_and_colors_and_the_file() {
        let directory = TestDir::new("pager-args");
        let less = directory.join("less");
        let seen = directory.join("seen");
        script(
            &less,
            &format!("printf '%s\\n' \"$@\" > '{}'", seen.display()),
        );
        let file = directory.join("the transcript.txt");
        let ran = run_to_end(Pager::Less(less), file.clone());
        assert_eq!(
            ran,
            Ran {
                result: Ok(()),
                abandoned: false
            }
        );
        assert_eq!(
            std::fs::read_to_string(&seen).expect("the arguments"),
            format!("-R\n-+X\n-+F\n{}\n", file.display())
        );
    }

    #[test]
    fn less_in_pager_keeps_its_own_screen_whatever_less_says_but_not_over_its_own_options() {
        // `LESS=-FRX` is common; `PAGER=less` must not copy the
        // transcript into scrollback, or show nothing for a short one.
        let directory = TestDir::new("pager-less-configured");
        let less = directory.join("less");
        let seen = directory.join("seen");
        script(
            &less,
            &format!("printf '%s\\n' \"$@\" > '{}'", seen.display()),
        );
        let file = directory.join("t.txt");
        let line = format!("{} -S", less.display());
        run_to_end(Pager::Configured(line), file.clone());
        assert_eq!(
            std::fs::read_to_string(&seen).expect("the arguments"),
            format!("-+X\n-+F\n-S\n{}\n", file.display())
        );
        assert_eq!(own_screen("most -s"), "most -s");
        assert_eq!(own_screen("/usr/bin/lesser"), "/usr/bin/lesser");
        assert_eq!(own_screen("less"), "less -+X -+F");
    }

    #[test]
    fn a_configured_pager_gets_the_file_as_one_argument_and_its_failure_is_said() {
        let directory = TestDir::new("pager-configured");
        let seen = directory.join("seen");
        let file = directory.join("it's \"a\" $(file).txt");
        let pager = Pager::Configured(format!(
            "sh -c 'printf \"%s|%s\" \"$1\" \"$LESS\" > {}' pager",
            seen.display()
        ));
        assert_eq!(run_to_end(pager, file.clone()).result, Ok(()));
        let expected_less = std::env::var("LESS").unwrap_or_else(|_| "R".to_owned());
        assert_eq!(
            std::fs::read_to_string(&seen).expect("what it saw"),
            format!("{}|{expected_less}", file.display())
        );

        let error = run_to_end(Pager::Configured("false".into()), file)
            .result
            .expect_err("failed");
        assert!(error.contains("`false` ended with"), "{error}");
    }

    #[test]
    fn the_pager_is_the_process_waited_for_and_ends_when_asked() {
        // `exec` makes the shell become the pager: the pid is the pager's.
        let directory = TestDir::new("pager-end");
        let (ready, marker) = (directory.join("ready"), directory.join("ended"));
        let pager = Pager::Configured(format!(
            "sh -c 'trap \"echo TERM > {}; exit 0\" TERM; echo > {}; \
             while :; do sleep 0.05; done'",
            marker.display(),
            ready.display()
        ));
        let (asks, done) = start(pager, directory.join("file"));
        made(&ready);
        asks.send(Ask::End).expect("asked");
        let ran = ended(&asks, &done);
        assert_eq!(
            ran,
            Ran {
                result: Ok(()),
                abandoned: false
            },
            "on its own terms"
        );
        assert_eq!(
            std::fs::read_to_string(&marker).expect("the trap ran"),
            "TERM\n"
        );
    }

    #[test]
    fn a_pager_that_ignores_the_ask_to_end_is_ended() {
        // It is then known to have left the terminal as it was.
        let directory = TestDir::new("pager-kill");
        let ready = directory.join("ready");
        let pager = Pager::Configured(format!(
            "sh -c 'trap \"\" TERM; echo > {}; while :; do sleep 0.05; done'",
            ready.display()
        ));
        let (asks, done) = start(pager, directory.join("file"));
        made(&ready);
        asks.send(Ask::End).expect("asked");
        assert!(
            done.recv_timeout(Duration::from_millis(500)).is_err(),
            "it ignored the ask"
        );
        asks.send(Ask::Kill).expect("killed");
        let ran = ended(&asks, &done);
        assert!(ran.abandoned && ran.result.is_err(), "{ran:?}");
    }
}
