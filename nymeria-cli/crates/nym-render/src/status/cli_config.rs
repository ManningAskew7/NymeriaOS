//! An agent's look at the layout and its change of it, through the
//! `cli_config` commands of the feed (the Python client's `repl_runtime.py`
//! `_execute_cli_config_command`).

use std::fmt;

use nym_core::event::JsonMap;
use nym_core::pyjson::float_repr;
use nym_core::pytext;
use nym_core::text::{one_line, truncate};
use serde_json::{Value, json};

use super::layout::{
    Bar, DEFAULT_TOP, DEFAULT_TURN, EXTRA_SEGMENTS, SCRIPT_PREFIX, SegmentGroup, SegmentKey,
    SegmentRef, StatusBarLayout, ref_list,
};

/// An accepted `statusbar_set`: the layout to save and apply, and the
/// status notice to show once it is saved.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LayoutChange {
    pub layout: StatusBarLayout,
    /// `Agent set top bar: model tps`, at most 70 columns.
    pub notice: String,
}

/// Runs one agent-pushed `cli_config` command (`statusbar_get` or
/// `statusbar_set`) against `current`, the layout as `cli.json` holds it now
/// (the Python client reads the file again before a set, so a change the
/// other client saved meanwhile is kept). Returns the result body to POST
/// back to `/cli-config/{command_id}/result`, built as the Python client
/// builds it (`{"ok", "status", "data"}` or `{"ok", "status", "error"}`),
/// and, for an accepted set, the change to save and apply. If saving fails,
/// POST [`cli_config_save_failed`] instead and apply nothing.
///
/// A set is refused when `segments` is not a list, when any segment is a
/// `script:` ref (a pushed one would make this machine run a command every
/// few seconds; script segments are installed locally only), when the bar is
/// unknown, when it would hide the top bar, or when a segment does not
/// parse. An `off`, `none` or `hidden` segment alone hides the bar; an empty
/// list resets it to the default. Any other command type is an error result.
#[must_use]
pub fn cli_config_command(
    command_type: &str,
    args: &JsonMap,
    current: &StatusBarLayout,
) -> (Value, Option<LayoutChange>) {
    match command_type {
        "statusbar_get" => (success(current), None),
        "statusbar_set" => match statusbar_set(args, current) {
            Ok(change) => (success(&change.layout), Some(change)),
            Err(error) => (failure(&error), None),
        },
        other => {
            let named = if other.is_empty() { "(missing)" } else { other };
            (
                failure(&format!("Unknown cli_config command type: {named}")),
                None,
            )
        }
    }
}

/// The result body for an accepted set that could not be saved.
#[must_use]
pub fn cli_config_save_failed(error: &impl fmt::Display) -> Value {
    failure(&format!("Could not save the layout: {error}"))
}

fn statusbar_set(args: &JsonMap, current: &StatusBarLayout) -> Result<LayoutChange, String> {
    let Some(Value::Array(raw)) = args.get("segments") else {
        return Err("segments must be a list of segment refs".to_owned());
    };
    let segments: Vec<String> = raw.iter().map(py_str).collect();
    if segments
        .iter()
        .any(|segment| pytext::strip(segment).starts_with(SCRIPT_PREFIX))
    {
        return Err(
            "script: segments cannot be pushed remotely; add them locally with /statusbar set"
                .to_owned(),
        );
    }
    let bar = Bar::parse(&args.get("bar").map_or_else(String::new, py_str))?;
    let present: Vec<String> = segments
        .iter()
        .map(|segment| pytext::strip(segment).to_lowercase())
        .filter(|segment| !segment.is_empty())
        .collect();
    let off =
        matches!(present.as_slice(), [only] if ["off", "none", "hidden"].contains(&only.as_str()));
    if off && bar == Bar::Top {
        return Err(
            "The top bar cannot be hidden; send an empty segments list to reset it \
                    to the defaults instead."
                .to_owned(),
        );
    }
    let refs = if off {
        Vec::new()
    } else {
        segments
            .iter()
            .map(|segment| SegmentRef::parse(segment))
            .collect::<Result<Vec<_>, _>>()?
    };
    let mut layout = current.clone();
    if refs.is_empty() && !off {
        layout.reset(bar);
    } else {
        layout.set(bar, refs);
    }
    let label = bar.label();
    let summary = if segments.is_empty() {
        "defaults".to_owned()
    } else {
        segments.join(" ")
    };
    Ok(LayoutChange {
        layout,
        notice: truncate(&one_line(&format!("Agent set {label}: {summary}")), 70),
    })
}

/// Python's `str()` of a JSON value, which is how the Python client reads
/// every argument. Lists and objects come out as JSON text rather than
/// Python's repr; that only changes the wording of an error.
fn py_str(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Null => "None".to_owned(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        Value::Number(number) => match number.as_f64() {
            Some(float) if number.is_f64() => float_repr(float),
            _ => number.to_string(),
        },
        other => other.to_string(),
    }
}

/// Python's `_statusbar_layout_payload`, key for key, as a success body.
fn success(layout: &StatusBarLayout) -> Value {
    let names = |keys: &[SegmentKey]| keys.iter().map(|key| key.name()).collect::<Vec<_>>();
    let group = SegmentGroup::Context;
    json!({
        "ok": true,
        "status": "success",
        "data": {
            "top": layout.top.as_deref().map(ref_list),
            "under_prompt": ref_list(&layout.under),
            // None is the default summary line, [] hides it.
            "turn": layout.turn.as_deref().map(ref_list),
            "turn_default_segments": names(&DEFAULT_TURN),
            // Priority order: a narrow terminal drops from the end.
            "builtin_segments": names(&DEFAULT_TOP),
            "extra_segments": names(&EXTRA_SEGMENTS),
            "segment_groups": { group.name(): names(group.members()) },
        },
    })
}

fn failure(error: &str) -> Value {
    json!({"ok": false, "status": "error", "error": error})
}
