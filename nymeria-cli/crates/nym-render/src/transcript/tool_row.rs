//! One tool call as one row: `❖ name(args) 1.2s -> result [artifact: x]`.
//!
//! A port of the Python client's `rendering/tool_rows.py`
//! (`format_tool_row_segments`) and `rich_repl.py` (`render_tool_row`,
//! `_tool_segment_style`), measured in columns. JSON previews keep
//! non-ASCII text as typed (deviation D10) and are cleaned like every
//! other preview.

use std::time::Duration;

use nym_core::pyjson;
use nym_core::row::{Attrs, Row, Span, Style};
use nym_core::state::{Artifact, ToolStatus, ToolStep};
use nym_core::text;
use serde_json::Value;

use super::TranscriptCtx;
use crate::plain::{collapse, fit_row, truncate};

const ARGS_LIMIT: usize = 80;
const ARG_VALUE_LIMIT: usize = 40;
const RESULT_LIMIT: usize = 120;
const ARROW: &str = " -> ";

/// What a segment is, for its style.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Part {
    Marker,
    Name,
    Args,
    Status,
    Duration,
    Result,
    Artifact,
}

/// The row for `tool`. `now` shows the elapsed time on a running row.
pub(crate) fn tool_row(tool: &ToolStep, ctx: &TranscriptCtx<'_>, now: Option<Duration>) -> Row {
    let width = ctx.render.width.max(1);
    let mut spans = vec![Span::plain("  ")];
    for (part, piece) in segments(tool, width.saturating_sub(2).max(1), ctx, now) {
        spans.push(Span::styled(piece, style(part, tool.status, ctx)));
    }
    fit_row(spans, width)
}

fn segments(
    tool: &ToolStep,
    width: usize,
    ctx: &TranscriptCtx<'_>,
    now: Option<Duration>,
) -> Vec<(Part, String)> {
    let name = collapse(&tool.name);
    let name = truncate(
        if name.is_empty() { "tool" } else { &name },
        (width / 4).max(8),
    );
    let marker = marker(tool.status, ctx);
    let mut args = args_preview(&tool.args);
    let mut result = result_preview(&tool.result);
    let status = status_label(tool.status);
    let duration = if tool.status == ToolStatus::Running {
        match (tool.started, now) {
            (Some(started), Some(now)) => elapsed(started, now),
            _ => String::new(),
        }
    } else {
        match (tool.duration_ms, tool.started, tool.ended) {
            (Some(ms), _, _) => from_ms(ms),
            (None, Some(started), Some(ended)) => elapsed(started, ended),
            _ => String::new(),
        }
    };
    let artifacts = artifacts_preview(&tool.artifacts)
        .map(|preview| truncate(&preview, (width / 4).max(10)))
        .unwrap_or_default();

    let head = format!("{marker} {name}");
    let status_part = spaced(status);
    let duration_part = spaced(&duration);
    let artifact_part = spaced(&artifacts);
    let fixed = text::width(&head)
        + if args.is_empty() { 0 } else { 2 }
        + text::width(&status_part)
        + text::width(&duration_part)
        + text::width(&artifact_part)
        + if result.is_empty() { 0 } else { ARROW.len() };
    let dynamic = width.saturating_sub(fixed).max(8);
    match (args.is_empty(), result.is_empty()) {
        (false, false) => {
            let args_need = text::width(&args);
            let result_need = text::width(&result);
            if args_need + result_need > dynamic {
                // Split the budget, the shorter side giving up its slack.
                let half = dynamic / 2;
                let args_width = if args_need <= half {
                    args_need
                } else if result_need <= half {
                    dynamic - result_need
                } else {
                    half
                }
                .min(ARGS_LIMIT);
                let result_width = dynamic.saturating_sub(args_width).max(8);
                args = truncate(&args, args_width.max(8));
                result = truncate(&result, result_width);
            }
        }
        (true, false) => result = truncate(&result, dynamic),
        (false, true) => args = truncate(&args, dynamic),
        (true, true) => {}
    }

    let mut out = vec![(Part::Marker, marker), (Part::Name, format!(" {name}"))];
    if !args.is_empty() {
        out.push((Part::Args, format!("({args})")));
    }
    if !status_part.is_empty() {
        out.push((Part::Status, status_part));
    }
    if !duration_part.is_empty() {
        out.push((Part::Duration, duration_part));
    }
    if !result.is_empty() {
        out.push((Part::Result, format!("{ARROW}{result}")));
    }
    if !artifact_part.is_empty() {
        out.push((Part::Artifact, artifact_part));
    }
    out
}

