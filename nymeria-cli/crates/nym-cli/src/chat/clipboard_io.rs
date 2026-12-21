//! `/copy`'s native route (D27): a clipboard program of this machine, fed
//! the text on its standard input. The model decides when it is used
//! (`model/inspect.rs`); this finds the program and runs it, off the loop.
//!
//! The program is the first found on PATH among those that can reach this
//! machine's clipboard from here, run directly (never through a shell),
//! with its output dropped: `xclip`, `xsel` and `wl-copy` leave a process
//! behind that keeps the selection, which must not hold a pipe of ours
//! open. The wait is bounded and the program is reaped either way.

use std::ffi::OsString;
use std::path::PathBuf;
use std::process::Stdio;
use std::time::Duration;

use nym_term::caps::Platform;
use tokio::io::AsyncWriteExt as _;
use tokio::process::Command;

use super::pager::executable;

/// How long the program may take, from looking it up to its exit.
pub const COPY_WAIT: Duration = Duration::from_secs(3);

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

/// What the environment says of the native route.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Native {
    /// The programs that can reach this machine's clipboard, in the order
    /// they are tried: Wayland's, then X's, where a display names them.
    pub tools: Vec<Tool>,
    /// `NYM_CLIPBOARD=native`: tried before the terminal, whatever the
    /// terminal takes.
    pub forced: bool,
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
        Self {
            tools,
            forced: env("NYM_CLIPBOARD").as_deref() == Some("native"),
        }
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

/// Copies `text` with the first of `tools` found on `path` (the PATH
/// variable's value), waiting at most `wait` for it.
pub async fn copy(
    tools: Vec<Tool>,
    text: String,
    path: Option<OsString>,
    wait: Duration,
) -> Copied {
    let lookup = tokio::task::spawn_blocking(move || find(&tools, path));
    let found = match tokio::time::timeout(wait, lookup).await {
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
    let ran = tokio::time::timeout(wait, async {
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
        assert!(native(Platform::Unix, &[("NYM_CLIPBOARD", "native")]).forced);
        assert!(!native(Platform::Unix, &[("NYM_CLIPBOARD", "osc52")]).forced);
        assert_eq!(
            names(&native(Platform::Unix, &both).tools),
            "wl-copy, xclip or xsel"
        );
        assert_eq!(names(&[PBCOPY]), "pbcopy");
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
        use std::os::unix::fs::PermissionsExt as _;
        let path = dir.join(name);
        std::fs::write(&path, format!("#!/bin/sh\n{body}\n")).expect("written");
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).expect("mode");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn the_first_program_on_path_takes_the_text_on_its_input() {
        let dir = TestDir::new("clipboard-first");
        let out = dir.join("copied");
        // xclip is not there: xsel, the next, is used.
        stand_in(&dir, "xsel", &format!("/bin/cat > '{}'", out.display()));
        let path = Some(dir.as_os_str().to_owned());
        let copied = copy(
            vec![XCLIP, XSEL],
            "héllo\nworld".to_owned(),
            path,
            COPY_WAIT,
        )
        .await;
        assert_eq!(copied, Copied::Done("xsel"));
        assert_eq!(std::fs::read_to_string(&out).expect("read"), "héllo\nworld");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_missing_failing_or_hanging_program_is_said_so() {
        let dir = TestDir::new("clipboard-fail");
        let path = || Some(dir.as_os_str().to_owned());
        assert_eq!(
            copy(vec![XCLIP], "x".to_owned(), path(), COPY_WAIT).await,
            Copied::NoTool
        );
        assert_eq!(
            copy(vec![XCLIP], "x".to_owned(), None, COPY_WAIT).await,
            Copied::NoTool,
            "no PATH at all"
        );
        stand_in(&dir, "xclip", "/bin/cat > /dev/null; exit 3");
        assert_eq!(
            copy(vec![XCLIP], "x".to_owned(), path(), COPY_WAIT).await,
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
            path(),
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
