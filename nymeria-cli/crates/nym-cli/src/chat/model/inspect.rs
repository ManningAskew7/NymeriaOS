//! The commands that look back at the session: `/details` (the Python
//! client's `commands/doctor.py` `_handle_details` and
//! `rendering/details.py`), `/copy` (`commands/clipboard.py`),
//! `/transcript` (this client's own: the whole transcript in a pager) and
//! `/artifacts open` (`commands/artifacts.py`). Differences: D99
//! (`/details`), D27 (`/copy` through the terminal, or a clipboard program
//! where the terminal is not known to take it), D100 (`/transcript`),
//! D103 (`/artifacts`).

use std::collections::HashSet;
use std::time::Duration;

use nym_core::command::Owned;
use nym_core::state::{
    Artifact, AssistantMessage, CommandLevel, Diagnostic, Entry, ErrorNotice, Session, Step,
    ToolStatus, ToolStep,
};
use nym_core::text::{counted, size};
use nym_term::caps::Clipboard;
use nym_term::encode::clipboard_write;
use serde_json::{Map, Value};

use super::super::clipboard_io::{Copied, names};
use super::link::running;
use super::{Chat, Effect};

/// The most text `/details` shows unless asked for more.
const DETAILS_LIMIT: usize = 4000;
/// The least `--limit=` takes.
const DETAILS_MIN_LIMIT: usize = 100;
/// The most text `/copy` sends through the terminal: its base64 form is at
/// most 100,000 bytes, which terminals and tmux take.
pub const COPY_LIMIT: usize = 75_000;
const DETAILS_USAGE: &str =
    "Usage: /details [tool|thinking|artifact|error|diagnostic] [id-or-index] [--full]";

impl Chat {
    /// `/details [target] [ref] [--full] [--limit=N]`.
    pub(super) fn details(&mut self, args: &str, text: &str, _now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let (output, level) = details(&self.session, &words);
        self.answer(text, output, level)
    }

    /// `/copy [N|code]`: a reply to the clipboard, through the terminal,
    /// or first through a clipboard program of this machine where
    /// [`super::Terminal::native_first`] says so.
    pub(super) fn copy(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let (label, copy) = match copied(&self.session, words.first().map(String::as_str)) {
            Err(error) => return self.answer(text, error, CommandLevel::Error),
            Ok(found) => found,
        };
        if !self.terminal.native_first() {
            let (output, level) = self.send_to_clipboard(label, &copy, "");
            return self.answer(text, output, level);
        }
        if let Some(effects) = self.local_waits(Owned::Copy, now) {
            return effects;
        }
        let mut effects = self.accept(text);
        self.local = Some(running(Owned::Copy, text.trim()));
        let tools = self.terminal.native.tools.clone();
        self.copying = Some((label, copy.clone()));
        effects.push(Effect::Copy { text: copy, tools });
        effects
    }

    /// The clipboard program answered. When it could not copy, the
    /// terminal's route is taken as `/copy` takes it without one, after a
    /// sentence on why.
    pub fn copy_done(&mut self, copied: Copied) {
        let (Some(running), Some((label, copy))) = (self.local.take(), self.copying.take()) else {
            return;
        };
        let (output, level) = match copied {
            Copied::Done(program) => (
                format!(
                    "Copied {label} to the clipboard with {program} ({}).",
                    characters(&copy)
                ),
                CommandLevel::Success,
            ),
            Copied::NoTool => {
                let looked = names(&self.terminal.native.tools);
                let why = format!("No clipboard program was found (looked for {looked}). ");
                self.send_to_clipboard(label, &copy, &why)
            }
            Copied::Failed { program, reason } => {
                let why = format!("{program} could not copy: {reason}. ");
                self.send_to_clipboard(label, &copy, &why)
            }
        };
        self.show_answer(&running.echo, output, level);
    }