fn spaced(piece: &str) -> String {
    if piece.is_empty() {
        String::new()
    } else {
        format!(" {piece}")
    }
}

/// Unicode: the hollow running icon while in flight, `!` when cancelled,
/// the configured icon otherwise. ASCII: `x` for an error, `!` when
/// cancelled, `-` otherwise.
fn marker(status: ToolStatus, ctx: &TranscriptCtx<'_>) -> String {
    if !ctx.render.caps.unicode {
        return match status {
            ToolStatus::Error => "x",
            ToolStatus::Cancelled => "!",
            _ => "-",
        }
        .to_owned();
    }
    match status {
        ToolStatus::Cancelled => "!".to_owned(),
        ToolStatus::Running | ToolStatus::Pending => "✧".to_owned(),
        _ => {
            let icon = collapse(&ctx.options.tool_icon);
            if icon.is_empty() {
                "❖".to_owned()
            } else {
                icon
            }
        }
    }
}

/// A success carries no word: the marker and the duration say it.
fn status_label(status: ToolStatus) -> &'static str {
    match status {
        ToolStatus::Success => "",
        ToolStatus::Pending => "pending",
        ToolStatus::Running => "running",
        ToolStatus::Error => "error",
        ToolStatus::Cancelled => "cancelled",
    }
}

fn style(part: Part, status: ToolStatus, ctx: &TranscriptCtx<'_>) -> Style {
    let theme = ctx.render.theme;
    let error = status == ToolStatus::Error;
    match part {
        Part::Marker if error => Style::fg(theme.error),
        Part::Marker if status == ToolStatus::Cancelled => Style::fg(theme.diagnostic),
        Part::Marker => Style::fg(theme.tool_icon),
        Part::Name if error => Style::fg(theme.error).attr(Attrs::BOLD),
        Part::Name => Style::fg(theme.tool).attr(Attrs::BOLD),
        Part::Status if error => Style::fg(theme.error),
        Part::Artifact => Style::fg(theme.artifact),
        Part::Status | Part::Args | Part::Duration | Part::Result => Style::fg(theme.diagnostic),
    }
}

/// `key=value, ...`: each value cut to 40 columns, the whole to 80.
fn args_preview(args: &nym_core::event::JsonMap) -> String {
    let parts: Vec<String> = args
        .iter()
        .map(|(key, value)| {
            format!(
                "{}={}",
                collapse(key),
                truncate(&argument(value), ARG_VALUE_LIMIT)
            )
        })
        .collect();
    if parts.is_empty() {
        return String::new();
    }
    truncate(&parts.join(", "), ARGS_LIMIT)
}

/// A string bare when it is one plain token, else quoted as JSON.
fn argument(value: &Value) -> String {
    match value {
        Value::String(raw) => {
            let folded = collapse(raw);
            let plain = !folded.is_empty()
                && folded
                    .chars()
                    .all(|c| c.is_ascii_alphanumeric() || "_./:-".contains(c));
            if plain {
                folded
            } else {
                pyjson::dumps(&Value::String(folded))
            }
        }
        other => stringify(other),
    }
}

fn result_preview(result: &Value) -> String {
    match result {
        Value::Null => String::new(),
        Value::String(raw) if raw.is_empty() => String::new(),
        other => truncate(&stringify(other), RESULT_LIMIT),
    }
}

