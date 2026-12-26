//! The status bar's `script:` segments, run (deviation D128): each command
//! of the layout through the platform's shell, at once when the layout
//! changes and then every few seconds, off the loop. A command reads the
//! session's snapshot on its standard input and the first line it prints is
//! its segment (the rule is `nym_core::script`); the screen only
//! reads the lines kept here, so a slow command never holds a frame or a
//! key. Its error output is dropped and it inherits the environment, as in
//! the Python client (`script_segments.py`).
//!
//! On Unix a command runs in a process group of its own, so what it starts
//! goes with it: the group is killed when a run takes too long, when the
//! session ends ([`Scripts`] dropped), and when the process ends without
//! that: by a panic on any thread (the hook [`Scripts::start`] installs) or
//! by a signal the session does not hear ([`kill_live`]). A command that fails, takes too long
//! or prints nothing keeps the last line it gave; one that never gave one
//! shows nothing.

use std::process::{ExitStatus, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard, Once, PoisonError, TryLockError};
use std::time::Duration;

use nym_core::script::{OUTPUT_BYTES, segment_text};
use nym_render::status::StatusBarLayout;
use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _};
use tokio::process::{Child, Command};
use tokio::sync::{mpsc, watch};
use tokio::task::JoinHandle;

/// How often the commands run, and how long one run may take.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Timing {
    pub refresh: Duration,
    pub timeout: Duration,
}

/// The Python client's: every 5 seconds, 4 at most a run.
impl Default for Timing {
    fn default() -> Self {
        Self {
            refresh: Duration::from_secs(5),
            timeout: Duration::from_secs(4),
        }
    }
}

/// What a command shows: `(command, line)`.
type Line = (String, String);

/// The runner, as the loop holds it. Dropping it ends every command it ran.
pub struct Scripts {
    /// Tells this runner's process groups from another one's.
    id: u64,
    /// The layout's commands, as the runner was last told them.
    commands: Vec<String>,
    told: watch::Sender<Vec<String>>,
    snapshot: watch::Sender<String>,
    lines: mpsc::UnboundedReceiver<Line>,
    task: JoinHandle<()>,
}

impl Scripts {
    /// Starts the runner on the current runtime, with no command yet.
    pub fn start(timing: Timing) -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        kill_on_panic();
        let id = NEXT.fetch_add(1, Ordering::Relaxed);
        let (told, commands) = watch::channel(Vec::new());
        let (snapshot, input) = watch::channel("{}".to_owned());
        let (sender, lines) = mpsc::unbounded_channel();
        let task = tokio::spawn(run(id, commands, input, sender, timing));
        Self {
            id,
            commands: Vec::new(),
            told,
            snapshot,
            lines,
            task,
        }
    }

    /// Keeps up with `layout`: a command it adds runs at once, and what a
    /// command it dropped showed goes from `shown`. Give the runner a
    /// [`Self::snapshot`] before the loop waits again.
    pub fn follow(&mut self, layout: &StatusBarLayout, shown: &mut Vec<Line>) {
        let wanted = layout.script_commands();
        if self
            .commands
            .iter()
            .map(String::as_str)
            .eq(wanted.iter().copied())
        {
            return;
        }
        shown.retain(|(command, _)| wanted.contains(&command.as_str()));
        self.commands = wanted.into_iter().map(str::to_owned).collect();
        self.told.send_replace(self.commands.clone());
    }

    /// What the next runs read on their standard input; `build` is called
    /// only while there are commands.
    pub fn snapshot(&mut self, build: impl FnOnce() -> String) {
        if !self.commands.is_empty() {
            self.snapshot.send_replace(build());
        }
    }

    /// The next line a command gave.
    pub async fn next(&mut self) -> Option<Line> {
        self.lines.recv().await
    }

    /// Keeps `line` in `shown`; whether what is shown changed. The line of a
    /// command the layout dropped meanwhile is not kept.
    pub fn keep(&self, shown: &mut Vec<Line>, (command, line): Line) -> bool {
        if !self.commands.contains(&command) {
            return false;
        }
        match shown.iter_mut().find(|(kept, _)| *kept == command) {
            Some((_, old)) if *old == line => false,
            Some((_, old)) => {
                *old = line;
                true
            }
            None => {
                shown.push((command, line));
                true
            }
        }
    }
}

impl Drop for Scripts {
    /// At once: not whenever the runtime gets round to dropping the
    /// stopped task (and with it the running command's [`Group`]).
    fn drop(&mut self) {
        self.task.abort();
        kill_listed(&mut live(), Some(self.id));
    }
}

