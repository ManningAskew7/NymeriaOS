//! `nym list`: the account's threads, as the server lays them out.
//!
//! The Python client forwards `/thread list` and prints the result; so does
//! this. A command result is line-oriented text with space-aligned columns
//! under an optional heading line, so it is printed line for line: a
//! markdown renderer would join the lines and collapse the columns.

use nym_core::text::sanitize;

use crate::app::{self, CLOSED_PIPE, FAILED, Settings};
use crate::connect::connect;
use crate::signals::Signals;
use crate::stdio;

/// The command the thread list is.
const COMMAND: &str = "/thread list";

pub async fn run(settings: &Settings) -> u8 {
    let mut signals = match Signals::install() {
        Ok(signals) => signals,
        Err(error) => return app::fail(&format!("could not start: {error}")),
    };
    let work = async {
        let live = connect(&settings.connection, settings.local.as_ref())
            .await
            .map_err(|problem| problem.message)?;
        for warning in &live.warnings {
            stdio::err_line(warning);
        }
        live.client
            .execute_command(COMMAND, None, false)
            .await
            .map_err(|error| format!("Cannot list threads: {error}"))
    };
    let outcome = match app::unless_signalled(&mut signals, work).await {
        Err(number) => return 128 + number,
        Ok(Err(reason)) => return app::fail(&reason),
        Ok(Ok(outcome)) => outcome,
    };
    let text = command_text(&outcome.markdown);
    if !outcome.success {
        stdio::err_text(&text);
        return FAILED;
    }
    match stdio::out(&text) {
        Ok(()) => 0,
        Err(error) if stdio::is_closed_pipe(&error) => CLOSED_PIPE,
        Err(error) => app::fail(&format!("could not write the list: {error}")),
    }
}

/// A command result as plain lines: cleaned of control sequences, the
/// heading marker of a first `### Title` line dropped, one line feed at the
/// end.
fn command_text(markdown: &str) -> String {
    let cleaned = sanitize(markdown);
    let body = cleaned.trim_end();
    let body = match body.split_once(' ') {
        Some((marker, rest)) if !marker.is_empty() && marker.bytes().all(|b| b == b'#') => rest,
        _ => body,
    };
    format!("{body}\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn aligned_columns_and_line_breaks_survive() {
        let server = "### Threads\n\nRecent\n    * ID        Pin  Title\n      1a2b3c4d       Notes  on  x\n";
        assert_eq!(
            command_text(server),
            "Threads\n\nRecent\n    * ID        Pin  Title\n      1a2b3c4d       Notes  on  x\n"
        );
    }

    #[test]
    fn only_a_leading_heading_marker_is_dropped() {
        assert_eq!(command_text("No threads yet."), "No threads yet.\n");
        assert_eq!(command_text("#hashtag first"), "#hashtag first\n");
        assert_eq!(command_text("a\n### b"), "a\n### b\n");
        assert_eq!(command_text(""), "\n");
    }

    #[test]
    fn control_sequences_in_a_title_do_not_reach_the_terminal() {
        let text = command_text("### Threads\n  1a2b  \x1b[31mred\x1b[0m \x1b]0;owned\x07title\n");
        assert_eq!(text, "Threads\n  1a2b  red title\n");
    }
}
