//! Editing keys as a terminal sends them, with the real binary in a
//! pseudo-terminal: the page keys and Alt+< and Alt+> walk the history
//! (KB31, KB34), Ctrl+T, Alt+U, Alt+L and Alt+C edit the draft (KB34). What
//! each does in every state is `nym-core`'s to test; here, that the bytes
//! reach it.

#![cfg(unix)]

mod support;

use nym_testkit::backend::MockBackend;
use support::{READY, WAIT, assert_restored, fresh_home, serve, start_connected};

#[test]
fn the_history_and_word_keys_work_as_a_terminal_sends_them() {
    let test = "keys";
    let home = fresh_home(test);
    std::fs::write(
        home.join("nym_history"),
        "\"the oldest one\"\n\"the middle one\"\n\"the newest one\"\n",
    )
    .expect("write the history");
    let backend = MockBackend::start();
    let _feed = serve(&backend);
    let mut session = start_connected(test, &backend, "-r thread-1", 80, 30);
    session.wait_for_text(READY, WAIT);
    session.send(b"my draft");
    session.wait_for_text("› my draft", WAIT);

    const PAGE_UP: &[u8] = b"\x1b[5~";
    const PAGE_DOWN: &[u8] = b"\x1b[6~";
    for (what, bytes, shown) in [
        ("Page Up", PAGE_UP, "› the newest one"),
        ("Page Up again", PAGE_UP, "› the middle one"),
        ("Page Down", PAGE_DOWN, "› the newest one"),
        ("Alt+<", b"\x1b<", "› the oldest one"),
        ("Alt+>", b"\x1b>", "› my draft"),
        // With the kitty protocol: the key and its modifiers, a comma or a
        // full stop with Alt and Shift.
        ("Alt+< (kitty)", b"\x1b[44;4u", "› the oldest one"),
        ("Alt+> (kitty)", b"\x1b[46;4u", "› my draft"),
        // A German one has a key for `<`, and `>` is that key with Shift.
        ("Alt+< (German, kitty)", b"\x1b[60;3u", "› the oldest one"),
        ("Alt+> (German, kitty)", b"\x1b[60;4u", "› my draft"),
        ("Ctrl+T", b"\x14", "› my dratf"),
        ("Ctrl+A, Alt+U", b"\x01\x1bu", "› MY dratf"),
        ("Alt+C", b"\x1bc", "› MY Dratf"),
        ("Ctrl+A, Alt+L", b"\x01\x1bl", "› my Dratf"),
    ] {
        session.send(bytes);
        session.wait_for(what, WAIT, |emu| emu.count(shown) == 1);
    }
    session.send(b"\x03\x04");
    session.wait_for_text("exit=0", WAIT);
    assert_restored(&session);
}
