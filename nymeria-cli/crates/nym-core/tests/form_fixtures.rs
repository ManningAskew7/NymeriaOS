//! The shared form fixtures (`conformance/cli/forms/`), read the way their
//! README specifies: every recorded or synthetic payload adapts to the form
//! the fixture expects (or to none), and every session of key presses
//! passes through the expected states and sends the expected line. Where a
//! fixture says the Rust client differs on purpose, its `rust` value is the
//! one held.

use std::path::{Path, PathBuf};

use nym_core::form::{Form, Input, Submit};
use serde_json::{Value, json};

fn forms_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../conformance/cli/forms")
}

fn fixtures() -> Vec<(String, Value)> {
    let mut paths: Vec<PathBuf> = std::fs::read_dir(forms_dir().join("fixtures"))
        .expect("the fixtures directory")
        .map(|entry| entry.expect("an entry").path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
        .collect();
    paths.sort();
    paths
        .into_iter()
        .map(|path| {
            let text = std::fs::read_to_string(&path).expect("readable");
            let value: Value = serde_json::from_str(&text)
                .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
            let stem = path
                .file_stem()
                .expect("a name")
                .to_string_lossy()
                .into_owned();
            (stem, value)
        })
        .collect()
}

/// The value the Rust client is held to: the fixture's `rust` override for
/// `key` when it has one, else the shared value.
fn held<'a>(object: &'a Value, key: &str) -> &'a Value {
    object
        .get("rust")
        .and_then(|rust| rust.get(key))
        .unwrap_or(&object[key])
}

fn tab_view(form: &Form) -> Value {
    let input = match form.input() {
        None => Value::Null,
        Some(Input::Filter { placeholder }) => {
            json!({"kind": "filter", "placeholder": placeholder})
        }
        Some(Input::Text {
            label,
            placeholder,
            secret,
        }) => json!({"kind": "text", "label": label, "placeholder": placeholder, "secret": secret}),
        Some(Input::Action { description }) => {
            json!({"kind": "action", "description": description})
        }
    };
    let list = form.list().map_or(Value::Null, |list| {
        let rows: Vec<Value> = list
            .rows
            .iter()
            .map(|row| {
                json!({
                    "id": row.id,
                    "label": row.label,
                    "meta": row.meta,
                    "description": row.description,
                    "current": row.current,
                    "checked": row.checked,
                })
            })
            .collect();
        json!({"multiple": list.multiple, "cursor": list.cursor, "rows": rows})
    });
    json!({"input": input, "list": list, "footer": form.footer()})
}

fn step_view(form: &Form) -> Value {
    let list = form.list().map_or(Value::Null, |list| {
        let visible: Vec<&str> = list.rows.iter().map(|row| row.id).collect();
        let checked: Vec<&str> = list
            .rows
            .iter()
            .filter(|row| row.checked)
            .map(|row| row.id)
            .collect();
        json!({"cursor": list.cursor, "visible": visible, "checked": checked})
    });
    json!({"tab": form.active_tab(), "text": form.input_text(), "list": list})
}

/// The adaptation as the fixtures write it: each tab's view as first seen,
/// reached by stepping right from the opening tab with nothing typed.
fn adapted(form: Option<Form>) -> Value {
    let Some(mut form) = form else {
        return Value::Null;
    };
    let start = form.active_tab();
    let labels: Vec<String> = form.tabs().map(str::to_owned).collect();
    let mut tabs = vec![Value::Null; labels.len()];
    for _ in 0..labels.len() {
        let at = form.active_tab();
        tabs[at] = json!({"label": labels[at], "view": tab_view(&form)});
        form.move_tab(1, "");
    }
    json!({"title": form.title(), "notes": form.notes(), "start_tab": start, "tabs": tabs})
}

fn form_of(fixture: &Value) -> Option<Form> {
    Form::from_payload(&fixture["response"]["data"]["form"])
}

