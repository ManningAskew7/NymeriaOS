//! `/export` and `/import`'s file formats, as the Python client writes and
//! reads them (`commands/export.py`): JSON (indented as Python indents),
//! Markdown, JSON Lines, and an exported file read back for its title and
//! messages. Pure: the files themselves are `files.rs`'s.

use std::time::{SystemTime, UNIX_EPOCH};

use nym_core::pyjson;
use serde_json::{Map, Value};

use crate::utc::Civil;

/// What a thread with no title is exported as (Python's
/// `UNTITLED_THREAD_TITLE`).
const UNTITLED: &str = "New Chat";
/// A tool message's text longer than this, in characters, is replaced by
/// `--sanitize`.
const SANITIZE_OVER: usize = 200;
const SANITIZED: &str = "[sanitized tool output]";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Format {
    Json,
    Markdown,
    Lines,
}

impl Format {
    /// The word `/export` takes (case folded), and the file's extension.
    pub const fn word(self) -> &'static str {
        match self {
            Self::Json => "json",
            Self::Markdown => "md",
            Self::Lines => "jsonl",
        }
    }

    /// The format's own name, for a sentence.
    pub const fn name(self) -> &'static str {
        match self {
            Self::Json => "JSON",
            Self::Markdown => "Markdown",
            Self::Lines => "JSONL",
        }
    }

    fn parse(word: &str) -> Option<Self> {
        [Self::Json, Self::Markdown, Self::Lines]
            .into_iter()
            .find(|format| word.to_lowercase() == format.word())
    }

    /// The format the extension of an output names (D126).
    pub fn of_file(output: &str) -> Option<Self> {
        let (_, extension) = output.rsplit_once('.')?;
        Self::parse(extension)
    }
}

/// What `/export` was asked for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ExportArgs {
    pub format: Format,
    /// `--output PATH`, `-o PATH` or `--output=PATH`, as typed.
    pub output: Option<String>,
    pub sanitize: bool,
    /// Replace a file that is there.
    pub force: bool,
}

impl ExportArgs {
    /// `-o -`: standard output, as `-m -` is standard input. A file of that
    /// name is `./-`.
    pub fn to_stdout(&self) -> bool {
        self.output.as_deref() == Some("-")
    }
}

/// Reads `/export`'s words as the Python client does (a format word, the
/// options in any order; words after the format are ignored), plus
/// `--force`. Without a format word, an output named `.md`, `.json` or
/// `.jsonl` gives the format (D126); a format word wins.
/// `Err` is the answer.
pub fn export_args(words: &[String]) -> Result<ExportArgs, String> {
    let mut args = ExportArgs {
        format: Format::Json,
        output: None,
        sanitize: false,
        force: false,
    };
    let mut rest = Vec::new();
    let mut index = 0;
    while index < words.len() {
        let word = &words[index];
        let lowered = word.to_lowercase();
        if matches!(lowered.as_str(), "--output" | "-o") && index + 1 < words.len() {
            args.output = Some(words[index + 1].clone());
            index += 2;
            continue;
        }
        if lowered.starts_with("--output=") {
            args.output = word.split_once('=').map(|(_, path)| path.to_owned());
        } else if lowered == "--sanitize" {
            args.sanitize = true;
        } else if lowered == "--force" {
            args.force = true;
        } else {
            rest.push(word);
        }
        index += 1;
    }
    if let Some(first) = rest.first() {
        args.format = Format::parse(first)
            .ok_or_else(|| format!("There is no format \"{first}\". Use json, md or jsonl."))?;
    } else if let Some(named) = args.output.as_deref().and_then(Format::of_file) {
        args.format = named;
    }
    Ok(args)
}