    /// Queues the clipboard write for the next frame and says how much went
    /// and where; never the text. `before` opens the answer: why a
    /// clipboard program did not copy, when one was tried.
    fn send_to_clipboard(
        &mut self,
        label: &str,
        copy: &str,
        before: &str,
    ) -> (String, CommandLevel) {
        let bytes = copy.len();
        if bytes > COPY_LIMIT {
            return (
                format!(
                    "{before}Nothing was copied: {label} {} {}, and a terminal takes {} at most \
                     this way.",
                    if label.ends_with('s') { "are" } else { "is" },
                    counted(bytes, "byte", "bytes"),
                    counted(COPY_LIMIT, "byte", "bytes")
                ),
                CommandLevel::Error,
            );
        }
        let route = self.terminal.info.clipboard;
        if let Clipboard::Refused(reason) = route {
            return (
                format!(
                    "{before}Nothing was copied: {reason}. nym copies through the terminal \
                     (OSC 52): use one that takes it, or select the text in the scrollback. If \
                     this one takes it after all, NYM_CLIPBOARD=osc52 sends it anyway."
                ),
                CommandLevel::Error,
            );
        }
        self.clipboard_out = clipboard_write(copy, route);
        let much = characters(copy);
        let output = match route {
            Clipboard::Tmux => format!(
                "Sent {label} to the clipboard through tmux ({much}). It arrives when \
                 tmux has set-clipboard on, or allow-passthrough on and the outer terminal \
                 takes clipboard writes."
            ),
            Clipboard::Unknown => format!(
                "Sent {label} to the terminal's clipboard ({much}). This terminal is \
                 not known to take clipboard writes (OSC 52): if nothing arrived, it does not."
            ),
            Clipboard::Accepts | Clipboard::Refused(_) => {
                format!("Copied {label} to the clipboard ({much}).")
            }
        };
        // Sent all the same, but not by the route tried first.
        let level = if before.is_empty() {
            CommandLevel::Success
        } else {
            CommandLevel::Warning
        };
        (format!("{before}{output}"), level)
    }

    /// `/transcript`: the whole transcript in a pager.
    pub(super) fn transcript(&mut self, args: &str, text: &str, _now: Duration) -> Vec<Effect> {
        if !args.is_empty() {
            return self.answer(text, "Usage: /transcript".to_owned(), CommandLevel::Error);
        }
        if self.session.transcript.is_empty() {
            return self.answer(
                text,
                "The transcript is empty.".to_owned(),
                CommandLevel::Info,
            );
        }
        let mut effects = self.accept(text);
        self.handing_off();
        effects.push(Effect::OpenPager);
        effects
    }

    /// `/artifacts open <index-or-path>`: the artifact's details, as the
    /// Python client shows them. Nothing is sent and nothing is run.
    pub(super) fn artifacts_open(&mut self, args: &str, text: &str, _now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let reference = words.join(" ");
        let (output, level) = if reference.is_empty() {
            (
                "Usage: /artifacts open <index-or-path>".to_owned(),
                CommandLevel::Error,
            )
        } else {
            let all = artifacts(&self.session);
            let found = select(&all, &reference, |artifact| {
                artifact_key(artifact).to_owned()
            })
            .cloned()
            .or_else(|| reference.starts_with('/').then(|| by_path(&reference)));
            match found {
                Some(artifact) => {
                    let (heading, body) = artifact_detail(&artifact);
                    (format!("{heading}\n{}", fenced(&body)), CommandLevel::Info)
                }
                None => (
                    format!("No artifact matching \"{reference}\". /artifacts list shows them."),
                    CommandLevel::Error,
                ),
            }
        };
        self.answer(text, output, level)
    }

    /// The workspace path and name of the artifact `reference` names, as
    /// `/artifacts` resolves it: among the session's artifacts, else a
    /// reference starting with `/` as the path itself.
    pub(super) fn artifact_named(&self, reference: &str) -> Option<(String, String)> {
        if reference.is_empty() {
            return None;
        }
        let all = artifacts(&self.session);
        let artifact = select(&all, reference, |artifact| {
            artifact_key(artifact).to_owned()
        })
        .cloned()
        .or_else(|| reference.starts_with('/').then(|| by_path(reference)))?;
        let name = if artifact.name.is_empty() {
            last_segment(&artifact.path)
        } else {
            artifact.name.clone()
        };
        Some((artifact.path, name))
    }

    /// The pager closed (`Ok`), or there was none or it failed (`Err`:
    /// what to say).
    pub fn paged(&mut self, result: Result<(), String>, now: Duration) {
        if let Err(reason) = result {
            self.show_answer("/transcript", reason, CommandLevel::Error);
        }
        self.handed_back(None, now);
    }
}

// ----- /copy --------------------------------------------------------------- //

