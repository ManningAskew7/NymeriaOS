//! The real binary on a pseudo terminal.
//!
//! These drive `nym demo`, a scripted session without a backend, through the
//! same event loop, writer and engine the client uses, and assert on what a
//! user would see, scroll back to and copy.

#![cfg(unix)]

use std::time::Duration;

use nym_testkit::emu::{outside_autowrap_off, trailing_space_before_break};
use nym_testkit::pty::PtySession;

const NYM: &str = env!("CARGO_BIN_EXE_nym");
const WAIT: Duration = Duration::from_secs(20);
/// The window title the shell has before the demo starts.
const SHELL_TITLE: &str = "the shell";
const CODE_LINE: &str = "    let greeting = format!(\"{}, {}! This line is deliberately far longer \
than any reasonable terminal width so that it has to wrap.\", \"Hello\", \"world\");";

/// Starts the demo under a shell that first names the window and prints a
/// line of its own, the way a client is started from a prompt with earlier
/// output above it.
fn start(tick_ms: &str, resize: &str, columns: u16, rows: u16) -> PtySession {
    let session = start_with(
        &[("NYM_DEMO_TICK_MS", tick_ms), ("NYM_DEMO_RESIZE", resize)],
        columns,
        rows,
    );
    session.wait_for_text("ready", WAIT);
    session
}

fn start_with(environment: &[(&str, &str)], columns: u16, rows: u16) -> PtySession {
    let script = format!(
        "printf '\\033]0;{SHELL_TITLE}\\007before the client\\n'; {NYM} demo; echo \"exit=$?\"; stty \
         -a"
    );
    PtySession::spawn("/bin/sh", &["-c", &script], environment, columns, rows)
}

/// The demo named the window while it ran, and the shell's title is back.
fn assert_title_put_back(session: &PtySession) {
    let emu = session.emu();
    let titles = emu.titles();
    assert!(
        titles.contains(&Some("nym demo".to_owned())),
        "the demo named the window: {titles:?}"
    );
    assert_eq!(emu.title().as_deref(), Some(SHELL_TITLE), "{titles:?}");
}

fn count(session: &PtySession, needle: &str) -> usize {
    session.emu().count(needle)
}

#[test]
fn typing_is_never_blocked_while_a_reply_streams() {
    let mut session = start("15", "smart", 70, 20);
    session.send(b"first message\r");
    session.wait_for_text("streaming", WAIT);
    session.send(b"typed meanwhile");
    // The typed text shows up in the composer while the turn is still
    // streaming, not after it.
    session.wait_for("typed text during the stream", WAIT, |emu| {
        let screen = emu.screen_text();
        screen.iter().any(|row| row.contains("› typed meanwhile"))
            && screen.iter().any(|row| row.contains("streaming"))
    });
    session.wait_for_text("turn 1 done", WAIT);
    assert_eq!(
        count(&session, "› typed meanwhile"),
        1,
        "nothing typed was lost or doubled"
    );
}

#[test]
fn a_finished_turn_is_in_scrollback_once_and_copies_cleanly() {
    let mut session = start("1", "smart", 60, 12);
    session.send(b"hello\r");
    session.wait_for_text("turn 1 done", WAIT);
    session.wait_for_text("ready", WAIT);

    let emu = session.emu();
    let copied = emu.copy_text();
    assert!(
        copied.starts_with("before the client\n"),
        "earlier shell output is kept"
    );
    assert!(
        copied.contains(&format!("\n{CODE_LINE}\n")),
        "the wrapped code line copies as the exact line; copied:\n{copied}"
    );
    for once in [
        "› hello",
        "turn 1 done",
        "That is the whole reply.",
        "ready",
        "╭",
        "╰──",
    ] {
        assert_eq!(
            emu.count(once),
            1,
            "{once:?} appears once across scrollback and screen"
        );
    }
    assert!(
        emu.history_len() > 0,
        "the reply is taller than the screen, so it scrolled back"
    );
    assert!(!emu.alt_screen(), "the alternate screen is never entered");
    assert!(!emu.mouse_reporting(), "the mouse is never captured");
    assert!(
        emu.replies().is_empty(),
        "the terminal is never asked a question"
    );

    // Start at the client's first frame: the shell's own output and the
    // fresh-line probe before it are not committed rows.
    let raw = emu.raw();
    let first_frame = raw
        .windows(8)
        .position(|window| window == b"\x1b[?2026h")
        .expect("the client wrote a frame");
    let committed = outside_autowrap_off(&raw[first_frame..]);
    assert_eq!(
        trailing_space_before_break(&committed),
        None,
        "no committed row ends in a space"
    );
}

