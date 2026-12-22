//! State hints a command result carries (`data.state`): what changed on the
//! backend that the session should show.
//!
//! Read as the Python client's `form_contract.apply_state_hints` reads them:
//! the known keys in a fixed order, unknown keys and shapes it does not
//! expect ignored. Names shown on screen are cleaned (D54); a thread id is
//! kept exact, it is sent back.

use serde_json::Value;

use crate::form::text;
use crate::pytext::{self, truthy};
use crate::text::sanitize;

/// One thing the session should update after a command.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Hint {
    /// The thread's model is now this one (the status bar's model label).
    Model(String),
    /// The thread's reasoning setting: on or off, and the effort it runs at
    /// (may be empty).
    Reasoning { enabled: bool, effort: String },
    /// Open this thread: load its history, name it in the bar, and send the
    /// next message to it. `label` is its title when the server gave one.
    SwitchThread {
        thread_id: String,
        label: Option<String>,
    },
    /// The current thread's title is now this one.
    ThreadLabel(String),
    /// The current thread's metadata changed (pinned, for one): refetch it.
    ThreadMetadataUpdated,
    /// The current thread's context changed (cleared, pruned, compacted):
    /// refetch its context figures.
    ThreadContextUpdated,
}

/// The hints in `state`, which is `data.state` of a successful command
/// result (pass `&data["state"]`; a missing key reads as null and gives
/// none). In the order Python applies them: model, reasoning, thread
/// switch, label, then the two refresh flags.
///
/// ```
/// # use nym_core::hints::{self, Hint};
/// let data = serde_json::json!({"state": {"model": " opus ", "something_new": 1}});
/// assert_eq!(hints::from_state(&data["state"]), vec![Hint::Model("opus".into())]);
/// ```
#[must_use]
pub fn from_state(state: &Value) -> Vec<Hint> {
    let mut hints = Vec::new();
    let Some(state) = state.as_object() else {
        return hints;
    };
    let shown = |value: &str| sanitize(value).into_owned();
    let model = pytext::strip(text(state.get("model")));
    if !model.is_empty() {
        hints.push(Hint::Model(shown(model)));
    }
    if let Some(reasoning) = state.get("reasoning").and_then(Value::as_object) {
        hints.push(Hint::Reasoning {
            enabled: reasoning.get("enabled").is_some_and(truthy),
            effort: shown(text(reasoning.get("effort"))),
        });
    }
    if let Some(switch) = state.get("switch_thread").and_then(Value::as_object) {
        let thread_id = pytext::strip(text(switch.get("thread_id")));
        if !thread_id.is_empty() {
            let label = pytext::strip(text(switch.get("thread_label")));
            hints.push(Hint::SwitchThread {
                thread_id: thread_id.to_owned(),
                label: (!label.is_empty()).then(|| shown(label)),
            });
        }
    }
    let label = pytext::strip(text(state.get("thread_label")));
    if !label.is_empty() {
        hints.push(Hint::ThreadLabel(shown(label)));
    }
    if state.get("thread_metadata_updated").is_some_and(truthy) {
        hints.push(Hint::ThreadMetadataUpdated);
    }
    if state.get("thread_context_updated").is_some_and(truthy) {
        hints.push(Hint::ThreadContextUpdated);
    }
    hints
}