/// The file an export is written to when no `--output` is given:
/// `nymeria-export-<first 8 of the id>-<YYYYmmdd-HHMMSS UTC>.<ext>`.
pub fn default_name(thread_id: &str, format: Format, now: SystemTime) -> String {
    let at = Civil::of(now);
    let short: String = thread_id.chars().take(8).collect();
    format!(
        "nymeria-export-{short}-{}-{:02}{:02}{:02}.{}",
        at.date(""),
        at.hour,
        at.minute,
        at.second,
        format.word()
    )
}

/// The thread's title as the export names it: its row's `title`, else
/// `New Chat`.
pub fn title(row: Option<&Value>) -> String {
    row.and_then(|row| row.get("title"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|title| !title.is_empty())
        .unwrap_or(UNTITLED)
        .to_owned()
}

/// What an export holds.
pub struct Export<'a> {
    pub thread_id: &'a str,
    pub title: &'a str,
    /// The history's messages, each a JSON object, in order.
    pub messages: &'a [Value],
    /// The thread's row in the thread list, when it was there.
    pub row: Option<&'a Value>,
    pub now: SystemTime,
}

/// The file's text in `format`.
pub fn render(export: &Export<'_>, format: Format) -> String {
    match format {
        Format::Json => json(export),
        Format::Markdown => markdown(export),
        Format::Lines => export
            .messages
            .iter()
            .map(|message| pyjson::dumps(message) + "\n")
            .collect(),
    }
}

fn json(export: &Export<'_>) -> String {
    let mut document = Map::new();
    document.insert("version".into(), Value::from(1));
    document.insert("exported_at".into(), Value::from(isoformat(export.now)));
    document.insert("thread_id".into(), Value::from(export.thread_id));
    document.insert("title".into(), Value::from(export.title));
    document.insert("message_count".into(), Value::from(export.messages.len()));
    document.insert("messages".into(), Value::Array(export.messages.to_vec()));
    // Python adds the row only when the thread was listed, and not empty.
    if let Some(row) = export
        .row
        .filter(|row| row.as_object().is_some_and(|row| !row.is_empty()))
    {
        document.insert("thread_metadata".into(), row.clone());
    }
    pyjson::dumps_indented(&Value::Object(document), 2)
}

/// Python's `datetime.now(timezone.utc).isoformat()`: microseconds when
/// there are any.
fn isoformat(now: SystemTime) -> String {
    let civil = Civil::of(now);
    let micros = now
        .duration_since(UNIX_EPOCH)
        .map_or(0, |elapsed| elapsed.subsec_micros());
    let iso = civil.iso();
    if micros == 0 {
        iso
    } else {
        iso.replacen("+00:00", &format!(".{micros:06}+00:00"), 1)
    }
}

fn markdown(export: &Export<'_>) -> String {
    let at = Civil::of(export.now);
    let mut lines = vec![
        format!("# {}", export.title),
        String::new(),
        format!("Thread: `{}`  ", export.thread_id),
        format!(
            "Exported: {} {:02}:{:02}:{:02} UTC  ",
            at.date("-"),
            at.hour,
            at.minute,
            at.second
        ),
        format!("Messages: {}", export.messages.len()),
        String::new(),
        "---".to_owned(),
        String::new(),
    ];
    for message in export.messages {
        lines.push(format!("### {}", role_label(&role(message))));
        lines.push(String::new());
        let content = content_text(message.get("content"));
        if !content.is_empty() {
            lines.push(content);
            lines.push(String::new());
        }
        let calls = [message.get("toolCalls"), message.get("tool_calls")]
            .into_iter()
            .flatten()
            .find(|calls| truthy(calls));
        if let Some(Value::Array(calls)) = calls {
            for call in calls.iter().filter(|call| call.is_object()) {
                let name = call
                    .get("name")
                    .filter(|name| truthy(name))
                    .or_else(|| {
                        call.get("function")
                            .and_then(|function| function.get("name"))
                    })
                    .map_or_else(|| "unknown".to_owned(), py_str);
                lines.push(format!("> **Tool call:** `{name}`"));
            }
            lines.push(String::new());
        }
        lines.push("---".to_owned());
        lines.push(String::new());
    }
    lines.join("\n")
}

