//! State hints (`data.state`) against the Python client's `apply_state_hints`:
//! the shared form fixtures record the client actions Python dispatches for
//! each response, and the hints read here must name the same actions in the
//! same order.

use nym_core::hints::{self, Hint};
use nym_testkit::corpus;
use serde_json::{Value, json};

/// A hint as the Python client's dispatch action.
fn action(hint: &Hint) -> Value {
    match hint {
        Hint::Model(model) => json!({"type": "set_model", "model": model}),
        Hint::Reasoning { enabled, effort } => {
            json!({"type": "set_reasoning", "enabled": enabled, "effort": effort})
        }
        Hint::SwitchThread { thread_id, label } => {
            let mut action = json!({"type": "switch_thread", "thread_id": thread_id});
            if let Some(label) = label {
                action["thread_label"] = json!(label);
            }
            action
        }
        Hint::ThreadLabel(label) => json!({"type": "set_thread_label", "thread_label": label}),
        Hint::ThreadMetadataUpdated => json!({"type": "thread_metadata_updated"}),
        Hint::ThreadContextUpdated => json!({"type": "thread_context_updated"}),
    }
}

#[test]
fn every_response_gives_the_actions_the_python_client_dispatches() {
    let mut with_hints = 0;
    for (name, fixture) in corpus::json_files("forms/fixtures") {
        let expected = &fixture["expected"];
        let held = expected
            .get("rust")
            .and_then(|rust| rust.get("hints"))
            .unwrap_or(&expected["hints"]);
        let actions: Vec<Value> = hints::from_state(&fixture["response"]["data"]["state"])
            .iter()
            .map(action)
            .collect();
        assert_eq!(&json!(actions), held, "{name}");
        with_hints += usize::from(!actions.is_empty());
    }
    assert!(with_hints >= 5, "only {with_hints} fixtures carry hints");
}

#[test]
fn a_switch_names_the_thread_and_its_title_when_the_server_gives_one() {
    let state = json!({"switch_thread": {"thread_id": "t-2", "thread_label": " Notes "}});
    assert_eq!(
        hints::from_state(&state),
        [Hint::SwitchThread {
            thread_id: "t-2".into(),
            label: Some("Notes".into())
        }]
    );
    let untitled = json!({"switch_thread": {"thread_id": "t-2"}});
    assert_eq!(
        hints::from_state(&untitled),
        [Hint::SwitchThread {
            thread_id: "t-2".into(),
            label: None
        }]
    );
}

#[test]
fn shown_names_are_cleaned_but_the_thread_id_is_kept_exact() {
    let state = json!({
        "model": "opus\u{1b}[2J",
        "thread_label": "Plan\u{202e}",
        "switch_thread": {"thread_id": "id\u{7}", "thread_label": "Title\u{1b}]0;x\u{7}"},
    });
    assert_eq!(
        hints::from_state(&state),
        [
            Hint::Model("opus".into()),
            Hint::SwitchThread {
                thread_id: "id\u{7}".into(),
                label: Some("Title".into())
            },
            Hint::ThreadLabel("Plan".into()),
        ]
    );
}

#[test]
fn a_state_that_is_not_an_object_gives_no_hints() {
    for state in [
        json!(null),
        json!([{"model": "x"}]),
        json!("model"),
        json!(1),
    ] {
        assert!(hints::from_state(&state).is_empty(), "{state}");
    }
}