/// A string folded to one row; anything else as JSON with sorted keys,
/// cleaned (JSON escapes C0 controls but not the rest), a line break the
/// cleaning makes of a separator read as a space.
fn stringify(value: &Value) -> String {
    match value {
        Value::String(raw) => collapse(raw),
        other => text::sanitize(&pyjson::dumps(&sorted(other))).replace(['\n', '\t'], " "),
    }
}

/// `value` with every object's keys in code point order (`sort_keys`).
fn sorted(value: &Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut entries: Vec<(&String, &Value)> = map.iter().collect();
            entries.sort_by_key(|(key, _)| *key);
            Value::Object(
                entries
                    .into_iter()
                    .map(|(key, value)| (key.clone(), sorted(value)))
                    .collect(),
            )
        }
        Value::Array(items) => Value::Array(items.iter().map(sorted).collect()),
        other => other.clone(),
    }
}

fn artifacts_preview(artifacts: &[Artifact]) -> Option<String> {
    let first = artifacts.first()?;
    let label = [first.name.as_str(), first.path.as_str()]
        .into_iter()
        .map(collapse)
        .find(|label| !label.is_empty())
        .unwrap_or_else(|| "artifact".to_owned());
    Some(match artifacts.len() {
        1 => format!("[artifact: {label}]"),
        count => format!("[artifacts: {label} +{}]", count - 1),
    })
}

/// A server-measured duration: `840ms`, `4.2s`, `12s`.
fn from_ms(ms: i64) -> String {
    if ms < 0 {
        return String::new();
    }
    if ms < 1000 {
        return format!("{ms}ms");
    }
    seconds(ms as f64 / 1000.0)
}

/// A duration between two client clock readings.
fn elapsed(started: Duration, ended: Duration) -> String {
    let Some(span) = ended.checked_sub(started) else {
        return String::new();
    };
    let secs = span.as_secs_f64();
    if secs < 1.0 {
        return format!("{:.0}ms", secs * 1000.0);
    }
    seconds(secs)
}

fn seconds(secs: f64) -> String {
    if secs < 10.0 {
        format!("{secs:.1}s")
    } else {
        format!("{secs:.0}s")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn durations_read_like_the_python_client() {
        assert_eq!(from_ms(117), "117ms");
        assert_eq!(from_ms(4_250), "4.2s", "half to even, as Python formats");
        assert_eq!(from_ms(12_500), "12s");
        assert_eq!(from_ms(-1), "");
        assert_eq!(
            elapsed(Duration::from_millis(500), Duration::from_millis(1_740)),
            "1.2s"
        );
        assert_eq!(elapsed(Duration::from_secs(2), Duration::from_secs(1)), "");
    }

    #[test]
    fn arguments_are_bare_tokens_or_json() {
        assert_eq!(argument(&Value::from("src/main.rs")), "src/main.rs");
        assert_eq!(argument(&Value::from("two words")), "\"two words\"");
        assert_eq!(argument(&Value::from("")), "\"\"");
        assert_eq!(argument(&Value::from("日本")), "\"日本\"", "as typed (D10)");
        let nested: Value = serde_json::from_str(r#"{"b": 1, "a": [true, null]}"#).unwrap();
        assert_eq!(argument(&nested), r#"{"a": [true, null], "b": 1}"#);
    }

    #[test]
    fn previews_drop_what_a_terminal_would_act_on() {
        let hostile = Value::from("ok\u{1b}[2J\u{202e}done\r\nnext");
        assert_eq!(result_preview(&hostile), "okdone next");
        let nested = serde_json::json!({"k": "a\u{202e}b\u{2028}c\u{9b}31md", "e": "\u{1b}"});
        assert_eq!(
            result_preview(&nested),
            r#"{"e": "\u001b", "k": "ab cd"}"#,
            "JSON escapes ESC as text; a separator reads as a space"
        );
    }
}
