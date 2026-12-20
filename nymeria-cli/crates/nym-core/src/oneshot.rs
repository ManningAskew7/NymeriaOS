//! `nym -m ...`: what a one-shot run writes, in the Python client's two
//! formats (`rendering/oneshot.py`).
//!
//! - `--format json` ([`OneShotJson`]): one JSON object per event, with a
//!   `done` object always last (deviation D49). Values are the wire's, NOT
//!   cleaned: a script reading the objects gets what the server sent, and
//!   JSON escaping keeps control characters inert.
//! - plain ([`OneShotPlain`]): the reply text for stdout, progress notes and
//!   errors around it. Everything it emits IS cleaned
//!   ([`text::sanitize`](crate::text::sanitize)), because it goes straight
//!   to a terminal or a pipe (deviation D53).
//!
//! Neither goes through the terminal engine.

use serde_json::{Value, json};

use crate::event::{Event, JsonMap, Parsed, code as error_code};
use crate::pyjson;
use crate::state::UPDATE_LABEL;
use crate::state::copy::truthy_text;
use crate::text::sanitize;

/// The object an event prints as, if it prints at all.
#[must_use]
pub fn json_object(parsed: &Parsed) -> Option<Value> {
    Some(match &parsed.event {
        Event::Response { content } if !content.is_empty() => {
            json!({"type": "response", "content": content})
        }
        Event::Thinking { content, update } if !content.is_empty() => {
            let mut object = json!({"type": "thinking", "content": content});
            if *update {
                object["update"] = Value::Bool(true);
            }
            object
        }
        Event::ToolCall { id, name, args } => {
            json!({"type": "tool_call", "id": id, "name": name, "args": args})
        }
        Event::ToolResult {
            id,
            name,
            result,
            status,
            ..
        } => {
            json!({"type": "tool_result", "id": id, "name": name, "result": result, "status": status})
        }
        Event::Dispatched {
            target_thread_id,
            title,
            original_thread_id,
            matched_ref,
            ..
        } => json!({
            "type": "dispatched",
            "thread_id": parsed.thread_id,
            "target_thread_id": target_thread_id,
            "title": title,
            "original_thread_id": original_thread_id,
            "matched_ref": matched_ref,
            "dispatched_to": {
                "thread_id": target_thread_id,
                "title": title,
                "original_thread_id": original_thread_id,
            },
        }),
        Event::Error { content, code, .. } => {
            json!({"type": "error", "content": content, "code": code})
        }
        Event::Done {
            model,
            status,
            dispatched_to,
            ..
        } => done(model, status, dispatched_to),
        _ => return None,
    })
}

fn done(model: &str, status: &str, dispatched_to: &JsonMap) -> Value {
    json!({"type": "done", "model": model, "status": status, "dispatched_to": dispatched_to})
}

/// One line of output: Python's `json.dumps(obj, ensure_ascii=False)`.
#[must_use]
pub fn line(object: &Value) -> String {
    pyjson::dumps(object)
}

/// The mapping over one stream, which keeps a `done` last.
#[derive(Debug, Default)]
pub struct OneShotJson {
    /// An error object was printed (a stop counts: the exit status is 1).
    failed: bool,
    /// An error other than a stop was printed.
    errored: bool,
    done_last: bool,
}

impl OneShotJson {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// The object to print for an event, if any.
    pub fn event(&mut self, parsed: &Parsed) -> Option<Value> {
        let object = json_object(parsed)?;
        if let Event::Error { code, .. } = &parsed.event {
            self.failed = true;
            self.errored |= code != error_code::CANCELLED;
        }
        self.done_last = matches!(parsed.event, Event::Done { .. });
        Some(object)
    }

    /// Called once the stream is over: a `done` object when the last object
    /// printed was not one (a stream that ended on an error, was cut, or
    /// sent nothing printable). Its status is `error` after an error,
    /// `cancelled` after a stop, else `complete`.
    pub fn finish(&mut self) -> Option<Value> {
        if self.done_last {
            return None;
        }
        self.done_last = true;
        let status = if self.errored {
            "error"
        } else if self.failed {
            "cancelled"
        } else {
            "complete"
        };
        Some(done("", status, &JsonMap::new()))
    }

