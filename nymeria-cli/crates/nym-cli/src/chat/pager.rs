//! The pager `/transcript` hands the terminal to (deviation D100).
//!
//! Which pager: `$PAGER`, a command line run by the shell with the file as
//! one argument it never parses, through `exec` so the pager itself is the
//! process this client waits for (and can ask to end); else `less` from
//! `PATH`, on its own screen whatever `LESS` says (`-+X`), shown even when
//! the transcript fits on one screen (`-+F`), with colors (`-R`); else none,
//! and the session says how to scroll instead. Either way the pager draws
//! where the terminal keeps it apart from scrollback, unless a configured
//! pager is set to do otherwise.

use std::io;
use std::path::{Path, PathBuf};
use std::process::{Child, Command};

/// The file the transcript is written to.
pub const FILE: &str = "transcript.txt";

/// What the session says when there is no pager.
pub const NO_PAGER: &str = "No pager to show the transcript in: set $PAGER, or install less. \
                            What this session printed is in the terminal's scrollback above \
                            (Shift+Page Up in most terminals, copy mode in tmux).";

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

/// The pager from the environment (`var` looks a variable up), if any.
pub fn choose(var: impl Fn(&str) -> Option<String>) -> Option<Pager> {
    if let Some(line) = var("PAGER")
        .map(|line| line.trim().to_owned())
        .filter(|line| !line.is_empty())
    {
        return Some(Pager::Configured(line));
    }
    let path = var("PATH")?;
    std::env::split_paths(&path)
        .map(|directory| directory.join(LESS))
        .find(|candidate| executable(candidate))
        .map(Pager::Less)
}

fn executable(path: &Path) -> bool {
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

/// Starts the pager on `file`; it has the terminal until it ends.
pub fn spawn(pager: &Pager, file: &Path) -> Result<Child, String> {
    command(pager, file)
        .spawn()
        .map_err(|error| format!("could not run `{}` ({error})", pager.name()))
}

/// Waits for the pager. `Err` is a sentence for the user.
pub fn wait(mut child: Child, pager: &Pager) -> Result<(), String> {
    let status = child
        .wait()
        .map_err(|error| format!("lost `{}` ({error})", pager.name()))?;
    if status.success() {
        Ok(())
    } else {
        Err(format!("The pager `{}` ended with {status}.", pager.name()))
    }
}

fn command(pager: &Pager, file: &Path) -> Command {
    match pager {
        Pager::Less(path) => {
            let mut command = Command::new(path);
            command.args(["-R", "-+X", "-+F"]).arg(file);
            command
        }
        Pager::Configured(line) => {
            let mut command = configured(line, file);
            // `less` named in `$PAGER` shows the colors too, unless the user
            // set its options.
            if std::env::var_os("LESS").is_none() {
                command.env("LESS", "R");
            }
            command
        }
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

/// Asks the pager to end (SIGTERM), so that it puts the terminal back
/// itself (its own screen, its modes) before the session leaves.
pub fn end(pid: u32) -> io::Result<()> {
    if cfg!(unix) {
        Command::new("sh")
            .args(["-c", "kill -TERM \"$1\"", "sh", &pid.to_string()])
            .status()
            .map(drop)
    } else {
        Ok(())
    }
}

#[cfg(all(test, unix))]
mod tests {
    use std::os::unix::fs::PermissionsExt as _;

    use super::*;

    fn env(pairs: &[(&'static str, String)]) -> impl Fn(&str) -> Option<String> {
        move |name: &str| {
            pairs
                .iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| value.clone())
        }
    }

    fn directory(name: &str) -> PathBuf {
        let directory =
            std::env::temp_dir().join(format!("nym-pager-test-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&directory);
        std::fs::create_dir_all(&directory).expect("a directory");
        directory
    }

    fn script(path: &Path, body: &str) {
        std::fs::write(path, format!("#!/bin/sh\n{body}\n")).expect("write");
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).expect("chmod");
    }

    #[test]
    fn pager_wins_then_less_on_the_path_then_none() {
        let empty = directory("none");
        let with_less = directory("less");
        script(&with_less.join("less"), "exit 0");
        let not_executable = directory("plain");
        std::fs::write(not_executable.join("less"), "").expect("write");
        let path = std::env::join_paths([&empty, &not_executable, &with_less])
            .expect("a PATH")
            .into_string()
            .expect("UTF-8");

        assert_eq!(
            choose(env(&[
                ("PAGER", " most -s ".into()),
                ("PATH", path.clone())
            ])),
            Some(Pager::Configured("most -s".into()))
        );
        assert_eq!(
            choose(env(&[("PAGER", "  ".into()), ("PATH", path)])),
            Some(Pager::Less(with_less.join("less"))),
            "a blank PAGER is no setting, and a file that cannot run is not less"
        );
        let nowhere = empty.to_str().expect("UTF-8").to_owned();
        assert_eq!(choose(env(&[("PATH", nowhere)])), None);
        assert_eq!(choose(env(&[])), None);
        for directory in [empty, with_less, not_executable] {
            let _ = std::fs::remove_dir_all(directory);
        }
    }

    #[test]
    fn less_gets_its_own_screen_and_colors_and_the_file() {
        let directory = directory("args");
        let less = directory.join("less");
        let seen = directory.join("seen");
        script(
            &less,
            &format!("printf '%s\\n' \"$@\" > '{}'", seen.display()),
        );
        let file = directory.join("the transcript.txt");
        let child = spawn(&Pager::Less(less.clone()), &file).expect("ran");
        wait(child, &Pager::Less(less)).expect("ended well");
        assert_eq!(
            std::fs::read_to_string(&seen).expect("the arguments"),
            format!("-R\n-+X\n-+F\n{}\n", file.display())
        );
        let _ = std::fs::remove_dir_all(directory);
    }

    #[test]
    fn a_configured_pager_gets_the_file_as_one_argument_and_its_failure_is_said() {
        let directory = directory("configured");
        let seen = directory.join("seen");
        let file = directory.join("it's \"a\" $(file).txt");
        let pager = Pager::Configured(format!(
            "sh -c 'printf \"%s|%s\" \"$1\" \"$LESS\" > {}' pager",
            seen.display()
        ));
        let child = spawn(&pager, &file).expect("ran");
        wait(child, &pager).expect("ended well");
        let expected_less = std::env::var("LESS").unwrap_or_else(|_| "R".to_owned());
        assert_eq!(
            std::fs::read_to_string(&seen).expect("what it saw"),
            format!("{}|{expected_less}", file.display())
        );

        let failing = Pager::Configured("false".into());
        let error = wait(spawn(&failing, &file).expect("ran"), &failing).expect_err("failed");
        assert!(error.contains("`false` ended with"), "{error}");
        let _ = std::fs::remove_dir_all(directory);
    }

    #[test]
    fn the_pager_is_the_process_waited_for_and_ends_when_asked() {
        // `exec` makes the shell become the pager: the pid is the pager's.
        let directory = directory("end");
        let marker = directory.join("ended");
        let pager = Pager::Configured(format!(
            "sh -c 'trap \"echo TERM > {}; exit 0\" TERM; while :; do sleep 0.05; done'",
            marker.display()
        ));
        let child = spawn(&pager, &directory.join("file")).expect("ran");
        let pid = child.id();
        std::thread::sleep(std::time::Duration::from_millis(200));
        end(pid).expect("asked");
        wait(child, &pager).expect("ended on its own terms");
        assert_eq!(
            std::fs::read_to_string(&marker).expect("the trap ran"),
            "TERM\n"
        );
        let _ = std::fs::remove_dir_all(directory);
    }
}