/// Runs the commands it is told, one after another, again after the
/// refresh or as soon as they change; ends with the loop's handle.
async fn run(
    owner: u64,
    mut commands: watch::Receiver<Vec<String>>,
    snapshot: watch::Receiver<String>,
    lines: mpsc::UnboundedSender<Line>,
    timing: Timing,
) {
    loop {
        let sweep = commands.borrow_and_update().clone();
        for command in &sweep {
            // The layout changed while an earlier command ran.
            if !commands.borrow().contains(command) {
                continue;
            }
            let input = snapshot.borrow().clone();
            if let Some(line) = run_once(owner, command, input.as_bytes(), timing.timeout).await
                && lines.send((command.clone(), line)).is_err()
            {
                return;
            }
        }
        tokio::select! {
            changed = commands.changed() => if changed.is_err() {
                return;
            },
            () = tokio::time::sleep(timing.refresh), if !sweep.is_empty() => {}
        }
    }
}

/// One run: the line to show, or `None` to keep the last one.
async fn run_once(owner: u64, command: &str, input: &[u8], timeout: Duration) -> Option<String> {
    let mut child = shell(command)?
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let group = Group::enter(owner, child.id()?);
    match tokio::time::timeout(timeout, communicate(&mut child, input)).await {
        Ok(Ok((output, status))) => {
            group.waited();
            if status.success() {
                segment_text(&output)
            } else {
                None
            }
        }
        // Too long, or lost: dropped here, `group` kills the command and what
        // it started (Unix), `child` the command (Windows, `kill_on_drop`);
        // the runtime reaps it.
        _ => None,
    }
}

/// Writes the snapshot, reads to the first line break (or the bound, or the
/// end), and waits for the command to end. Its output stays open until then,
/// so one that prints more after its first line is not cut short.
async fn communicate(child: &mut Child, input: &[u8]) -> std::io::Result<(Vec<u8>, ExitStatus)> {
    if let Some(mut stdin) = child.stdin.take() {
        // One that never reads it, or has ended: fine.
        let _ = stdin.write_all(input).await;
    }
    let mut output = Vec::new();
    let mut stdout = child.stdout.take();
    if let Some(stdout) = &mut stdout {
        let mut chunk = [0; 4096];
        loop {
            let read = stdout.read(&mut chunk).await?;
            output.extend_from_slice(&chunk[..read]);
            if read == 0 || chunk[..read].contains(&b'\n') || output.len() >= OUTPUT_BYTES {
                break;
            }
        }
    }
    let status = child.wait().await?;
    drop(stdout);
    Ok((output, status))
}

/// The platform's shell running `command`; `None` when it cannot run here.
#[cfg(unix)]
fn shell(command: &str) -> Option<Command> {
    let mut shell = Command::new("/bin/sh");
    shell.arg("-c").arg(command).process_group(0);
    Some(shell)
}

/// `cmd /C` with no window. It stops at the first line break, so a command
/// of several lines shows nothing (Python runs one from a batch file, D128).
#[cfg(windows)]
fn shell(command: &str) -> Option<Command> {
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let body = command.trim();
    if body.contains(['\r', '\n']) {
        return None;
    }
    let mut shell = Command::new("cmd");
    shell
        .arg("/C")
        .raw_arg(format!("\"{body}\""))
        .creation_flags(CREATE_NO_WINDOW)
        .kill_on_drop(true);
    Some(shell)
}

/// The process groups of the commands running now, each with its runner. A
/// panic ends the process without running destructors (the terminal's hook
/// exits), so the hook [`kill_on_panic`] installs kills these.
static LIVE: Mutex<Vec<(u64, u32)>> = Mutex::new(Vec::new());

fn live() -> MutexGuard<'static, Vec<(u64, u32)>> {
    LIVE.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Has a panic on any thread kill every command running, before the hooks
/// installed earlier run (the terminal's restores it and ends the process).
fn kill_on_panic() {
    static INSTALL: Once = Once::new();
    INSTALL.call_once(|| {
        let earlier = std::panic::take_hook();
        std::panic::set_hook(Box::new(move |info| {
            kill_live();
            earlier(info);
        }));
    });
}

/// Kills every command running, for a process about to end without its
/// destructors. Never waits: a panic while the list is held must not hang.
pub fn kill_live() {
    match LIVE.try_lock() {
        Ok(mut listed) => kill_listed(&mut listed, None),
        Err(TryLockError::Poisoned(poisoned)) => kill_listed(&mut poisoned.into_inner(), None),
        Err(TryLockError::WouldBlock) => {}
    }
}