#[test]
fn the_fixtures_cover_every_kind_of_form_the_plan_names() {
    let fixtures = fixtures();
    let ids: Vec<&str> = fixtures.iter().map(|(id, _)| id.as_str()).collect();
    for wanted in [
        "model-picker",
        "generated-picker",
        "family-menu",
        "scope-picker",
        "checkbox-form",
        "confirm-question",
        "chain-first-step",
        "chain-text-step",
        "chain-later-step",
        "unusable-version-2",
    ] {
        assert!(ids.contains(&wanted), "missing fixture {wanted}");
    }
    let recorded = fixtures
        .iter()
        .filter(|(_, fixture)| fixture["source"] == "recorded")
        .count();
    assert!(recorded >= 8, "only {recorded} recorded fixtures");
    for (id, fixture) in &fixtures {
        assert_eq!(fixture["id"], json!(id), "file name and id differ");
    }
}

#[test]
fn every_payload_adapts_to_the_expected_form_or_to_none() {
    for (id, fixture) in fixtures() {
        let expected = held(&fixture["expected"], "form");
        assert_eq!(&adapted(form_of(&fixture)), expected, "{id}");
    }
}

#[test]
fn every_session_passes_through_the_expected_states_and_sends_the_expected_line() {
    let mut sessions = 0;
    for (id, fixture) in fixtures() {
        for session in fixture["sessions"].as_array().expect("a list") {
            sessions += 1;
            let name = format!("{id}: {}", session["description"]);
            let mut form = form_of(&fixture).unwrap_or_else(|| panic!("{name}: no form"));
            let mut composer = String::new();
            for (index, step) in session["steps"]
                .as_array()
                .expect("a list")
                .iter()
                .enumerate()
            {
                let delta = || step["delta"].as_i64().expect("a delta") as isize;
                match step["do"].as_str().expect("an action") {
                    "type" => {
                        step["text"]
                            .as_str()
                            .expect("text")
                            .clone_into(&mut composer);
                        form.set_input(&composer);
                    }
                    "move" => {
                        form.move_selection(delta());
                    }
                    "toggle" => {
                        form.toggle();
                    }
                    "tab" => {
                        let draft = form.move_tab(delta(), &composer);
                        assert_eq!(json!(draft), step["draft"], "{name}: draft of step {index}");
                        if let Some(draft) = draft {
                            composer = draft;
                        }
                    }
                    other => panic!("{name}: unknown action {other}"),
                }
                assert_eq!(
                    &step_view(&form),
                    held(step, "view"),
                    "{name}: step {index}"
                );
            }
            let sent = match form.submit(&composer) {
                Submit::Send(line) => Some(line),
                Submit::Close => None,
                Submit::Busy => panic!("{name}: busy before the first submit"),
            };
            assert_eq!(&json!(sent), held(session, "dispatch"), "{name}");
        }
    }
    assert!(sessions >= 30, "only {sessions} sessions");
}

#[test]
fn every_rust_override_names_its_deviation_file() {
    let deviations = forms_dir().join("../../../nymeria-cli/parity/deviations");
    let files: Vec<String> = std::fs::read_dir(&deviations)
        .expect("the deviations directory")
        .map(|entry| {
            entry
                .expect("an entry")
                .file_name()
                .to_string_lossy()
                .into_owned()
        })
        .collect();
    let mut overrides = 0;
    for (id, fixture) in fixtures() {
        let mut objects = vec![&fixture["expected"]];
        for session in fixture["sessions"].as_array().expect("a list") {
            objects.push(session);
            objects.extend(session["steps"].as_array().expect("a list"));
        }
        for object in objects
            .into_iter()
            .filter(|object| object.get("rust").is_some())
        {
            overrides += 1;
            let deviation = object["deviation"]
                .as_str()
                .unwrap_or_else(|| panic!("{id}: a rust value without a deviation"));
            assert!(
                files
                    .iter()
                    .any(|file| file.starts_with(&format!("{deviation}-"))),
                "{id}: no file for {deviation}"
            );
        }
    }
    assert!(overrides >= 5, "only {overrides} overrides");
}
