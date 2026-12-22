//! Stand-ins for programs the client starts: a pager, an editor, the
//! machine's clipboard program, the install's own command.

use std::path::Path;
use std::process::Command;

/// Writes `text` as an executable at `path`, ready to be started at once.
///
/// Another process writes it. A program cannot be started while anything has
/// it open for writing ("Text file busy"), and tests run side by side in one
/// process: a program one of them starts holds, until it is running, every
/// file any of them has open. A test that wrote its script itself therefore
/// failed now and then, more often the busier the machine.
///
/// # Panics
///
/// Panics when it cannot be written.
pub fn executable(path: &Path, text: &str) {
    let written = Command::new("/bin/sh")
        .args(["-c", r#"printf '%s' "$1" > "$0" && chmod 755 "$0""#])
        .arg(path)
        .arg(text)
        .status()
        .expect("run the shell");
    assert!(written.success(), "write {}", path.display());
}

/// Writes a stand-in for the install's own `nymeria` command at `path`: it
/// keeps its arguments, one a line, in `<path>.args`, then runs `body`.
///
/// # Panics
///
/// Panics when it cannot be written.
pub fn install_command(path: &Path, body: &str) {
    let arguments = r#"printf '%s\n' "$@" > "$0.args""#;
    executable(path, &format!("#!/bin/sh\n{arguments}\n{body}\n"));
}
