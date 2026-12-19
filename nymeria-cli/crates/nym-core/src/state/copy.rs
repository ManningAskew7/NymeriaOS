//! The words of the notices the reducer writes, ported from the Python
//! reducer and the shared formatters it imports (`sse_consumer.py`:
//! `fallback_hold_phrase`, `format_provider_fallback_message`,
//! `format_fallback_hold_reclaimed_message`).

use serde_json::Value;

use crate::event::{JsonMap, py_strip, text};

/// Longest "Picked up mid-turn: ..." notice, in characters.
const QUEUED_INPUT_NOTICE_CHARS: usize = 160;

/// How long a fallback hold lasts, in words.
#[must_use]
pub fn hold_phrase(hold_seconds: Option<i64>, permanent: bool) -> String {
    if permanent {
        return "until reverted".to_owned();
    }
    let seconds = hold_seconds.unwrap_or(0);
    if seconds <= 0 {
        "for this turn".to_owned()
    } else if seconds % 3600 == 0 {
        let hours = seconds / 3600;
        format!("for {hours} hour{}", if hours == 1 { "" } else { "s" })
    } else if seconds >= 60 {
        format!("for {} min", seconds / 60)
    } else {
        format!("for {seconds}s")
    }
}

/// The line for an applied model switch (`provider_fallback`).
#[must_use]
pub fn provider_fallback(
    from_model: &str,
    to_model: &str,
    hold_seconds: Option<i64>,
    permanent: bool,
    reason: &str,
    http_status: Option<i64>,
    rewound: bool,
) -> String {
    let target = or(to_model, "the fallback model");
    let hold = hold_phrase(hold_seconds, permanent);
    let superseded = if rewound {
        " Partial output already shown was superseded."
    } else {
        ""
    };
    if reason == "refusal" {
        let source = or(from_model, "The model");
        return format!(
            "{source} refused this turn (safety classifier, not an error); switched to {target} {hold}. \
             Revert with /fallback revert.{superseded}"
        );
    }
    let mut detail = or(reason, "provider error").to_owned();
    if let Some(status) = http_status.filter(|status| *status != 0) {
        detail = format!("{detail}, HTTP {status}");
    }
    format!(
        "Switched to fallback {target} {hold} ({detail}). Revert with /fallback revert.{superseded}"
    )
}

/// The line for a primary model answering again (`fallback_hold_reclaimed`).
#[must_use]
pub fn hold_reclaimed(
    outcome: &str,
    from_model: &str,
    to_model: &str,
    expires_at: &str,
    permanent: bool,
) -> String {
    let primary = or(to_model, "The primary model");
    let held = or(from_model, "the fallback model");
    if outcome == "ended" {
        return format!(
            "{primary} is answering again: the fallback hold ended and this thread is back on it (was on {held})."
        );
    }
    let stays = if permanent {
        "until reverted".to_owned()
    } else {
        utc_clock(expires_at).map_or_else(
            || "until its hold ends".to_owned(),
            |clock| format!("until {clock}"),
        )
    };
    format!(
        "{primary} is answering again. This thread stays on {held} {stays}; switch back with /fallback revert."
    )
}

/// The line for a provider retry. The Python client prints the literal
/// `None` when the payload has no retry budget; this prints the attempt
/// alone instead (deviation D52).
#[must_use]
pub fn provider_retry(
    model: &str,
    attempt: Option<i64>,
    max_retries: Option<i64>,
    reason: &str,
) -> String {
    let model = or(model, "the model");
    let attempt = match (attempt.filter(|attempt| *attempt != 0), max_retries) {
        (Some(attempt), Some(max)) => format!(" ({attempt}/{max})"),
        (Some(attempt), None) => format!(" ({attempt})"),
        (None, _) => String::new(),
    };
    format!(
        "Retrying {model}{attempt}: {}.",
        or(reason, "transient provider error")
    )
}

/// The marker that opens an autonomous turn.
#[must_use]
pub fn autonomous_started(prompt: &str, todo_id: &str) -> String {
    let label = if todo_id.is_empty() {
        "Autonomous task started"
    } else {
        "Autonomous TODO started"
    };
    let words: Vec<&str> = prompt
        .split(|c: char| is_py_space(c))
        .filter(|word| !word.is_empty())
        .collect();
    let collapsed = words.join(" ");
    let mut summary = collapsed.as_str();
    let todo_prefix = format!("Work on TODO {todo_id}:");
    if !todo_id.is_empty() && summary.starts_with(&todo_prefix) {
        summary = py_strip(&summary[todo_prefix.len()..]);
    } else if let Some((_, tail)) = summary
        .starts_with("Work on TODO ")
        .then(|| summary.split_once(':'))
        .flatten()
        .filter(|(_, tail)| !py_strip(tail).is_empty())
    {
        summary = py_strip(tail);
    }
    if summary.is_empty() {
        format!("{label}.")
    } else {
        format!("{label}: {summary}")
    }
}

