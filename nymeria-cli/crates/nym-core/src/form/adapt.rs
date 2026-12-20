//! Reading a `data.form` payload into a [`Form`], by the rules of the
//! Python client's `form_contract.py` (`form_spec_from_payload` and its
//! helpers). Every decision about what is usable is taken on the raw
//! payload, as Python takes it; the text kept for display is then cleaned
//! (D54). Ids and templates are kept exact: they are sent back.

use serde_json::{Map, Value};

use super::quote::py_strip;
use super::{Choice, Field, Form, Kind, Tab};
use crate::text::sanitize;

/// Text where the payload should hold text: a JSON string, else "" (D86:
/// Python turns a number or a list into its `str()`).
pub(crate) fn text(value: Option<&Value>) -> &str {
    value.and_then(Value::as_str).unwrap_or("")
}

/// Python's truth value of a JSON value: null, false, zero and empty text,
/// lists and objects are false.
pub(crate) fn truthy(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) => false,
        Some(Value::Bool(flag)) => *flag,
        Some(Value::Number(number)) => number.as_f64().is_some_and(|n| n != 0.0),
        Some(Value::String(text)) => !text.is_empty(),
        Some(Value::Array(items)) => !items.is_empty(),
        Some(Value::Object(map)) => !map.is_empty(),
    }
}

/// The items of a JSON list; anything else has none.
fn items(value: Option<&Value>) -> &[Value] {
    value.and_then(Value::as_array).map_or(&[], Vec::as_slice)
}

fn clean(text: &str) -> String {
    sanitize(text).into_owned()
}

/// Python compares the version with `== 1`, which `1.0` and `true` also
/// satisfy.
fn is_version_one(value: Option<&Value>) -> bool {
    match value {
        Some(Value::Number(number)) => number.as_f64() == Some(1.0),
        Some(Value::Bool(flag)) => *flag,
        _ => false,
    }
}

/// A `submit` object's command, trimmed; "" when there is none.
fn submit_template(value: Option<&Value>) -> &str {
    py_strip(text(
        value
            .and_then(Value::as_object)
            .and_then(|submit| submit.get("command")),
    ))
}

pub(super) fn form(payload: &Value) -> Option<Form> {
    let payload = payload.as_object()?;
    if !is_version_one(payload.get("version")) {
        return None;
    }
    let title = py_strip(text(payload.get("title")));
    let template = submit_template(payload.get("submit"));
    if title.is_empty() || template.is_empty() {
        return None;
    }
    let mut tabs = Vec::new();
    let mut start = None;
    for raw in items(payload.get("tabs")) {
        if let Some((tab, active)) = raw.as_object().and_then(|raw| tab(raw, template)) {
            if active && start.is_none() {
                start = Some(tabs.len());
            }
            tabs.push(tab);
        }
    }
    if tabs.is_empty() {
        return None;
    }
    let notes = items(payload.get("notes"))
        .iter()
        .filter_map(Value::as_str)
        .filter(|note| !py_strip(note).is_empty())
        .map(clean)
        .collect();
    Some(Form::open(
        clean(title),
        clean(text(payload.get("footer_hint"))),
        notes,
        tabs,
        start.unwrap_or(0),
    ))
}

/// A usable tab and whether it asks to be the one the form opens on.
fn tab(raw: &Map<String, Value>, form_template: &str) -> Option<(Tab, bool)> {
    let label = py_strip(text(raw.get("label")));
    if label.is_empty() {
        return None;
    }
    let fields: Vec<Field> = items(raw.get("fields"))
        .iter()
        .filter_map(|raw| raw.as_object().and_then(field))
        .collect();
    let own_template = submit_template(raw.get("submit"));
    let active = truthy(raw.get("active"));
    let usable = fields
        .iter()
        .any(|field| matches!(field.kind, Kind::List { .. } | Kind::Text { .. }));
    if usable {
        let template = if own_template.is_empty() {
            form_template
        } else {
            own_template
        };
        let tab = Tab {
            label: clean(label),
            template: template.to_owned(),
            description: String::new(),
            fields,
        };
        return Some((tab, active));
    }
    // A tab with no usable field is an action: it needs its own template,
    // sent as it is, so one still holding a placeholder would send braces.
    if !fields.is_empty() || own_template.is_empty() || own_template.contains('{') {
        return None;
    }
    let tab = Tab {
        label: clean(label),
        template: own_template.to_owned(),
        description: clean(py_strip(text(raw.get("description")))),
        fields,
    };
    Some((tab, active))
}

fn field(raw: &Map<String, Value>) -> Option<Field> {
    let key = py_strip(text(raw.get("key")));
    if key.is_empty() {
        return None;
    }
    let kind = match text(raw.get("kind")) {
        "search" => Kind::Search {
            placeholder: clean(text(raw.get("placeholder"))),
        },
        "text" => Kind::Text {
            label: clean(text(raw.get("label"))),
            placeholder: clean(text(raw.get("placeholder"))),
            secret: truthy(raw.get("secret")),
        },
        kind @ ("radio" | "checkbox") => {
            let choices: Vec<Choice> = items(raw.get("options"))
                .iter()
                .filter_map(|raw| raw.as_object().and_then(choice))
                .collect();
            if choices.is_empty() {
                return None;
            }
            Kind::List {
                multiple: kind == "checkbox",
                choices,
            }
        }
        _ => return None,
    };
    Some(Field {
        key: key.to_owned(),
        kind,
    })
}

fn choice(raw: &Map<String, Value>) -> Option<Choice> {
    let id = py_strip(text(raw.get("id")));
    if id.is_empty() {
        return None;
    }
    let label = match text(raw.get("label")) {
        "" => id,
        label => label,
    };
    Some(Choice {
        id: id.to_owned(),
        label: clean(label),
        meta: clean(text(raw.get("meta"))),
        description: clean(text(raw.get("description"))),
        current: truthy(raw.get("current")),
    })
}