/// What `/copy` takes: what it is called and the text. `Err` is the answer.
fn copied(session: &Session, choice: Option<&str>) -> Result<(&'static str, String), String> {
    // A reply a notice came in the middle of is one reply in two parts
    // (D66): its text is both parts', and it counts once.
    let mut replies: Vec<String> = Vec::new();
    for message in session.transcript.iter().filter_map(|entry| match entry {
        Entry::Assistant(message) => Some(message),
        _ => None,
    }) {
        match replies.last_mut() {
            Some(text) if message.continues => text.push_str(&message.response_text()),
            _ => replies.push(message.response_text()),
        }
    }
    if replies.is_empty() {
        return Err("There is no reply in this thread yet.".to_owned());
    }
    let (code, index) = match choice.map(str::to_lowercase).as_deref() {
        None => (false, 1),
        Some("code") => (true, 1),
        Some(number) if !number.is_empty() && number.bytes().all(|byte| byte.is_ascii_digit()) => {
            (false, number.parse().unwrap_or(usize::MAX))
        }
        Some(_) => return Err(format!("Usage: {}", Owned::Copy.spec().usage)),
    };
    if index < 1 || index > replies.len() {
        return Err(match replies.len() {
            1 => "There is only 1 reply to copy.".to_owned(),
            count => format!("There are only {count} replies to copy."),
        });
    }
    let text = replies.swap_remove(replies.len() - index);
    if text.trim().is_empty() {
        return Err("That reply has no text.".to_owned());
    }
    if !code {
        return Ok(("the reply", text));
    }
    let blocks = fenced_code(&text);
    if blocks.is_empty() {
        return Err("There is no code block in the reply.".to_owned());
    }
    Ok(("the code blocks", blocks))
}

/// How much text went, for the answer.
fn characters(text: &str) -> String {
    counted(text.chars().count(), "character", "characters")
}

/// The bodies of the text's fenced code blocks, trimmed and joined by a
/// blank line, as the Python client's ```` ```[^\n]*\n(.*?)``` ```` finds
/// them: a fence opens at three backticks and runs from the next line to
/// the next three backticks.
fn fenced_code(text: &str) -> String {
    const FENCE: &str = "```";
    let mut blocks = Vec::new();
    let mut at = 0;
    while let Some(open) = text[at..].find(FENCE).map(|found| at + found) {
        let Some(line_end) = text[open + FENCE.len()..]
            .find('\n')
            .map(|found| open + FENCE.len() + found)
        else {
            break;
        };
        let body = line_end + 1;
        let Some(close) = text[body..].find(FENCE).map(|found| body + found) else {
            break;
        };
        let block = text[body..close].trim();
        if !block.is_empty() {
            blocks.push(block);
        }
        at = close + FENCE.len();
    }
    blocks.join("\n\n")
}

// ----- /details ------------------------------------------------------------ //

/// `/details`'s answer for these arguments.
fn details(session: &Session, words: &[String]) -> (String, CommandLevel) {
    let mut limit = Some(DETAILS_LIMIT);
    let mut rest = Vec::new();
    for word in words {
        if word == "--full" {
            limit = None;
        } else if let Some(number) = word.strip_prefix("--limit=") {
            limit = Some(python_int(number).map_or(DETAILS_LIMIT, |number| {
                usize::try_from(number).map_or(DETAILS_MIN_LIMIT, |n| n.max(DETAILS_MIN_LIMIT))
            }));
        } else {
            rest.push(word.as_str());
        }
    }
    let target = rest
        .first()
        .map_or_else(|| "recent".to_owned(), |target| target.to_lowercase());
    let reference = rest.get(1).copied().unwrap_or_default();
    let found = match target.as_str() {
        "recent" | "last" => last_detail(session),
        "tool" | "tools" | "tool_call" => {
            select(&tools(session), reference, tool_key).map(tool_detail)
        }
        "thinking" | "thought" => select(&thinking(session), reference, |text| {
            text.split_whitespace()
                .collect::<Vec<_>>()
                .join(" ")
                .chars()
                .take(40)
                .collect()
        })
        .map(|text| thinking_detail(text)),
        "artifact" | "artifacts" => select(&artifacts(session), reference, |artifact| {
            artifact_key(artifact).to_owned()
        })
        .map(artifact_detail),
        "error" | "errors" => select(
            &session.errors.iter().collect::<Vec<_>>(),
            reference,
            |error| {
                if error.code.is_empty() {
                    error.text.clone()
                } else {
                    error.code.clone()
                }
            },
        )
        .map(error_detail),
        "diagnostic" | "diagnostics" => select(
            &session.diagnostics.iter().collect::<Vec<_>>(),
            reference,
            |diagnostic| diagnostic.source_type.clone(),
        )
        .map(diagnostic_detail),
        _ => return (DETAILS_USAGE.to_owned(), CommandLevel::Error),
    };
    match found {
        None => (format!("No {target} details found."), CommandLevel::Info),
        Some((heading, body)) => (
            format!("{heading}\n{}", fenced(&bounded(&body, limit))),
            CommandLevel::Info,
        ),
    }
}

