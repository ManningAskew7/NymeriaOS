//! `/copy`'s native route (D27): a clipboard program of this machine, fed
//! the text on its standard input. The model decides when it is used
//! (`model/inspect.rs`); this finds the program and runs it, off the loop.
//!
//! The program is the first found on PATH among those that can reach this
//! machine's clipboard from here, run directly (never through a shell),
//! with its output dropped (`xclip`, `xsel` and `wl-copy` leave a process
//! behind that keeps the selection, which must not hold a pipe of ours
//! open) and only the environment it needs: no token of this client's
//! reaches it. One bounded wait covers finding and running it, and the
//! program is reaped either way.

use std::ffi::OsString;
use std::path::PathBuf;
use std::process::Stdio;
use std::time::Duration;

use nym_term::caps::{Platform, switch};
use tokio::io::AsyncWriteExt as _;
use tokio::process::Command;
use tokio::time::{Instant, timeout_at};

use super::pager::executable;

/// How long the program may take, from looking it up to its exit.
pub const COPY_WAIT: Duration = Duration::from_secs(3);

/// The variables a clipboard program is given, when set (the Python
/// client's allow-list, `subprocess_env.py`, with what each platform's
/// program needs): where programs are, the home, the locale and temporary
/// files; the X and Wayland displays and their credentials; on macOS the
/// text encoding `pbcopy` reads with; on Windows what any program needs to
/// start.
const PASSED: &[&str] = &[
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "DISPLAY",
    "XAUTHORITY",
    "WAYLAND_DISPLAY",
    "XDG_RUNTIME_DIR",
    "__CF_USER_TEXT_ENCODING",
    "SystemRoot",
    "windir",
    "ComSpec",
    "PATHEXT",
    "SYSTEMDRIVE",
    "HOMEDRIVE",
    "HOMEPATH",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "TEMP",
    "TMP",
];

/// A clipboard program and how it is asked to take the text.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Tool {
    pub program: &'static str,
    args: &'static [&'static str],
    /// `clip.exe` takes UTF-16 marked by a byte order mark; with UTF-8 it
    /// would read the console's code page.
    utf16: bool,
}

const WL_COPY: Tool = Tool {
    program: "wl-copy",
    args: &[],
    utf16: false,
};
const XCLIP: Tool = Tool {
    program: "xclip",
    args: &["-selection", "clipboard"],
    utf16: false,
};
const XSEL: Tool = Tool {
    program: "xsel",
    args: &["--clipboard", "--input"],
    utf16: false,
};
const PBCOPY: Tool = Tool {
    program: "pbcopy",
    args: &[],
    utf16: false,
};
/// Written blind: type-checked, never run (D140).
const CLIP: Tool = Tool {
    program: "clip.exe",
    args: &[],
    utf16: true,
};

/// When a clipboard program goes before the terminal.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Order {
    /// Where the terminal is not known to take clipboard writes.
    #[default]
    Unsure,
    /// `NYM_CLIPBOARD=native`: whatever the terminal takes.
    Program,
    /// Never, for the reason given.
    Terminal(&'static str),
}

/// What the environment says of the native route.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Native {
    /// The programs that can reach this machine's clipboard, in the order
    /// they are tried: Wayland's, then X's, where a display names them.
    pub tools: Vec<Tool>,
    pub order: Order,
}

impl Native {
    /// `env` looks a variable up; set but empty counts as unset.
    pub fn detect(platform: Platform, env: impl Fn(&str) -> Option<String>) -> Self {
        let set = |name: &str| env(name).is_some_and(|value| !value.is_empty());
        let tools = match platform {
            Platform::Windows => vec![CLIP],
            Platform::Mac => vec![PBCOPY],
            Platform::Unix => {
                let mut tools = Vec::new();
                if set("WAYLAND_DISPLAY") {
                    tools.push(WL_COPY);
                }
                if set("DISPLAY") {
                    tools.extend([XCLIP, XSEL]);
                }
                tools
            }
        };
        let order = match switch(&env, "NYM_CLIPBOARD").as_deref() {
            Some("native") => Order::Program,
            Some("terminal") => Order::Terminal("NYM_CLIPBOARD=terminal"),
            // A screen session keeps the environment it was started with,
            // and may be attached from another machine since.
            _ if set("STY") => Order::Terminal(
                "GNU screen may be attached from another machine (NYM_CLIPBOARD=native allows one)",
            ),
            _ => Order::Unsure,
        };
        Self { tools, order }
    }
}

/// The programs' names, for an answer: `wl-copy, xclip or xsel`.
pub fn names(tools: &[Tool]) -> String {
    let names: Vec<&str> = tools.iter().map(|tool| tool.program).collect();
    match names.split_last() {
        None => String::new(),
        Some((last, [])) => (*last).to_owned(),
        Some((last, rest)) => format!("{} or {last}", rest.join(", ")),
    }
}

