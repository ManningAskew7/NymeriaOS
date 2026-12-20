//! The payload builders against what the server sent (the recordings under
//! `conformance/cli/watch/`) and, for the prompts no recording holds yet,
//! the fields of the server's `public_entry` and resolved events.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

use nym_testkit::payloads::{
    assistant, fallback_prompt, fallback_prompt_resolved, hidden, history, hook_approval,
    hook_approval_resolved, message_added, mirrored, status, task_completed, task_started, turn,
    turn_attach, user,
};
use serde_json::{Value, json};

fn watch_dir(scenario: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../conformance/cli/watch")
        .join(scenario)
}

fn read(scenario: &str, name: &str) -> String {
    std::fs::read_to_string(watch_dir(scenario).join(name)).expect("a recorded file")
}

/// The payloads of a corpus JSONL file.
fn recorded(scenario: &str, name: &str) -> Vec<Value> {
    read(scenario, name)
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).expect("a line")["data"].clone())
        .collect()
}

fn recorded_event(scenario: &str, kind: &str) -> Value {
    recorded(scenario, "feed.jsonl")
        .into_iter()
        .find(|event| event["type"] == kind)
        .unwrap_or_else(|| panic!("{scenario} has a {kind}"))
}

/// A payload's keys; the feed's `timestamp` is left out (no client reads it).
fn keys(value: &Value) -> BTreeSet<String> {
    value
        .as_object()
        .expect("an object")
        .keys()
        .filter(|key| *key != "timestamp")
        .cloned()
        .collect()
}

fn names(list: &[&str]) -> BTreeSet<String> {
    list.iter().map(|name| (*name).to_owned()).collect()
}

#[test]
fn feed_builders_have_the_recorded_shapes() {
    let pairs = [
        (
            recorded_event("scheduled-task", "task_started"),
            task_started("t", "todo", "p"),
        ),
        (
            recorded_event("scheduled-task", "task_completed"),
            task_completed("t", "todo", "c"),
        ),
        (
            recorded_event("other-device-turn", "message_added"),
            message_added("t", "hi"),
        ),
        (
            recorded_event("scheduled-task", "response"),
            mirrored("t", "todo", 3, json!({"type": "response", "content": "x"})),
        ),
    ];
    for (recorded, built) in pairs {
        assert_eq!(keys(&built), keys(&recorded), "{}", recorded["type"]);
    }
    let mirrored = mirrored("t", "todo", 9, json!({"type": "response", "content": "x"}));
    assert_eq!(
        (
            &mirrored["thread_id"],
            &mirrored["task_id"],
            &mirrored["seq"]
        ),
        (&json!("t"), &json!("todo"), &json!(9))
    );
    let message = message_added("t", "hi");
    assert_eq!(
        (&message["role"], &message["task_id"]),
        (&json!("user"), &json!(""))
    );
}

#[test]
fn the_status_and_attach_frame_have_the_recorded_shapes() {
    for scenario in ["other-device-turn", "scheduled-task"] {
        let live: Value = serde_json::from_str(&read(scenario, "status.json")).unwrap();
        let kind = live["turn"]["holder_kind"].as_str().unwrap();
        let built = status("t", Some(turn("turn-1", "m-1", kind, "label")));
        assert_eq!(keys(&built), keys(&live), "{scenario}");
        assert_eq!(keys(&built["turn"]), keys(&live["turn"]), "{scenario}");
        assert_eq!(built["processing"], true);
        assert_eq!(
            built["turn"]["user_message_internal"], live["turn"]["user_message_internal"],
            "{scenario}"
        );
        let frame = recorded(scenario, "attach.jsonl").remove(0);
        let built = turn_attach("t", &turn("turn-1", "m-1", kind, ""));
        assert_eq!(keys(&built), keys(&frame), "{scenario}");
        assert_eq!(built["type"], "turn_attach");
        assert!(built.get("seq").is_none(), "the frame has no seq");
    }
    assert_eq!(status("t", None)["processing"], false);
    assert_eq!(turn("x", "m", "user", "")["source_label"], Value::Null);
}

#[test]
fn the_history_has_the_recorded_shape_with_positional_ids() {
    let recorded: Value = serde_json::from_str(&read("scheduled-task", "history.json")).unwrap();
    let messages = recorded["messages"].as_array().unwrap();
    // As recorded: two exchanges, then a task's hidden wakeup (its reply,
    // with tool steps, is past what the builders make).
    let built = history(
        "t",
        &[
            user("a", "m-1"),
            assistant("b"),
            user("c", "m-2"),
            assistant("d"),
            hidden("w-1"),
        ],
    );
    assert_eq!(keys(&built), keys(&recorded));
    let built_messages = built["messages"].as_array().unwrap();
    for (index, (built, recorded)) in built_messages.iter().zip(messages).enumerate() {
        assert_eq!(keys(built), keys(recorded), "entry {index}");
    }
    let ids: Vec<&str> = built_messages
        .iter()
        .map(|m| m["id"].as_str().unwrap())
        .collect();
    assert_eq!(ids, ["t-1", "t-2", "t-3", "t-4", "t-5"]);
    assert_eq!(built_messages[4]["hidden"], true);
}

#[test]
fn prompt_builders_carry_the_servers_fields() {
    // `core/hook_approvals.py::public_entry`, plus the event's type.
    let hook = names(&[
        "type",
        "record_id",
        "user_id",
        "thread_id",
        "hook_id",
        "hook_name",
        "tool_name",
        "tool_call_id",
        "tool_args_preview",
        "prompt",
        "is_autonomous",
        "created_at",
        "expires_at",
    ]);
    assert_eq!(keys(&hook_approval("t", "r", "bash", "{}")), hook);
    // `core/fallback_approvals.py::public_entry`.
    let swap = names(&[
        "type",
        "record_id",
        "kind",
        "user_id",
        "thread_id",
        "from_provider",
        "from_model",
        "to_provider",
        "to_model",
        "reason",
        "http_status",
        "timeout_seconds",
        "hold_options",
        "allow_permanent",
        "default_hold_seconds",
        "is_autonomous",
        "created_at",
        "expires_at",
    ]);
    assert_eq!(keys(&fallback_prompt("t", "r", "transport")), swap);
    // Each `publish_resolved_event`, with the bus's `thread_id`.
    let hook_resolved = names(&[
        "type",
        "thread_id",
        "record_id",
        "tool_call_id",
        "tool_name",
        "outcome",
        "resolved_by",
        "note",
    ]);
    assert_eq!(
        keys(&hook_approval_resolved("t", "r", "bash", "approved")),
        hook_resolved
    );
    let swap_resolved = names(&[
        "type",
        "thread_id",
        "record_id",
        "kind",
        "outcome",
        "resolved_by",
        "hold_seconds",
        "hold_permanent",
        "note",
    ]);
    let built = fallback_prompt_resolved("t", "r", "approved", Some(600), false);
    assert_eq!(keys(&built), swap_resolved);
    assert_eq!(built["hold_seconds"], 600);
    assert_eq!(
        fallback_prompt_resolved("t", "r", "declined", None, false)["hold_seconds"],
        Value::Null
    );
}
