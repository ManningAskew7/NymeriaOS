//! Standard output and error for the non-interactive modes (`nym list`,
//! `nym -m`) and for messages printed before or after the terminal engine
//! owns the screen. Interactive output never comes through here: it goes
//! through `nym-term`.
//!
//! Text is written as given. Callers pass server text through
//! `nym_core::text::sanitize` first; the one exception is the JSON one-shot
//! format, whose lines report the server's values exactly.

use std::io::{self, Write as _};

/// Writes to standard output and flushes, so a reader on a pipe sees each
/// piece as it arrives. `Err` means the reader went away.
pub fn out(text: &str) -> io::Result<()> {
    let mut stdout = io::stdout().lock();
    stdout.write_all(text.as_bytes())?;
    stdout.flush()
}

/// Writes one line to standard error. A failure is ignored: there is
/// nowhere left to report it.
pub fn err_line(text: &str) {
    let mut stderr = io::stderr().lock();
    let _ = stderr.write_all(text.as_bytes());
    let _ = stderr.write_all(b"\n");
}

/// Whether a write failed because the reader closed the pipe, which ends a
/// command quietly (`nym list | head`).
pub fn is_closed_pipe(error: &io::Error) -> bool {
    error.kind() == io::ErrorKind::BrokenPipe
}

/// Writes text to standard error as given (whole lines, each already ending
/// in a line feed). A failure is ignored, as in [`err_line`].
pub fn err_text(text: &str) {
    let _ = io::stderr().lock().write_all(text.as_bytes());
}