/// The environment a clipboard program is given: the [`PASSED`] variables
/// `get` finds.
pub fn environment(get: impl Fn(&str) -> Option<OsString>) -> Vec<(&'static str, OsString)> {
    PASSED
        .iter()
        .filter_map(|name| get(name).map(|value| (*name, value)))
        .collect()
}

/// What became of a copy through a program.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Copied {
    /// The program took the text and ended well.
    Done(&'static str),
    /// None of the programs is on PATH.
    NoTool,
    /// The program could not be run, failed, or did not end in time.
    Failed {
        program: &'static str,
        reason: String,
    },
}

/// Copies `text` with the first of `tools` found on the PATH of `env` (the
/// whole environment the program gets, [`environment`]), waiting at most
/// `wait` for both.
pub async fn copy(
    tools: Vec<Tool>,
    text: String,
    env: Vec<(&'static str, OsString)>,
    wait: Duration,
) -> Copied {
    let deadline = Instant::now() + wait;
    let path = env
        .iter()
        .find(|(name, _)| *name == "PATH")
        .map(|(_, value)| value.clone());
    let lookup = tokio::task::spawn_blocking(move || find(&tools, path));
    let found = match timeout_at(deadline, lookup).await {
        Ok(Ok(found)) => found,
        // The disk did not answer, or the lookup panicked: as good as none.
        Ok(Err(_)) | Err(_) => None,
    };
    let Some((tool, program)) = found else {
        return Copied::NoTool;
    };
    let failed = |reason: String| Copied::Failed {
        program: tool.program,
        reason,
    };
    let spawned = Command::new(&program)
        .args(tool.args)
        .env_clear()
        .envs(env)
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .kill_on_drop(true)
        .spawn();
    let mut child = match spawned {
        Ok(child) => child,
        Err(error) => return failed(format!("it could not be started ({error})")),
    };
    let bytes = encoded(&text, tool.utf16);
    let mut stdin = child.stdin.take();
    let ran = timeout_at(deadline, async {
        if let Some(stdin) = stdin.as_mut() {
            // A program that stopped reading says why through its status.
            let _ = stdin.write_all(&bytes).await;
        }
        // Its end of the text.
        drop(stdin);
        child.wait().await
    })
    .await;
    match ran {
        Ok(Ok(status)) if status.success() => Copied::Done(tool.program),
        Ok(Ok(status)) => failed(match status.code() {
            Some(code) => format!("it ended with status {code}"),
            None => "it was ended by a signal".to_owned(),
        }),
        Ok(Err(error)) => failed(format!("it could not be waited for ({error})")),
        Err(_) => {
            // Ended and reaped, so no process is left behind.
            let _ = child.kill().await;
            failed("it did not finish in time".to_owned())
        }
    }
}

/// The first of `tools` on `path`, with where it is.
fn find(tools: &[Tool], path: Option<OsString>) -> Option<(Tool, PathBuf)> {
    let path = path?;
    tools.iter().find_map(|tool| {
        std::env::split_paths(&path)
            .map(|directory| directory.join(tool.program))
            .find(|candidate| executable(candidate))
            .map(|found| (*tool, found))
    })
}

/// The text as the program reads it.
fn encoded(text: &str, utf16: bool) -> Vec<u8> {
    if utf16 {
        std::iter::once(0xFEFF)
            .chain(text.encode_utf16())
            .flat_map(u16::to_le_bytes)
            .collect()
    } else {
        text.as_bytes().to_vec()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[cfg(unix)]
    use crate::test_dir::TestDir;

    fn native(platform: Platform, vars: &[(&str, &str)]) -> Native {
        Native::detect(platform, |name| {
            vars.iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| (*value).to_owned())
        })
    }

    fn programs(native: &Native) -> Vec<&'static str> {
        native.tools.iter().map(|tool| tool.program).collect()
    }

    #[test]
    fn the_programs_follow_the_platform_and_the_displays_named() {
        let both = [("WAYLAND_DISPLAY", "wayland-0"), ("DISPLAY", ":0")];
        assert_eq!(
            programs(&native(Platform::Unix, &both)),
            ["wl-copy", "xclip", "xsel"]
        );
        assert_eq!(
            programs(&native(Platform::Unix, &[("DISPLAY", ":1")])),
            ["xclip", "xsel"]
        );
        assert!(
            programs(&native(Platform::Unix, &[("DISPLAY", "")])).is_empty(),
            "no display, no clipboard to reach"
        );
        assert_eq!(programs(&native(Platform::Mac, &[])), ["pbcopy"]);
        assert_eq!(programs(&native(Platform::Windows, &[])), ["clip.exe"]);
        assert_eq!(
            names(&native(Platform::Unix, &both).tools),
            "wl-copy, xclip or xsel"
        );
        assert_eq!(names(&[PBCOPY]), "pbcopy");
    }

    #[test]
    fn the_setting_and_gnu_screen_decide_when_a_program_goes_first() {
        let order = |vars: &[(&str, &str)]| native(Platform::Unix, vars).order;
        assert_eq!(order(&[]), Order::Unsure);
        assert_eq!(order(&[("NYM_CLIPBOARD", "osc52")]), Order::Unsure);
        for native in ["native", "Native", " NATIVE "] {
            assert_eq!(order(&[("NYM_CLIPBOARD", native)]), Order::Program);
        }
        assert_eq!(order(&[("NYM_CLIPBOARD", "natives")]), Order::Unsure);
        assert_eq!(
            order(&[("NYM_CLIPBOARD", "Terminal")]),
            Order::Terminal("NYM_CLIPBOARD=terminal")
        );
        for platform in [Platform::Unix, Platform::Mac, Platform::Windows] {
            assert_eq!(
                native(platform, &[("NYM_CLIPBOARD", "terminal")]).order,
                Order::Terminal("NYM_CLIPBOARD=terminal"),
                "{platform:?}"
            );
        }
        let screen = [("STY", "1234.pts-0.host"), ("DISPLAY", ":0")];
        assert!(matches!(order(&screen), Order::Terminal(why) if why.starts_with("GNU screen")));
        assert_eq!(order(&[("STY", "")]), Order::Unsure, "set but empty");
        let asked = [("STY", "1234.pts-0.host"), ("NYM_CLIPBOARD", "native")];
        assert_eq!(order(&asked), Order::Program, "the user's word wins");
    }

    #[test]
    fn a_program_gets_only_the_variables_it_needs() {
        let vars = [
            ("PATH", "/bin"),
            ("DISPLAY", ":7"),
            ("XAUTHORITY", "/home/u/.Xauthority"),
            ("WAYLAND_DISPLAY", "wayland-1"),
            ("XDG_RUNTIME_DIR", "/run/user/1000"),
            ("HOME", "/home/u"),
            ("LANG", "en_AU.UTF-8"),
            ("SystemRoot", "C:\\Windows"),
            ("NYMERIA_CLI_API_KEY", "secret"),
            ("NYMERIA_SERVICE_TOKEN", "secret"),
            ("SSH_AUTH_SOCK", "/tmp/agent"),
            ("EDITOR", "vi"),
        ];
        let passed = environment(|name| {
            vars.iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| OsString::from(value))
        });
        let names: Vec<&str> = passed.iter().map(|(name, _)| *name).collect();
        assert_eq!(
            names,
            [
                "PATH",
                "HOME",
                "LANG",
                "DISPLAY",
                "XAUTHORITY",
                "WAYLAND_DISPLAY",
                "XDG_RUNTIME_DIR",
                "SystemRoot"
            ]
        );
        assert_eq!(passed[3], ("DISPLAY", OsString::from(":7")));
    }

    #[test]
    fn clip_exe_reads_utf16_after_a_byte_order_mark() {
        assert_eq!(encoded("aé", true), [0xFF, 0xFE, b'a', 0, 0xE9, 0]);
        assert_eq!(encoded("aé", false), "aé".as_bytes());
    }

    /// A stand-in program named `name` in `dir`, running `body` with
    /// `/bin/sh`.
    #[cfg(unix)]
    fn stand_in(dir: &std::path::Path, name: &str, body: &str) {
        nym_testkit::script::executable(&dir.join(name), &format!("#!/bin/sh\n{body}\n"));
    }

    /// Long enough for a program that ends, on a machine busy with
    /// everything else the tests start: only a hang takes all of it.
    #[cfg(unix)]
    const PATIENCE: Duration = Duration::from_secs(20);

    /// An environment whose PATH is `dir` alone.
    #[cfg(unix)]
    fn on_path(dir: &std::path::Path) -> Vec<(&'static str, OsString)> {
        vec![("PATH", dir.as_os_str().to_owned())]
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn the_first_program_on_path_takes_the_text_on_its_input() {
        let dir = TestDir::new("clipboard-first");
        let out = dir.join("copied");
        // xclip is not there: xsel, the next, is used.
        stand_in(&dir, "xsel", &format!("/bin/cat > '{}'", out.display()));
        let copied = copy(
            vec![XCLIP, XSEL],
            "héllo\nworld".to_owned(),
            on_path(&dir),
            PATIENCE,
        )
        .await;
        assert_eq!(copied, Copied::Done("xsel"));
        assert_eq!(std::fs::read_to_string(&out).expect("read"), "héllo\nworld");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn clip_exe_is_fed_utf16_after_a_byte_order_mark() {
        let dir = TestDir::new("clipboard-clip-exe");
        let out = dir.join("copied");
        stand_in(&dir, "clip.exe", &format!("/bin/cat > '{}'", out.display()));
        let copied = copy(vec![CLIP], "aé".to_owned(), on_path(&dir), PATIENCE).await;
        assert_eq!(copied, Copied::Done("clip.exe"));
        assert_eq!(
            std::fs::read(&out).expect("read"),
            [0xFF, 0xFE, b'a', 0, 0xE9, 0]
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn the_program_runs_with_the_environment_it_is_given_and_nothing_else() {
        let dir = TestDir::new("clipboard-env");
        let out = dir.join("env");
        stand_in(
            &dir,
            "xclip",
            &format!("/bin/cat > /dev/null; /usr/bin/env > '{}'", out.display()),
        );
        let mut env = on_path(&dir);
        env.push(("DISPLAY", OsString::from(":7")));
        let copied = copy(vec![XCLIP], "x".to_owned(), env, PATIENCE).await;
        assert_eq!(copied, Copied::Done("xclip"));
        let recorded = std::fs::read_to_string(&out).expect("read");
        let names: Vec<&str> = recorded
            .lines()
            .filter_map(|line| line.split_once('=').map(|(name, _)| name))
            .collect();
        assert!(recorded.contains("DISPLAY=:7\n"), "{recorded}");
        // The shell running the stand-in adds its own few.
        let shell = ["PWD", "SHLVL", "_", "OLDPWD"];
        assert!(
            names
                .iter()
                .all(|name| PASSED.contains(name) || shell.contains(name)),
            "only what it was given: {names:?}"
        );
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn what_the_program_writes_goes_nowhere_and_cannot_stall_it() {
        let dir = TestDir::new("clipboard-output");
        let out = dir.join("copied");
        let fds = dir.join("fds");
        // Far more than a pipe holds, on both outputs.
        stand_in(
            &dir,
            "xclip",
            &format!(
                "out=$(/usr/bin/readlink /proc/$$/fd/1); err=$(/usr/bin/readlink /proc/$$/fd/2)\n\
                 printf '%s\\n%s\\n' \"$out\" \"$err\" > '{fds}'\n\
                 /usr/bin/head -c 200000 /dev/zero\n\
                 /usr/bin/head -c 200000 /dev/zero >&2\n\
                 /bin/cat > '{out}'",
                fds = fds.display(),
                out = out.display(),
            ),
        );
        let copied = copy(vec![XCLIP], "kept".to_owned(), on_path(&dir), PATIENCE).await;
        assert_eq!(copied, Copied::Done("xclip"));
        assert_eq!(std::fs::read_to_string(&out).expect("read"), "kept");
        if cfg!(target_os = "linux") {
            assert_eq!(
                std::fs::read_to_string(&fds).expect("read"),
                "/dev/null\n/dev/null\n",
                "never the terminal"
            );
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_missing_failing_or_hanging_program_is_said_so() {
        let dir = TestDir::new("clipboard-fail");
        let env = || on_path(&dir);
        assert_eq!(
            copy(vec![XCLIP], "x".to_owned(), env(), PATIENCE).await,
            Copied::NoTool
        );
        assert_eq!(
            copy(vec![XCLIP], "x".to_owned(), Vec::new(), PATIENCE).await,
            Copied::NoTool,
            "no PATH at all"
        );
        stand_in(&dir, "xclip", "/bin/cat > /dev/null; exit 3");
        assert_eq!(
            copy(vec![XCLIP], "x".to_owned(), env(), PATIENCE).await,
            Copied::Failed {
                program: "xclip",
                reason: "it ended with status 3".to_owned()
            }
        );
        // Reads nothing and never ends: the wait is bounded, the program
        // ended.
        let pid = dir.join("pid");
        stand_in(
            &dir,
            "xsel",
            &format!("echo $$ > '{}'; exec /bin/sleep 30", pid.display()),
        );
        let started = std::time::Instant::now();
        let copied = copy(
            vec![XSEL],
            "x".repeat(200_000),
            env(),
            Duration::from_secs(1),
        )
        .await;
        assert_eq!(
            copied,
            Copied::Failed {
                program: "xsel",
                reason: "it did not finish in time".to_owned()
            }
        );
        assert!(started.elapsed() < Duration::from_secs(10));
        // No pid written: on a loaded machine it was ended before it got
        // that far, which is ended all the same.
        if cfg!(target_os = "linux")
            && let Ok(pid) = std::fs::read_to_string(&pid)
            && !pid.trim().is_empty()
        {
            let alive = std::path::Path::new("/proc").join(pid.trim()).exists();
            assert!(!alive, "the program was killed and reaped");
        }
    }
}