/// A number as Python's `int()` reads one: blanks around it, a sign, single
/// underscores between digits. Too large saturates.
fn python_int(text: &str) -> Option<i64> {
    let text = text.trim();
    let (negative, digits) = match text.strip_prefix('-') {
        Some(rest) => (true, rest),
        None => (false, text.strip_prefix('+').unwrap_or(text)),
    };
    let well_formed = !digits.is_empty()
        && !digits.starts_with('_')
        && !digits.ends_with('_')
        && !digits.contains("__")
        && digits.chars().all(|c| c.is_ascii_digit() || c == '_');
    if !well_formed {
        return None;
    }
    let value = digits
        .bytes()
        .filter(u8::is_ascii_digit)
        .fold(0_i64, |value, digit| {
            value
                .saturating_mul(10)
                .saturating_add(i64::from(digit - b'0'))
        });
    Some(if negative { -value } else { value })
}

/// The newest of: an error notice; an artifact; a tool call or thinking
/// step, from the newest reply that has one.
fn last_detail(session: &Session) -> Option<(String, String)> {
    if let Some(error) = session.errors.last() {
        return Some(error_detail(error));
    }
    if let Some(artifact) = artifacts(session).last() {
        return Some(artifact_detail(artifact));
    }
    replies(session).rev().find_map(|message| {
        message.steps.iter().rev().find_map(|step| match step {
            Step::Tool(tool) => Some(tool_detail(tool)),
            Step::Thinking(text) => Some(thinking_detail(text)),
            _ => None,
        })
    })
}

fn replies(session: &Session) -> impl DoubleEndedIterator<Item = &AssistantMessage> {
    session.transcript.iter().filter_map(|entry| match entry {
        Entry::Assistant(message) => Some(message),
        _ => None,
    })
}

fn tools(session: &Session) -> Vec<&ToolStep> {
    replies(session)
        .flat_map(|message| &message.steps)
        .filter_map(|step| match step {
            Step::Tool(tool) => Some(&**tool),
            _ => None,
        })
        .collect()
}

fn thinking(session: &Session) -> Vec<&String> {
    replies(session)
        .flat_map(|message| &message.steps)
        .filter_map(|step| match step {
            Step::Thinking(text) => Some(text),
            _ => None,
        })
        .collect()
}

/// The session's artifacts and those of its tool calls, oldest first, each
/// path once (at its newest), as the Python client's
/// `collect_recent_artifacts` lists them.
fn artifacts(session: &Session) -> Vec<&Artifact> {
    let mut seen = HashSet::new();
    let mut newest_first = Vec::new();
    let from_tools = replies(session).rev().flat_map(|message| {
        message.steps.iter().rev().flat_map(|step| match step {
            Step::Tool(tool) => tool.artifacts.iter().rev().collect::<Vec<_>>(),
            _ => Vec::new(),
        })
    });
    for artifact in session.artifacts.iter().rev().chain(from_tools) {
        let key = artifact_key(artifact);
        if !key.is_empty() && seen.insert(key) {
            newest_first.push(artifact);
        }
    }
    newest_first.reverse();
    newest_first
}

/// An artifact known by its path only.
fn by_path(path: &str) -> Artifact {
    Artifact {
        path: path.to_owned(),
        name: last_segment(path),
        ..Artifact::default()
    }
}

fn last_segment(path: &str) -> String {
    path.rsplit(['/', '\\'])
        .next()
        .unwrap_or_default()
        .to_owned()
}

fn artifact_key(artifact: &Artifact) -> &str {
    if artifact.path.is_empty() {
        &artifact.name
    } else {
        &artifact.path
    }
}

fn tool_key(tool: &ToolStep) -> String {
    if tool.id.is_empty() {
        tool.name.clone()
    } else {
        tool.id.clone()
    }
}

/// The Python client's `_select_by_ref`: the newest without a ref; a
/// 1-based index from the oldest, or a negative one from the newest (`0`
/// selects nothing); else the newest whose key starts with or contains the
/// ref, case folded.
fn select<'a, T>(items: &[&'a T], reference: &str, key: impl Fn(&T) -> String) -> Option<&'a T> {
    if reference.is_empty() {
        return items.last().copied();
    }
    if let Ok(index) = reference.parse::<i64>() {
        let count = i64::try_from(items.len()).ok()?;
        let at = match index {
            0 => return None,
            positive if positive > 0 => positive - 1,
            negative => count + negative,
        };
        return usize::try_from(at)
            .ok()
            .and_then(|at| items.get(at))
            .copied();
    }
    let wanted = reference.to_lowercase();
    items
        .iter()
        .rev()
        .find(|item| key(item).to_lowercase().contains(&wanted))
        .copied()
}