/// Kills the groups of runner `owner` (of every runner for `None`) and
/// forgets them.
fn kill_listed(listed: &mut Vec<(u64, u32)>, owner: Option<u64>) {
    listed.retain(|&(runner, id)| {
        let ends = owner.is_none_or(|owner| owner == runner);
        if ends {
            kill_group(id);
        }
        !ends
    });
}

/// A running command's group, listed until it is waited for. Dropped while
/// listed, it is killed.
struct Group(Option<(u64, u32)>);

impl Group {
    fn enter(owner: u64, id: u32) -> Self {
        live().push((owner, id));
        Self(Some((owner, id)))
    }

    /// The command was waited for: its id may be another process's from now
    /// on, so it is never signalled.
    fn waited(mut self) {
        if let Some(entry) = self.0.take() {
            live().retain(|listed| *listed != entry);
        }
    }
}

impl Drop for Group {
    fn drop(&mut self) {
        let Some(entry) = self.0.take() else {
            return;
        };
        let mut listed = live();
        // Not listed: the runner's end killed it already.
        if let Some(at) = listed.iter().position(|listed| *listed == entry) {
            listed.swap_remove(at);
            kill_group(entry.1);
        }
    }
}

#[cfg(unix)]
fn kill_group(id: u32) {
    use rustix::process::{Pid, Signal, kill_process_group};
    if let Some(pid) = i32::try_from(id).ok().and_then(Pid::from_raw) {
        let _ = kill_process_group(pid, Signal::KILL);
    }
}

/// Windows ends a command let go of (`kill_on_drop`), not what the command
/// started, and nothing after a panic (D128).
#[cfg(not(unix))]
fn kill_group(_: u32) {}

#[cfg(all(test, unix))]
mod tests {
    use std::path::Path;
    use std::time::Instant;

    use nym_render::status::SegmentRef;
    use rustix::process::{Pid, test_kill_process};
    use tokio::sync::mpsc::error::TryRecvError;

    use super::*;
    use crate::test_dir::TestDir;

    /// Longer than anything here takes when it works.
    const WAIT: Duration = Duration::from_secs(20);
    /// A refresh no test waits for: a run that comes sooner was asked for.
    const NEVER: Duration = Duration::from_secs(600);

    /// A layout whose under bar runs `commands`.
    fn layout(commands: &[&str]) -> StatusBarLayout {
        StatusBarLayout {
            under: commands
                .iter()
                .map(|command| SegmentRef::Script((*command).to_owned()))
                .collect(),
            ..StatusBarLayout::default()
        }
    }

    /// A command running `body` with `$D` the test's directory.
    fn script(dir: &Path, name: &str, body: &str) -> String {
        let path = dir.join(name);
        std::fs::write(&path, format!("D=\"$1\"\n{body}\n")).expect("the script");
        format!("sh '{}' '{}'", path.display(), dir.display())
    }

    fn start(refresh: Duration, timeout: Duration) -> Scripts {
        Scripts::start(Timing { refresh, timeout })
    }