    /// Whether an error object was printed (the exit status).
    #[must_use]
    pub fn failed(&self) -> bool {
        self.failed
    }
}

/// What the plain output adds for one event: text to append to stdout and
/// to stderr (whole lines there, each ending in a line feed).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct PlainOutput {
    pub stdout: String,
    pub stderr: String,
}

/// Characters of a tool result the stderr line previews.
const RESULT_PREVIEW_CHARS: usize = 120;

/// The plain mapping over one stream, as the Python client's verbose plain
/// renderer (the one `nymeria cli -m` uses) writes it:
///
/// - reply text streams to stdout as it arrives;
/// - a progress update is a paragraph of its own on stdout, opened with its
///   label (a blank line before it when stdout is mid-line, and before the
///   reply text that follows it);
/// - on stderr, one line each: `[thinking] <delta>`, `> <tool>`,
///   `< <tool>[ (<status>)] <first 120 characters of the result>`,
///   `[dispatched] <title>`, `Error: <text>`;
/// - [`finish`](Self::finish) ends stdout with a line feed when it is
///   mid-line.
///
/// A result that is not text previews as compact JSON where Python prints
/// its repr; the server sends tool results as text.
#[derive(Debug, Default)]
pub struct OneShotPlain {
    failed: bool,
    stdout_mid_line: bool,
    update_open: bool,
}

impl OneShotPlain {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    pub fn event(&mut self, parsed: &Parsed) -> PlainOutput {
        let mut out = PlainOutput::default();
        if let Event::Thinking {
            content,
            update: true,
        } = &parsed.event
        {
            if !content.is_empty() {
                let text = if self.update_open {
                    sanitize(content).into_owned()
                } else {
                    let lead = if self.stdout_mid_line { "\n\n" } else { "" };
                    format!("{lead}{UPDATE_LABEL}{}", sanitize(content))
                };
                self.update_open = true;
                self.write_stdout(&mut out, &text);
            }
            return out;
        }
        let update_was_open = std::mem::take(&mut self.update_open);
        match &parsed.event {
            Event::Response { content } if !content.is_empty() => {
                let lead = if update_was_open { "\n\n" } else { "" };
                self.write_stdout(&mut out, &format!("{lead}{}", sanitize(content)));
            }
            Event::Error { content, code, .. } => {
                self.failed = true;
                let text = if content.is_empty() { code } else { content };
                out.stderr = format!("Error: {}\n", sanitize(text));
            }
            Event::Dispatched {
                target_thread_id,
                title,
                ..
            } => {
                let target = [title.as_str(), target_thread_id.as_str()]
                    .into_iter()
                    .find(|text| !text.is_empty())
                    .unwrap_or("thread");
                out.stderr = format!("[dispatched] {}\n", sanitize(target));
            }
            Event::Thinking { content, .. } if !content.is_empty() => {
                out.stderr = format!("[thinking] {}\n", sanitize(content));
            }
            Event::ToolCall { name, .. } => out.stderr = format!("> {}\n", sanitize(name)),
            Event::ToolResult {
                name,
                result,
                status,
                ..
            } => {
                let status = if status == "success" {
                    String::new()
                } else {
                    format!(" ({status})")
                };
                let preview: String = truthy_text(Some(result))
                    .chars()
                    .take(RESULT_PREVIEW_CHARS)
                    .collect();
                out.stderr = sanitize(&format!("< {name}{status} {preview}")).into_owned() + "\n";
            }
            _ => {}
        }
        out
    }

    /// Called once the stream is over.
    pub fn finish(&mut self) -> PlainOutput {
        let mut out = PlainOutput::default();
        if std::mem::take(&mut self.stdout_mid_line) {
            out.stdout.push('\n');
        }
        out
    }

    /// Whether an error was reported (a stop counts: the exit status is 1).
    #[must_use]
    pub fn failed(&self) -> bool {
        self.failed
    }

    fn write_stdout(&mut self, out: &mut PlainOutput, text: &str) {
        if !text.is_empty() {
            self.stdout_mid_line = !text.ends_with('\n');
            out.stdout.push_str(text);
        }
    }
}