/// The marker for something other than a user message that a running turn
/// absorbed: the first line of its text (one pair of surrounding brackets
/// removed), else its label, capped at 160 characters.
#[must_use]
pub fn queued_input(prompt: &JsonMap) -> String {
    let body = truthy_text(prompt.get("text"));
    let body = py_strip(&body);
    let mut first_line = py_strip(body.split(is_py_line_break).next().unwrap_or(""));
    if first_line.starts_with('[') && first_line.ends_with(']') && first_line.len() >= 2 {
        first_line = py_strip(&first_line[1..first_line.len() - 1]);
    }
    let summary = if first_line.is_empty() {
        let label = truthy_text(prompt.get("source_label"));
        let source = truthy_text(prompt.get("source"));
        [label, source]
            .into_iter()
            .find(|text| !text.is_empty())
            .unwrap_or_else(|| "queued input".to_owned())
    } else {
        first_line.to_owned()
    };
    let content = format!("Picked up mid-turn: {summary}");
    if content.chars().count() <= QUEUED_INPUT_NOTICE_CHARS {
        return content;
    }
    let cut: String = content
        .chars()
        .take(QUEUED_INPUT_NOTICE_CHARS - 3)
        .collect();
    format!("{}...", cut.trim_end_matches(|c: char| is_py_space(c)))
}

/// Python's `str(x or "")`: a falsy value is "", anything else its text.
#[must_use]
pub fn truthy_text(value: Option<&Value>) -> String {
    match value {
        None | Some(Value::Null | Value::Bool(false)) => String::new(),
        Some(Value::Number(number)) if number.as_f64() == Some(0.0) => String::new(),
        Some(Value::Array(items)) if items.is_empty() => String::new(),
        Some(Value::Object(map)) if map.is_empty() => String::new(),
        other => text(other),
    }
}

fn or<'a>(text: &'a str, default: &'a str) -> &'a str {
    if text.is_empty() { default } else { text }
}

fn is_py_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// The characters Python's `str.splitlines()` breaks on.
fn is_py_line_break(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r'
            | '\u{b}'
            | '\u{c}'
            | '\u{1c}'
            | '\u{1d}'
            | '\u{1e}'
            | '\u{85}'
            | '\u{2028}'
            | '\u{2029}'
    )
}

/// `HH:MM UTC` of an ISO-8601 time (`Z`, an offset, or none for UTC), as
/// Python's `datetime.fromisoformat` reads the shapes the server writes;
/// `None` when it does not parse.
fn utc_clock(iso: &str) -> Option<String> {
    let iso = iso.replace('Z', "+00:00");
    let date_len = 10;
    let date = iso.get(..date_len)?;
    let bytes = date.as_bytes();
    let date_ok = bytes.iter().enumerate().all(|(i, b)| {
        if i == 4 || i == 7 {
            *b == b'-'
        } else {
            b.is_ascii_digit()
        }
    });
    if !date_ok {
        return None;
    }
    let rest = &iso[date_len..];
    if rest.is_empty() {
        return Some("00:00 UTC".to_owned());
    }
    // One separator character, then the time and an optional offset.
    let mut chars = rest.chars();
    chars.next()?;
    let rest = chars.as_str();
    let offset_at = rest.find(['+', '-']).unwrap_or(rest.len());
    let (time, offset) = rest.split_at(offset_at);
    let mut fields = time.split(':');
    let hour = two_digits(fields.next()?, 23)?;
    let minute = fields
        .next()
        .map_or(Some(0), |field| two_digits(field, 59))?;
    if let Some(second) = fields.next() {
        let whole = second.split('.').next()?;
        two_digits(whole, 59)?;
    }
    if fields.next().is_some() {
        return None;
    }
    let offset_minutes = if offset.is_empty() {
        0
    } else {
        let sign = if offset.starts_with('-') { -1 } else { 1 };
        let digits: String = offset[1..].chars().filter(|c| *c != ':').collect();
        let hours = two_digits(digits.get(..2)?, 23)?;
        let minutes = match digits.get(2..4) {
            Some(minutes) => two_digits(minutes, 59)?,
            None => 0,
        };
        sign * (hours * 60 + minutes)
    };
    let utc = (hour * 60 + minute - offset_minutes).rem_euclid(24 * 60);
    Some(format!("{:02}:{:02} UTC", utc / 60, utc % 60))
}