#[test]
fn leaving_restores_the_terminal_and_leaves_no_footer() {
    let mut session = start("1", "smart", 60, 12);
    session.send(b"hello\r");
    session.wait_for_text("turn 1 done", WAIT);
    session.wait_for_text("ready", WAIT);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    session.wait_for_text("icanon", WAIT);

    let emu = session.emu();
    let text = emu.all_text();
    assert_eq!(emu.count("ready"), 0, "the status bar is gone");
    assert_eq!(emu.count("╭"), 0, "the composer is gone");
    let hint = text
        .iter()
        .position(|row| row == "Resume with: nym demo")
        .expect("the resume hint");
    assert_eq!(
        text[hint + 1],
        "exit=0",
        "the hint is the last thing the client printed"
    );
    assert!(text[hint - 1].is_empty() && text[hint - 2].contains("turn 1 done"));
    assert!(emu.cursor_visible() && emu.autowrap() && !emu.bracketed_paste());
    // The shell's `stty -a` after the client: line editing and echo are back.
    let stty = text[hint + 2..].join(" ");
    assert!(
        stty.contains(" icanon") && !stty.contains("-icanon"),
        "{stty}"
    );
    assert!(
        stty.contains(" echo ") && !stty.contains("-echo "),
        "{stty}"
    );
    drop(emu);
    assert_title_put_back(&session);
}

#[test]
fn the_demo_checks_the_terminal_as_the_session_does() {
    // The Linux console prints title sequences as text: none is written.
    let mut session = start_with(&[("TERM", "linux")], 70, 20);
    session.wait_for_text("ready", WAIT);
    session.send(b"\x04");
    session.wait_for_text("exit=0", WAIT);
    {
        let emu = session.emu();
        assert_eq!(
            emu.titles(),
            vec![Some(SHELL_TITLE.to_owned())],
            "only the shell's own"
        );
        let raw = String::from_utf8_lossy(emu.raw());
        assert!(!raw.contains("\x1b[22;0t") && !raw.contains("\x1b[23;0t"));
    }
    // One that takes no sequences at all is refused before anything is drawn.
    let session = start_with(&[("TERM", "dumb")], 70, 20);
    session.wait_for_text("exit=2", WAIT);
    let emu = session.emu();
    let said = emu.copy_text();
    assert!(said.contains("TERM is dumb"), "{said}");
    assert_eq!(emu.count("engine demo"), 0, "{said}");
}

#[test]
fn a_terminate_signal_mid_stream_restores_the_terminal() {
    let mut session = start("15", "smart", 60, 12);
    session.send(b"hello\r");
    session.wait_for_text("streaming", WAIT);
    // The shell is the pty's direct child; the client is the shell's child.
    session.signal_children("TERM");
    session.wait_for_text("exit=143", WAIT);
    session.wait_for_text("icanon", WAIT);
    let emu = session.emu();
    assert_eq!(emu.count("streaming"), 0, "the footer is erased");
    assert!(emu.cursor_visible() && emu.autowrap() && !emu.bracketed_paste());
    let stty = emu.all_text().join(" ");
    assert!(stty.contains(" icanon") && !stty.contains("-icanon"));
    drop(emu);
    assert_title_put_back(&session);
}

