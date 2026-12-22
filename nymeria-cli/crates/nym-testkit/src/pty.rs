//! Runs a program on a pseudo terminal and mirrors what it writes into an
//! [`Emu`], so a test can type at the real binary and assert on the screen.

use std::io::{Read as _, Write};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use portable_pty::{Child, CommandBuilder, MasterPty, PtySize, native_pty_system};

use crate::emu::Emu;

/// What a developer's shell says of its own terminal and programs. A
/// program under test does not see it, nor any variable of the client's own
/// (`NYM_*`, `NYMERIA_*`): what it does would depend on whose machine the
/// tests run on. A test passes the ones it is about.
const THE_SHELLS_OWN: [&str; 27] = [
    "ALACRITTY_WINDOW_ID",
    "API_PORT",
    "CLICOLOR_FORCE",
    "COLORTERM",
    "DISPLAY",
    "EDITOR",
    "FORCE_COLOR",
    "GHOSTTY_RESOURCES_DIR",
    "KITTY_WINDOW_ID",
    "KONSOLE_VERSION",
    "LC_ALL",
    "LC_CTYPE",
    "LESS",
    "NO_COLOR",
    "PAGER",
    "SSH_CONNECTION",
    "SSH_TTY",
    "STY",
    "TERM_PROGRAM",
    "TMUX",
    "VISUAL",
    "VTE_VERSION",
    "WAYLAND_DISPLAY",
    "WEZTERM_PANE",
    "WT_SESSION",
    "XTERM_VERSION",
    "ZELLIJ",
];

/// A program running on a pseudo terminal.
pub struct PtySession {
    master: Box<dyn MasterPty + Send>,
    writer: Box<dyn Write + Send>,
    child: Box<dyn Child + Send + Sync>,
    emu: Arc<Mutex<Emu>>,
}

fn size(columns: u16, rows: u16) -> PtySize {
    PtySize {
        rows,
        cols: columns,
        pixel_width: 0,
        pixel_height: 0,
    }
}

/// A pseudo terminal with no program on it: the end a program would have,
/// and what closes the terminal when it is dropped.
///
/// # Panics
///
/// Panics when the pseudo terminal cannot be opened.
#[cfg(unix)]
#[must_use]
pub fn open_terminal() -> (std::fs::File, Box<dyn MasterPty + Send>) {
    let pair = native_pty_system()
        .openpty(size(80, 24))
        .expect("open a pty");
    let name = pair.master.tty_name().expect("the terminal's name");
    let end = std::fs::File::open(name).expect("open the program's end");
    (end, pair.master)
}

impl PtySession {
    /// Starts `program` with `arguments` on a terminal of the given size.
    ///
    /// The environment is inherited, except that what the developer's shell
    /// says of its own terminal and of the client is removed and `TERM` and
    /// `LANG` are pinned; `environment` is applied on top.
    ///
    /// # Panics
    ///
    /// Panics when the pseudo terminal or the program cannot be started.
    #[must_use]
    pub fn spawn(
        program: &str,
        arguments: &[&str],
        environment: &[(&str, &str)],
        columns: u16,
        rows: u16,
    ) -> Self {
        let pair = native_pty_system()
            .openpty(size(columns, rows))
            .expect("open a pty");
        let mut command = CommandBuilder::new(program);
        command.args(arguments);
        for name in THE_SHELLS_OWN {
            command.env_remove(name);
        }
        for (name, _) in std::env::vars_os() {
            if name.to_str().is_some_and(|name| name.starts_with("NYM")) {
                command.env_remove(name);
            }
        }
        command.env("TERM", "xterm-256color");
        command.env("LANG", "C.UTF-8");
        for (name, value) in environment {
            command.env(name, value);
        }
        let child = pair
            .slave
            .spawn_command(command)
            .expect("spawn the program");
        drop(pair.slave);

        let emu = Arc::new(Mutex::new(Emu::new(
            usize::from(columns),
            usize::from(rows),
        )));
        let mut reader = pair
            .master
            .try_clone_reader()
            .expect("clone the pty reader");
        let mirror = Arc::clone(&emu);
        std::thread::spawn(move || {
            let mut buffer = [0u8; 8192];
            while let Ok(count) = reader.read(&mut buffer) {
                if count == 0 {
                    break;
                }
                mirror.lock().expect("emulator lock").feed(&buffer[..count]);
            }
        });
        let writer = pair.master.take_writer().expect("take the pty writer");
        Self {
            master: pair.master,
            writer,
            child,
            emu,
        }
    }