fn two_digits(field: &str, max: i64) -> Option<i64> {
    if field.len() != 2 || !field.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    field.parse().ok().filter(|value| *value <= max)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn hold_phrases_and_fallback_lines_match_sse_consumer() {
        assert_eq!(hold_phrase(None, false), "for this turn");
        assert_eq!(hold_phrase(Some(7200), false), "for 2 hours");
        assert_eq!(hold_phrase(Some(3600), false), "for 1 hour");
        assert_eq!(hold_phrase(Some(90), false), "for 1 min");
        assert_eq!(hold_phrase(Some(30), false), "for 30s");
        assert_eq!(hold_phrase(Some(30), true), "until reverted");
        assert_eq!(
            provider_fallback("a", "b", Some(600), false, "", Some(529), true),
            "Switched to fallback b for 10 min (provider error, HTTP 529). Revert with /fallback revert. \
             Partial output already shown was superseded."
        );
        assert_eq!(
            provider_fallback("", "", None, false, "refusal", None, false),
            "The model refused this turn (safety classifier, not an error); switched to the fallback model \
             for this turn. Revert with /fallback revert."
        );
    }

    #[test]
    fn reclaim_line_reads_the_expiry_in_utc() {
        assert_eq!(
            hold_reclaimed("offered", "f", "p", "2026-12-19T10:05:00+10:00", false),
            "p is answering again. This thread stays on f until 00:05 UTC; switch back with /fallback revert."
        );
        assert_eq!(
            hold_reclaimed("offered", "", "", "garbage", false),
            "The primary model is answering again. This thread stays on the fallback model until its hold \
             ends; switch back with /fallback revert."
        );
        assert_eq!(
            utc_clock("2026-12-19T23:30:59.123Z").as_deref(),
            Some("23:30 UTC")
        );
        assert_eq!(
            utc_clock("2026-12-19 01:00-02:30").as_deref(),
            Some("03:30 UTC")
        );
        assert_eq!(utc_clock("2026-12-19T23:30Z").as_deref(), Some("23:30 UTC"));
        assert_eq!(utc_clock("2026-12-19T25:00"), None);
    }

    #[test]
    fn autonomous_and_queued_markers_summarize_their_prompt() {
        assert_eq!(
            autonomous_started("Work on TODO 7:  tidy\n the  logs", "7"),
            "Autonomous TODO started: tidy the logs"
        );
        assert_eq!(
            autonomous_started("Work on TODO 9: x", ""),
            "Autonomous task started: x"
        );
        assert_eq!(autonomous_started("  ", ""), "Autonomous task started.");
        assert_eq!(
            queued_input(
                &json!({"text": "[Job 4 finished]\nmore", "source": "job"})
                    .as_object()
                    .cloned()
                    .unwrap_or_default()
            ),
            "Picked up mid-turn: Job 4 finished"
        );
        assert_eq!(
            queued_input(
                &json!({"text": "", "source_label": "", "source": "thread_reply"})
                    .as_object()
                    .cloned()
                    .unwrap_or_default()
            ),
            "Picked up mid-turn: thread_reply"
        );
        // Python: content[:157].rstrip() + "..." (160 and 159 characters).
        let cut = |text: String| {
            queued_input(
                &json!({ "text": text })
                    .as_object()
                    .cloned()
                    .unwrap_or_default(),
            )
        };
        let long = cut("x ".repeat(200));
        assert_eq!(long.chars().count(), 160);
        assert!(long.ends_with("x x..."));
        let trimmed = cut(format!("z{}", "x ".repeat(200)));
        assert_eq!(
            trimmed.chars().count(),
            159,
            "the cut lands after a space, which goes"
        );
        assert!(trimmed.ends_with("x x..."));
    }

    #[test]
    fn retry_line_never_prints_a_missing_budget() {
        assert_eq!(
            provider_retry("m", Some(2), Some(5), ""),
            "Retrying m (2/5): transient provider error."
        );
        assert_eq!(
            provider_retry("", Some(2), None, "overloaded"),
            "Retrying the model (2): overloaded."
        );
        assert_eq!(
            provider_retry("", None, Some(5), ""),
            "Retrying the model: transient provider error."
        );
    }
}