#[test]
fn a_panic_restores_the_terminal_before_the_report_is_printed() {
    let mut session = start("1", "smart", 70, 14);
    session.send(b"/panic\r");
    session.wait_for_text("exit=101", WAIT);
    session.wait_for_text("icanon", WAIT);
    let emu = session.emu();
    assert!(
        emu.count("demo panic requested") >= 1,
        "the panic message is readable"
    );
    assert_eq!(emu.count("ready"), 0, "the footer is erased");
    assert_eq!(emu.count("╭"), 0);
    assert!(emu.cursor_visible() && emu.autowrap() && !emu.bracketed_paste());
    let stty = emu.all_text().join(" ");
    assert!(stty.contains(" icanon") && !stty.contains("-icanon"));
    drop(emu);
    assert_title_put_back(&session);
}

#[test]
fn widening_during_a_stream_loses_and_doubles_nothing() {
    let mut session = start("4", "keep", 50, 14);
    session.send(b"hello\r");
    session.wait_for_text("streaming", WAIT);
    // A storm of resize events, as a dragged window edge produces.
    for (columns, rows) in [(54, 14), (61, 16), (70, 16), (70, 20), (84, 18), (90, 22)] {
        session.resize(columns, rows);
        std::thread::sleep(Duration::from_millis(35));
    }
    session.wait_for_text("turn 1 done", WAIT);
    session.wait_for_text("ready", WAIT);
    let emu = session.emu();
    let copied = emu.copy_text();
    assert!(
        copied.starts_with("before the client\n"),
        "no replay ran, so earlier output stays"
    );
    assert!(
        copied.contains(&format!("\n{CODE_LINE}\n")),
        "copied:\n{copied}"
    );
    for once in [
        "› hello",
        "That is the whole reply.",
        "turn 1 done",
        "ready",
        "╭",
        "╰──",
    ] {
        assert_eq!(emu.count(once), 1, "{once:?}; copied:\n{copied}");
    }
    assert_eq!(
        emu.count("streaming"),
        0,
        "no stale status row is left in scrollback"
    );
}

#[test]
fn narrowing_reprints_the_transcript_at_the_new_width() {
    let mut session = start("1", "smart", 80, 16);
    session.send(b"hello\r");
    session.wait_for_text("turn 1 done", WAIT);
    session.wait_for_text("ready", WAIT);
    session.resize(40, 16);
    // The emulator re-wraps on its own the moment it is resized, so the
    // screen alone cannot tell whether the client has reacted. The replay is
    // one frame that clears the screen; wait for that frame to be complete.
    session.wait_for("the replay frame", WAIT, |emu| {
        let raw = emu.raw();
        let cleared = raw.windows(4).rposition(|window| window == b"\x1b[2J");
        cleared.is_some() && raw.ends_with(b"\x1b[?2026l")
    });
    let emu = session.emu();
    let copied = emu.copy_text();
    assert!(
        !copied.contains("before the client"),
        "a replay clears scrollback, by design"
    );
    assert!(
        copied.contains(&format!("\n{CODE_LINE}\n")),
        "copied:\n{copied}"
    );
    for once in [
        "› hello",
        "That is the whole reply.",
        "turn 1 done",
        "ready",
        "╭",
        "╰──",
    ] {
        assert_eq!(emu.count(once), 1, "{once:?}; copied:\n{copied}");
    }
    assert!(
        emu.all_text().iter().all(|row| row.chars().count() <= 40),
        "everything was reprinted to fit the new width"
    );
}

#[test]
fn a_paste_with_line_breaks_is_one_edit_and_submits_nothing() {
    let mut session = start("1", "smart", 70, 14);
    session.send(b"\x1b[200~line one\nline two\n\x1b[201~");
    session.wait_for_text("› line one line two", WAIT);
    let emu = session.emu();
    assert_eq!(emu.count("turn 1"), 0, "nothing was submitted");
    assert_eq!(emu.count("streaming"), 0);
}

