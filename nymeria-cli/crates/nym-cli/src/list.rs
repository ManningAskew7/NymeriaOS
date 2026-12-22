//! `nym list`: the account's threads, as the server lays them out.
//!
//! The Python client forwards `/thread list` and prints the result; so does
//! this. A command result is line-oriented text with space-aligned columns
//! under an optional heading line, so it is printed line for line: a
//! markdown renderer would join the lines and collapse the columns.

use nym_core::text::{sanitize, sentence};

use crate::app::{self, CLOSED_PIPE, FAILED, Settings};
use crate::files::io_reason;
use crate::signals::{Signals, exit_status};
use crate::stdio;

/// The command the thread list is.
const COMMAND: &str = "/thread list";

pub async fn run(settings: &Settings) -> u8 {
    let mut signals = match Signals::install() {
        Ok(signals) => signals,
        Err(error) => return app::cannot_start(&error),
    };
    let work = async {
        let live = app::connect(settings).await?;
        live.client
            .execute_command(COMMAND, None, false)
            .await
            .map_err(|error| sentence(&format!("Could not list the threads: {error}")))
    };
    let outcome = match app::unless_signalled(&mut signals, work).await {
        Err(number) => return exit_status(number),
        Ok(Err(reason)) => return app::fail(&reason),
        Ok(Ok(outcome)) => outcome,
    };
    let text = command_text(&outcome.markdown);
    if !outcome.success {
        stdio::err_text(&text);
        return FAILED;
    }
    match app::unless_signalled(&mut signals, stdio::out_beside(text)).await {
        Err(number) => exit_status(number),
        Ok(Ok(())) => 0,
        Ok(Err(error)) if stdio::is_closed_pipe(&error) => CLOSED_PIPE,
        Ok(Err(error)) => app::fail(&format!("Could not print the list: {}.", io_reason(&error))),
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
