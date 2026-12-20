//! The pure parts of `script:` status segments (plan-m5 decision 11,
//! behaviors S2 and S6): the JSON snapshot a script reads on stdin, and the
//! segment text its stdout gives. Running the script is the session's.
//!
//! The contract is the Python client's (`script_segments.py`,
//! `repl_runtime.py::_script_snapshot`), with one difference: the line is
//! cleaned of control and escape sequences (and tabs become spaces) before
//! it is cut, so a script cannot drive the terminal and what it styles
//! still counts in full.

use serde_json::{Value, json};

use crate::event::{JsonMap, py_strip};
use crate::state::Usage;
use crate::text::sanitize;

/// The most of a script's stdout that is read.
pub const OUTPUT_BYTES: usize = 16_384;
/// The longest segment, in characters.
pub const SEGMENT_CHARS: usize = 200;

/// What the client shows, for a script to read.
#[derive(Clone, Copy, Debug)]
pub struct Snapshot<'a> {
    /// The model the status bar names.
    pub model: &'a str,
    pub current_dir: &'a str,
    pub thread_id: &'a str,
    pub thread_label: &'a str,
    pub connection_label: &'a str,
    pub disconnected: bool,
    /// A turn is running.
    pub busy: bool,
    pub context_stats: &'a JsonMap,
    pub usage: &'a Usage,
}

impl Snapshot<'_> {
    /// The snapshot with the Python client's keys, in its order.
    #[must_use]
    pub fn to_json(&self) -> Value {
        json!({
            "model": {"display_name": self.model},
            "workspace": {"current_dir": self.current_dir},
            "thread": {"id": self.thread_id, "label": self.thread_label},
            "connection": {"label": self.connection_label, "disconnected": self.disconnected},
            "busy": self.busy,
            "context_stats": self.context_stats,
            "session_usage": {
                "total_input": self.usage.input,
                "total_output": self.usage.output,
                "turn_count": self.usage.turns,
            },
        })
    }
}

/// The segment a script's stdout gives (from a run that exited 0): its
/// first line that is not blank, cleaned and cut to [`SEGMENT_CHARS`], from
/// the first [`OUTPUT_BYTES`] bytes. `None` when there is none: the segment
/// keeps the value it had.
#[must_use]
pub fn segment_text(stdout: &[u8]) -> Option<String> {
    let read = String::from_utf8_lossy(&stdout[..stdout.len().min(OUTPUT_BYTES)]);
    // Python: `text.strip().splitlines()[0].strip()`.
    let first = py_strip(&read)
        .split(is_line_break)
        .next()
        .map(py_strip)
        .unwrap_or_default();
    let cleaned = sanitize(first).replace('\t', " ");
    let line: String = py_strip(&cleaned).chars().take(SEGMENT_CHARS).collect();
    (!line.is_empty()).then_some(line)
}

/// The line boundaries of Python's `str.splitlines` (a CRLF splits as a CR
/// whose empty rest is never read).
fn is_line_break(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r'
            | '\u{0b}'
            | '\u{0c}'
            | '\u{1c}'
            | '\u{1d}'
            | '\u{1e}'
            | '\u{85}'
            | '\u{2028}'
            | '\u{2029}'
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn s6_the_snapshot_carries_the_python_clients_keys_in_its_order() {
        let mut stats = JsonMap::new();
        stats.insert("total_tokens".to_owned(), Value::from(48_321));
        let usage = Usage {
            input: 1200,
            output: 340,
            turns: 3,
            per_model: vec![("m".to_owned(), 1200, 340)],
        };
        let snapshot = Snapshot {
            model: "claude-x",
            current_dir: "/home/u/work",
            thread_id: "t-1",
            thread_label: "Plans",
            connection_label: "local",
            disconnected: false,
            busy: true,
            context_stats: &stats,
            usage: &usage,
        };
        assert_eq!(
            crate::pyjson::dumps(&snapshot.to_json()),
            r#"{"model": {"display_name": "claude-x"}, "workspace": {"current_dir": "/home/u/work"}, "thread": {"id": "t-1", "label": "Plans"}, "connection": {"label": "local", "disconnected": false}, "busy": true, "context_stats": {"total_tokens": 48321}, "session_usage": {"total_input": 1200, "total_output": 340, "turn_count": 3}}"#
        );
    }

    #[test]
    fn s2_the_segment_is_the_first_line_that_is_not_blank() {
        assert_eq!(
            segment_text(b"  main +2\nsecond\n").as_deref(),
            Some("main +2")
        );
        assert_eq!(segment_text(b"\n\n  \r\nlater\n").as_deref(), Some("later"));
        assert_eq!(segment_text(b"a\r\nb").as_deref(), Some("a"));
        assert_eq!(segment_text("a\u{2028}b".as_bytes()).as_deref(), Some("a"));
        assert_eq!(segment_text(b"a\x0bb").as_deref(), Some("a"));
        assert_eq!(segment_text(b""), None);
        assert_eq!(
            segment_text(b" \n\t\n"),
            None,
            "blank output keeps the last value"
        );
    }

    #[test]
    fn s2_control_and_escape_sequences_are_removed_before_the_cut() {
        let styled = format!(
            "\x1b[1;31m{}\x1b[0m\x1b]0;title\x07",
            "r".repeat(SEGMENT_CHARS)
        );
        assert_eq!(
            segment_text(styled.as_bytes()),
            Some("r".repeat(SEGMENT_CHARS))
        );
        assert_eq!(segment_text(b"a\tb\x07c\x00d").as_deref(), Some("a bcd"));
        assert_eq!(
            segment_text(b"\x1b[2J").as_deref(),
            None,
            "nothing left to show"
        );
        assert_eq!(segment_text(b"\x1b[1m  x  \x1b[0m").as_deref(), Some("x"));
    }

    #[test]
    fn s2_the_segment_is_cut_to_two_hundred_characters_and_bad_bytes_replaced() {
        let long = "é".repeat(SEGMENT_CHARS + 50);
        assert_eq!(
            segment_text(long.as_bytes()),
            Some("é".repeat(SEGMENT_CHARS))
        );
        assert_eq!(
            segment_text(b"ok \xff\xfe").as_deref(),
            Some("ok \u{fffd}\u{fffd}")
        );
    }

    #[test]
    fn only_the_first_sixteen_kib_are_read() {
        let mut stdout = vec![b' '; OUTPUT_BYTES];
        stdout.extend_from_slice(b"too late");
        assert_eq!(segment_text(&stdout), None);
        let mut stdout = vec![b' '; OUTPUT_BYTES - 2];
        stdout.extend_from_slice(b"okay");
        assert_eq!(segment_text(&stdout).as_deref(), Some("ok"));
    }
}