#[test]
fn a_panic_on_a_worker_thread_ends_the_client_with_the_terminal_restored() {
    // Without this, the terminal would be handed back while the client kept
    // running: keys echoed over the footer, pastes submitted line by line.
    let mut session = start("1", "smart", 70, 14);
    session.send(b"/threadpanic\r");
    session.wait_for_text("exit=101", WAIT);
    session.wait_for_text("icanon", WAIT);
    let emu = session.emu();
    assert!(
        emu.count("demo worker panic requested") >= 1,
        "the panic message is readable"
    );
    assert_eq!(emu.count("ready"), 0, "the footer is erased");
    assert_eq!(emu.count("╭"), 0);
    assert!(emu.cursor_visible() && emu.autowrap() && !emu.bracketed_paste());
    let stty = emu.all_text().join(" ");
    assert!(stty.contains(" icanon") && !stty.contains("-icanon"));
    drop(emu);
    assert_title_put_back(&session);
}

#[test]
fn an_interrupt_signal_ends_the_client_like_a_terminate_signal() {
    let mut session = start("15", "smart", 60, 12);
    session.send(b"hello\r");
    session.wait_for_text("streaming", WAIT);
    session.signal_children("INT");
    session.wait_for_text("exit=130", WAIT);
    session.wait_for_text("icanon", WAIT);
    let emu = session.emu();
    assert_eq!(emu.count("streaming"), 0, "the footer is erased");
    assert!(emu.cursor_visible() && emu.autowrap() && !emu.bracketed_paste());
}

#[test]
fn narrowing_under_the_keep_policy_loses_no_committed_text() {
    let mut session = start("4", "keep", 80, 16);
    session.send(b"hello\r");
    session.wait_for_text("streaming", WAIT);
    // Narrow in steps while the reply streams: frames are in flight, so the
    // client cannot trust its picture of the screen.
    for columns in [72, 61, 50, 44] {
        session.resize(columns, 16);
        std::thread::sleep(Duration::from_millis(60));
    }
    session.wait_for_text("turn 1 done", WAIT);
    session.wait_for_text("ready", WAIT);
    let emu = session.emu();
    let copied = emu.copy_text();
    assert!(
        copied.starts_with("before the client\n"),
        "no replay ran, so earlier output stays"
    );
    let unwrapped = copied.split_whitespace().collect::<Vec<_>>().join(" ");
    // Committed text may not be lost or doubled. Stale rows of the live
    // region may be left behind, and a paragraph is shown there while it
    // streams: a piece of it can stand twice, its last line only once.
    for once in [
        "› hello",
        "terminal wrapped it:",
        "deliberately far longer",
        "turn 1 done",
    ] {
        assert_eq!(
            unwrapped.matches(once).count(),
            1,
            "{once:?}; copied:\n{copied}"
        );
    }
    for kept in ["A code block follows.", "That is the whole reply."] {
        assert!(emu.count(kept) >= 1, "{kept:?}; copied:\n{copied}");
    }
}

#[test]
fn a_redraw_asked_for_while_a_frame_is_in_flight_still_happens() {
    let mut session = start("1", "smart", 70, 14);
    session.send(b"hello\r");
    session.wait_for_text("turn 1 done", WAIT);
    session.wait_for_text("ready", WAIT);
    // Ctrl+L directly behind a key that makes a frame.
    session.send(b"x\x0c");
    session.wait_for("the replay frame", WAIT, |emu| {
        let raw = emu.raw();
        raw.windows(4).any(|window| window == b"\x1b[2J") && raw.ends_with(b"\x1b[?2026l")
    });
    let emu = session.emu();
    assert_eq!(emu.count("turn 1 done"), 1);
    assert_eq!(
        emu.count("› x"),
        1,
        "the typed character survived the redraw"
    );
}