    /// Checks `ready` every few milliseconds, for [`WAIT`] at most.
    async fn until(what: &str, ready: impl Fn() -> bool) {
        let deadline = Instant::now() + WAIT;
        while !ready() {
            assert!(Instant::now() < deadline, "timed out waiting for {what}");
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }

    /// Waits for every one of `ids` to be gone, without letting a runtime
    /// run meanwhile.
    fn gone(what: &str, ids: &[i32]) {
        let deadline = Instant::now() + WAIT;
        while ids.iter().any(|pid| alive(*pid)) {
            assert!(Instant::now() < deadline, "{what}: {ids:?} still running");
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    async fn next_line(scripts: &mut Scripts) -> Line {
        tokio::time::timeout(WAIT, scripts.next())
            .await
            .expect("a line in time")
            .expect("the runner")
    }

    /// The process ids a command wrote to `file`, by line.
    fn recorded(file: &Path) -> Vec<Vec<i32>> {
        std::fs::read_to_string(file)
            .unwrap_or_default()
            .lines()
            .map(|line| {
                line.split_whitespace()
                    .filter_map(|id| id.parse().ok())
                    .collect()
            })
            .collect()
    }

    /// Whether `pid` runs: a zombie, which only waits to be reaped, does not.
    fn alive(pid: i32) -> bool {
        // `ps`, not `/proc`, which macOS does not have.
        let zombie = || {
            std::process::Command::new("ps")
                .args(["-o", "stat=", "-p", &pid.to_string()])
                .output()
                .is_ok_and(|ps| ps.stdout.trim_ascii_start().starts_with(b"Z"))
        };
        Pid::from_raw(pid).is_some_and(|pid| test_kill_process(pid).is_ok()) && !zombie()
    }

    #[test]
    fn the_commands_run_every_5_seconds_for_4_at_most() {
        assert_eq!(
            Timing::default(),
            Timing {
                refresh: Duration::from_secs(5),
                timeout: Duration::from_secs(4)
            }
        );
    }

    #[tokio::test]
    async fn a_command_reads_the_snapshot_and_its_first_line_shows_at_once() {
        // S1, S6. A line printed later does not cost the first one its run.
        let dir = TestDir::new("script-first");
        let command = script(
            &dir,
            "first.sh",
            "cat > \"$D/input\"\nprintf 'first line\\n'\nsleep 0.2\nprintf 'second line\\n'",
        );
        let mut scripts = start(NEVER, WAIT);
        let mut shown = Vec::new();
        scripts.follow(&layout(&[&command]), &mut shown);
        scripts.snapshot(|| r#"{"busy": false}"#.to_owned());
        let line = next_line(&mut scripts).await;
        assert_eq!(line, (command.clone(), "first line".to_owned()));
        assert!(scripts.keep(&mut shown, line.clone()), "shown now");
        assert!(
            !scripts.keep(&mut shown, line),
            "the same line changes nothing"
        );
        assert_eq!(shown, [(command, "first line".to_owned())]);
        assert_eq!(
            std::fs::read_to_string(dir.join("input")).expect("its input"),
            r#"{"busy": false}"#
        );
    }

    #[tokio::test]
    async fn a_new_layout_runs_its_commands_at_once_and_forgets_what_it_dropped() {
        // S1: the layout changes, its command runs without waiting for the
        // refresh; what the dropped one showed goes, also a late line of it.
        let mut scripts = start(NEVER, WAIT);
        let mut shown = Vec::new();
        scripts.follow(&layout(&["printf 'one\\n'"]), &mut shown);
        let line = next_line(&mut scripts).await;
        assert!(scripts.keep(&mut shown, line));
        scripts.follow(&layout(&["printf 'two\\n'"]), &mut shown);
        assert!(shown.is_empty(), "{shown:?}");
        let line = next_line(&mut scripts).await;
        assert_eq!(line, ("printf 'two\\n'".to_owned(), "two".to_owned()));
        assert!(scripts.keep(&mut shown, line));
        let late = ("printf 'one\\n'".to_owned(), "one".to_owned());
        assert!(!scripts.keep(&mut shown, late));
        assert_eq!(shown, [("printf 'two\\n'".to_owned(), "two".to_owned())]);
    }

    #[tokio::test]
    async fn a_command_that_hangs_is_killed_with_what_it_started_and_its_line_stays() {
        // S3: the first run shows a line; the next ones hang with a child of
        // their own, and each is killed with it once its time is up. The line
        // stays; a command that only ever hangs shows nothing.
        let dir = TestDir::new("script-hang");
        let flaky = script(
            &dir,
            "flaky.sh",
            "if [ -e \"$D/ran\" ]; then\n  sleep 30 &\n  printf '%s %s\\n' $$ $! >> \"$D/hung\"\n  \
             wait\nfi\n: > \"$D/ran\"\nprintf 'fine\\n'",
        );
        let stuck = script(
            &dir,
            "stuck.sh",
            "sleep 30 &\nprintf '%s %s\\n' $$ $! >> \"$D/stuck\"\nwait",
        );
        let mut scripts = start(Duration::from_millis(20), Duration::from_secs(1));
        let mut shown = Vec::new();
        scripts.follow(&layout(&[&flaky, &stuck]), &mut shown);
        let line = next_line(&mut scripts).await;
        assert!(scripts.keep(&mut shown, line));
        let runs = [dir.join("hung"), dir.join("stuck")];
        until("a hung run of each", || {
            runs.iter()
                .all(|file| recorded(file).first().is_some_and(|ids| ids.len() == 2))
        })
        .await;
        let first: Vec<i32> = runs
            .iter()
            .flat_map(|file| recorded(file).swap_remove(0))
            .collect();
        until("those runs gone, children too", || {
            first.iter().all(|pid| !alive(*pid))
        })
        .await;
        assert_eq!(scripts.lines.try_recv(), Err(TryRecvError::Empty));
        assert_eq!(shown, [(flaky, "fine".to_owned())]);
    }

    #[tokio::test]
    async fn a_command_that_fails_or_prints_nothing_keeps_the_last_good_line() {
        // S4.
        let dir = TestDir::new("script-fail");
        let command = script(
            &dir,
            "fails.sh",
            "if [ ! -e \"$D/one\" ]; then : > \"$D/one\"; printf 'good\\n'; exit 0; fi\n\
             if [ ! -e \"$D/two\" ]; then : > \"$D/two\"; printf 'bad\\n'; exit 3; fi\n\
             printf 'run\\n' >> \"$D/empty\"\nprintf '\\n\\n'",
        );
        let mut scripts = start(Duration::from_millis(20), WAIT);
        let mut shown = Vec::new();
        scripts.follow(&layout(&[&command]), &mut shown);
        let line = next_line(&mut scripts).await;
        assert!(scripts.keep(&mut shown, line));
        // The failed run and an empty one are over once another starts.
        let empty = dir.join("empty");
        until("two empty runs", || recorded(&empty).len() >= 2).await;
        assert_eq!(scripts.lines.try_recv(), Err(TryRecvError::Empty));
        assert_eq!(shown, [(command, "good".to_owned())]);
    }

    #[tokio::test]
    async fn a_running_command_holds_nothing_up_and_ends_with_the_runner() {
        // S3 and S5: this test shares the runner's thread, so it only gets on
        // while the command runs if neither reading it nor waiting for it
        // blocks; the runner's end kills the command and what it started at
        // once, not when the runtime next drops the stopped task.
        let dir = TestDir::new("script-slow");
        let command = script(
            &dir,
            "slow.sh",
            "sleep 30 &\nprintf '%s %s\\n' $$ $! > \"$D/slow\"\nprintf 'a line\\n'\nwait",
        );
        let mut scripts = start(NEVER, NEVER);
        scripts.follow(&layout(&[&command]), &mut Vec::new());
        let slow = dir.join("slow");
        until("the command", || {
            recorded(&slow).first().is_some_and(|ids| ids.len() == 2)
        })
        .await;
        let ids = recorded(&slow).swap_remove(0);
        assert!(ids.iter().all(|pid| alive(*pid)), "still running: {ids:?}");
        drop(scripts);
        gone("the runner's end", &ids);
    }

    /// Run alone in a child process by the test below: a panic, on the
    /// loop's thread or another one, with a command running.
    #[test]
    #[ignore = "run by a_panic_on_any_thread_kills_every_running_command"]
    fn panics_with_a_command_running() {
        let Some(dir) = std::env::var_os("NYM_SCRIPT_PANIC_DIR") else {
            return;
        };
        let dir = std::path::PathBuf::from(dir);
        // As the terminal's hook does: the process ends, nothing unwinds.
        std::panic::set_hook(Box::new(|_| std::process::exit(101)));
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("a runtime");
        runtime.block_on(async {
            let mut scripts = start(NEVER, NEVER);
            let command = script(
                &dir,
                "panic.sh",
                "sleep 30 &\nprintf '%s %s\\n' $$ $! > \"$D/ids\"\nwait",
            );
            scripts.follow(&layout(&[&command]), &mut Vec::new());
            let ids = dir.join("ids");
            until("the command", || {
                recorded(&ids).first().is_some_and(|ids| ids.len() == 2)
            })
            .await;
            if std::env::var_os("NYM_SCRIPT_PANIC_WORKER").is_some() {
                let _ = std::thread::spawn(|| panic!("a worker's panic")).join();
            }
            panic!("the loop's panic");
        });
    }

    #[test]
    fn a_panic_on_any_thread_kills_every_running_command() {
        // S5.
        for worker in [false, true] {
            let dir = TestDir::new("script-panic");
            let mut run =
                std::process::Command::new(std::env::current_exe().expect("this test binary"));
            run.args([
                "--exact",
                "chat::script_io::tests::panics_with_a_command_running",
                "--ignored",
                "--test-threads=1",
            ])
            .env("NYM_SCRIPT_PANIC_DIR", &*dir);
            if worker {
                run.env("NYM_SCRIPT_PANIC_WORKER", "1");
            }
            let ran = run.output().expect("ran");
            assert_eq!(ran.status.code(), Some(101), "worker {worker}");
            let ids = recorded(&dir.join("ids")).swap_remove(0);
            assert_eq!(ids.len(), 2, "{ids:?}");
            gone(&format!("a panic, worker {worker}"), &ids);
        }
    }
}
