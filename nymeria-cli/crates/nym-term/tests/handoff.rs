//! The terminal handed to another program and taken back, on a real pseudo
//! terminal. The test starts itself a second time there: that copy is the
//! client.

#![cfg(unix)]

use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use nym_term::engine::Frame;
use nym_term::io::Terminal;
use nym_term::modes::Modes;
use nym_testkit::pty::PtySession;

const WAIT: Duration = Duration::from_secs(20);
/// Set for the copy that runs on the terminal: where both leave their
/// signals for each other.
const SIGNALS: &str = "NYM_TEST_HANDOFF_SIGNALS";

fn wait_for_file(path: &Path) {
    let deadline = Instant::now() + WAIT;
    while !path.exists() {
        assert!(Instant::now() < deadline, "no {}", path.display());
        std::thread::sleep(Duration::from_millis(5));
    }
}

fn frame(text: &str) -> Frame {
    Frame {
        bytes: text.as_bytes().to_vec(),
        cursor_row: 0,
    }
}

/// The client: a handoff while the terminal takes nothing.
fn client(signals: &Path) {
    let terminal = Terminal::enter(Modes::all(), |_| {}).expect("a terminal");
    terminal.set_title("the thread");
    terminal.write(frame("started\r\n"));
    wait_for_file(&signals.join("stopped"));
    // More than any pseudo terminal holds for a reader that stopped.
    terminal.write(frame(&"x".repeat(1 << 20)));
    terminal.suspend(frame(""));
    std::fs::write(signals.join("handed-out"), "").expect("signal");
    terminal.resume().expect("taken back");
    terminal.leave(frame(""));
}

#[test]
fn a_handoff_the_stuck_terminal_never_got_is_undone_once_the_terminal_is_taken_back() {
    const NAME: &str =
        "a_handoff_the_stuck_terminal_never_got_is_undone_once_the_terminal_is_taken_back";
    if let Some(signals) = std::env::var_os(SIGNALS) {
        return client(Path::new(&signals));
    }
    let signals = PathBuf::from(env!("CARGO_TARGET_TMPDIR")).join("stuck-handoff");
    let _ = std::fs::remove_dir_all(&signals);
    std::fs::create_dir_all(&signals).expect("a directory for the signals");
    let program = std::env::current_exe().expect("this test's own program");
    let mut session = PtySession::spawn(
        program.to_str().expect("a UTF-8 path"),
        &["--exact", NAME, "--nocapture"],
        &[(SIGNALS, signals.to_str().expect("a UTF-8 path"))],
        80,
        24,
    );
    session.wait_for_text("started", WAIT);
    {
        // While this is held nothing reads the terminal.
        let _stopped = session.emu();
        std::fs::write(signals.join("stopped"), "").expect("signal");
        wait_for_file(&signals.join("handed-out"));
    }
    assert!(session.wait_exit(WAIT), "the client ended well");
    let emu = session.emu();
    let count = |sequence: &[u8]| {
        emu.raw()
            .windows(sequence.len())
            .filter(|bytes| *bytes == sequence)
            .count()
    };
    assert_eq!(emu.title(), None, "the title before the client is back");
    assert_eq!(
        count(b"\x1b[>1u"),
        count(b"\x1b[<u"),
        "every push of the keyboard mode has its pop"
    );
    assert!(!emu.bracketed_paste() && emu.cursor_visible());
}