    /// Types at the program.
    ///
    /// # Panics
    ///
    /// Panics when the terminal is closed.
    pub fn send(&mut self, bytes: &[u8]) {
        self.writer.write_all(bytes).expect("write to the pty");
        self.writer.flush().expect("flush the pty");
    }

    /// The emulator mirroring the program's output.
    ///
    /// # Panics
    ///
    /// Panics when the reader thread panicked while holding the lock.
    pub fn emu(&self) -> MutexGuard<'_, Emu> {
        self.emu.lock().expect("emulator lock")
    }

    /// Resizes the terminal: the emulator first, then the program is told,
    /// which is the order a real window does it in.
    ///
    /// # Panics
    ///
    /// Panics when the pseudo terminal refuses the size.
    pub fn resize(&mut self, columns: u16, rows: u16) {
        self.emu().resize(usize::from(columns), usize::from(rows));
        self.master
            .resize(size(columns, rows))
            .expect("resize the pty");
    }

    /// Waits until `ready` holds for the screen, checking every few
    /// milliseconds.
    ///
    /// # Panics
    ///
    /// Panics with the screen content when `timeout` passes first.
    pub fn wait_for(&self, what: &str, timeout: Duration, ready: impl Fn(&Emu) -> bool) {
        let deadline = Instant::now() + timeout;
        loop {
            {
                let emu = self.emu();
                if ready(&emu) {
                    return;
                }
                assert!(
                    Instant::now() < deadline,
                    "timed out waiting for {what}; screen:\n{}",
                    emu.screen_text().join("\n")
                );
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    /// Waits until `text` is somewhere in scrollback or on screen.
    ///
    /// # Panics
    ///
    /// Panics with the screen content when `timeout` passes first.
    pub fn wait_for_text(&self, text: &str, timeout: Duration) {
        self.wait_for(text, timeout, |emu| emu.count(text) > 0);
    }

    /// Sends a signal by name (`TERM`, `HUP`, `KILL`) to the processes the
    /// program started. When the program is a shell running the binary under
    /// test, this reaches the binary and leaves the shell alive to report.
    ///
    /// # Panics
    ///
    /// Panics when the program has no process id or no child was signalled.
    pub fn signal_children(&self, name: &str) {
        let pid = self
            .child
            .process_id()
            .expect("the program has a process id");
        let status = std::process::Command::new("pkill")
            .args([format!("-{name}"), "-P".to_string(), pid.to_string()])
            .status()
            .expect("run pkill");
        assert!(status.success(), "pkill -{name} -P {pid} signalled nothing");
    }

    /// Waits for the program to exit and returns whether it reported success.
    ///
    /// # Panics
    ///
    /// Panics when the program is still running after `timeout`.
    pub fn wait_exit(&mut self, timeout: Duration) -> bool {
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(status) = self.child.try_wait().expect("poll the program") {
                // Let the reader thread drain what the program wrote last.
                std::thread::sleep(Duration::from_millis(100));
                return status.success();
            }
            assert!(
                Instant::now() < deadline,
                "the program did not exit; screen:\n{}",
                self.emu().screen_text().join("\n")
            );
            std::thread::sleep(Duration::from_millis(10));
        }
    }
}

impl Drop for PtySession {
    fn drop(&mut self) {
        // A test that failed half way must not leave the program running.
        let _ = self.child.kill();
    }
}