/// `--sanitize`: a tool message's list content, or its text over 200
/// characters, becomes `[sanitized tool output]`.
pub fn sanitize_messages(messages: Vec<Value>) -> Vec<Value> {
    messages
        .into_iter()
        .map(|mut message| {
            if role(&message) == "tool"
                && let Some(content) = message.get_mut("content")
                && match content {
                    Value::String(text) => text.chars().count() > SANITIZE_OVER,
                    Value::Array(_) => true,
                    _ => false,
                }
            {
                *content = Value::from(SANITIZED);
            }
            message
        })
        .collect()
}

/// A message's role, case folded: `role`, else `type`, else `unknown`.
fn role(message: &Value) -> String {
    [message.get("role"), message.get("type")]
        .into_iter()
        .flatten()
        .find(|value| truthy(value))
        .map_or_else(|| "unknown".to_owned(), py_str)
        .to_lowercase()
}

fn role_label(role: &str) -> String {
    match role {
        "human" | "user" => "You".to_owned(),
        "assistant" | "ai" => "Nymeria".to_owned(),
        "system" => "System".to_owned(),
        "tool" => "Tool".to_owned(),
        other => title_case(other),
    }
}

/// Python's `str.title`: each run of letters starts upper case, the rest
/// lower.
fn title_case(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut in_word = false;
    for character in text.chars() {
        if character.is_alphabetic() {
            if in_word {
                out.extend(character.to_lowercase());
            } else {
                out.extend(character.to_uppercase());
            }
            in_word = true;
        } else {
            out.push(character);
            in_word = false;
        }
    }
    out
}

/// A message's content as text: a string as it is, a list's blocks (their
/// `text`, else `content`) joined by spaces.
fn content_text(content: Option<&Value>) -> String {
    match content {
        None | Some(Value::Null) => String::new(),
        Some(Value::Array(blocks)) => blocks
            .iter()
            .filter_map(|block| match block {
                Value::Object(block) => [block.get("text"), block.get("content")]
                    .into_iter()
                    .flatten()
                    .find(|text| truthy(text))
                    .map(py_str),
                Value::Null => None,
                other => Some(py_str(other)),
            })
            .collect::<Vec<_>>()
            .join(" "),
        Some(other) => py_str(other),
    }
}

/// Python's truth of a JSON value.
fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::Number(number) => number.as_f64().is_some_and(|number| number != 0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

/// Python's `str()` of a JSON value: text as it is, `True`, `None`, a
/// number as Python prints it; a list or object as JSON (Python would print
/// its own repr there).
fn py_str(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        Value::Null => "None".to_owned(),
        other => pyjson::dumps(other),
    }
}

/// What `/import` read from a file.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Imported {
    pub title: String,
    pub messages: usize,
}

/// What is said of JSON that is no exported thread.
const NO_EXPORT: &str = "This is not an exported thread: a JSON export has a \"messages\" list. /export json writes one.";

/// Reads an exported file's text as the Python client does. `file_name`
/// titles a file that has none. `Err` is the answer.
pub fn read_import(text: &str, file_name: &str) -> Result<Imported, String> {
    let data: Value =
        serde_json::from_str(text).map_err(|error| format!("This is not JSON: {error}."))?;
    let Value::Object(data) = data else {
        return Err(NO_EXPORT.to_owned());
    };
    let Some(Value::Array(messages)) = data.get("messages") else {
        return Err(NO_EXPORT.to_owned());
    };
    let title = ["title", "thread_title"]
        .iter()
        .filter_map(|key| data.get(*key))
        .find(|value| truthy(value))
        .map_or_else(|| format!("Import from {file_name}"), py_str);
    Ok(Imported {
        title,
        messages: messages.len(),
    })
}

#[cfg(test)]
mod tests;