fn tool_detail(tool: &ToolStep) -> (String, String) {
    let name = if tool.name.is_empty() {
        "tool"
    } else {
        &tool.name
    };
    let status = status_word(tool.status);
    let mut rows = vec![
        ("ID", tool.id.clone()),
        ("Name", tool.name.clone()),
        ("Status", status.to_owned()),
        ("Arguments", json(&Value::Object(tool.args.clone()))),
        ("Result", payload_text(&tool.result)),
    ];
    if !tool.artifacts.is_empty() {
        let listed: Vec<&str> = tool.artifacts.iter().map(artifact_key).collect();
        rows.push(("Artifacts", listed.join(", ")));
    }
    // The heading is read as markdown: the name goes in a code span, which
    // takes everything up to the next backtick as written.
    let name = name.replace('`', "");
    (format!("Tool details: `{name}` ({status})"), aligned(&rows))
}

/// The wire word for a tool call's status, as the Python client keeps it.
const fn status_word(status: ToolStatus) -> &'static str {
    match status {
        ToolStatus::Pending => "pending",
        ToolStatus::Running => "running",
        ToolStatus::Success => "success",
        ToolStatus::Error => "error",
        ToolStatus::Cancelled => "cancelled",
    }
}

/// An error notice as the Python client shows it (its timestamp aside,
/// which this client does not keep).
fn error_detail(error: &ErrorNotice) -> (String, String) {
    let payload = Value::Object(Map::from_iter([
        ("code".to_owned(), Value::from(error.code.as_str())),
        ("content".to_owned(), Value::from(error.text.as_str())),
        ("details".to_owned(), Value::Object(error.details.clone())),
    ]));
    ("Error details".to_owned(), json(&payload))
}

/// An event this client did not know or could not read.
fn diagnostic_detail(diagnostic: &Diagnostic) -> (String, String) {
    let payload = Value::Object(Map::from_iter([
        (
            "message".to_owned(),
            Value::from(diagnostic.message.as_str()),
        ),
        (
            "payload".to_owned(),
            Value::Object(diagnostic.payload.clone()),
        ),
        (
            "source_type".to_owned(),
            Value::from(diagnostic.source_type.as_str()),
        ),
    ]));
    ("Diagnostic details".to_owned(), json(&payload))
}

fn thinking_detail(text: &str) -> (String, String) {
    let body = if text.is_empty() { "(empty)" } else { text };
    ("Thinking details".to_owned(), body.to_owned())
}

fn artifact_detail(artifact: &Artifact) -> (String, String) {
    let rows = [
        ("Name", artifact.name.clone()),
        ("Path", artifact.path.clone()),
        ("MIME", artifact.mime_type.clone()),
        (
            "Size",
            artifact
                .size_bytes
                .map(|bytes| size(u64::try_from(bytes).unwrap_or(0)))
                .unwrap_or_default(),
        ),
    ];
    ("Artifact details".to_owned(), aligned(&rows))
}

/// `label  value` rows aligned on the widest label; a value of several
/// lines keeps its later lines under its first.
pub(super) fn aligned(rows: &[(&str, String)]) -> String {
    let width = rows.iter().map(|(label, _)| label.len()).max().unwrap_or(0);
    let indent = " ".repeat(width + 4);
    rows.iter()
        .map(|(label, value)| {
            let value = value.replace('\n', &format!("\n{indent}"));
            format!("  {label:<width$}  {value}")
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// A result as text: a string as it is, anything else as JSON.
fn payload_text(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => json(other),
    }
}

/// Indented JSON with sorted keys, as the Python client writes it.
fn json(value: &Value) -> String {
    serde_json::to_string_pretty(&crate::config::sorted(value.clone()))
        .unwrap_or_else(|_| value.to_string())
}

/// At most `limit` characters, cut where the Python client cuts.
fn bounded(text: &str, limit: Option<usize>) -> String {
    match limit {
        Some(limit) if text.chars().count() > limit => {
            let kept: String = text.chars().take(limit.saturating_sub(24)).collect();
            format!("{}\n... truncated ...", kept.trim_end())
        }
        _ => text.to_owned(),
    }
}

/// The body in a fence longer than any run of backticks in it, so nothing
/// in a payload is read as markdown.
pub(super) fn fenced(body: &str) -> String {
    let longest = body
        .split(|character| character != '`')
        .map(str::len)
        .max()
        .unwrap_or(0);
    let fence = "`".repeat(longest.max(2) + 1);
    format!("{fence}\n{body}\n{fence}")
}
