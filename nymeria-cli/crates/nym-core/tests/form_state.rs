//! The state of an open form, against the plan's expected behaviors for
//! forms (EB16 to EB22, the logic side): the selection, the filter, the
//! steps and their kept text, the secret step, the busy freeze, and the
//! line a submit sends. The shared fixtures pin the same against the
//! Python client (`form_fixtures.rs`); these tests name each behavior and
//! add the cases no recording holds.

use std::path::Path;

use nym_core::form::{Form, Input, Submit};
use nym_core::text::is_unsafe_char;
use proptest::collection::vec;
use proptest::prelude::*;
use proptest::sample::select;
use serde_json::{Value, json};

fn recorded(id: &str) -> Form {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../conformance/cli/forms/fixtures")
        .join(format!("{id}.json"));
    let fixture: Value = serde_json::from_str(&std::fs::read_to_string(path).expect("readable"))
        .expect("valid JSON");
    Form::from_payload(&fixture["response"]["data"]["form"]).expect("a form")
}

fn text_form(template: &str) -> Form {
    Form::from_payload(&json!({
        "version": 1,
        "title": "Value",
        "submit": {"command": template},
        "tabs": [{"label": "Value", "fields": [{"kind": "text", "key": "v", "label": "Value"}]}],
    }))
    .expect("a form")
}

fn sent(submit: Submit) -> String {
    match submit {
        Submit::Send(line) => line,
        other => panic!("expected a line, got {other:?}"),
    }
}

fn cursor_id(form: &Form) -> String {
    let list = form.list().expect("a list");
    list.rows[list.cursor].id.to_owned()
}

#[test]
fn arrows_move_the_selection_typing_filters_and_enter_sends_the_row_under_the_cursor() {
    let mut form = recorded("model-picker");
    let opened_on = cursor_id(&form);
    let first = form.list().expect("a list").rows[0].current;
    assert!(!first, "the recording opens on a row below the first");

    assert!(form.move_selection(1));
    assert_ne!(cursor_id(&form), opened_on);
    assert!(form.move_selection(-1));
    assert_eq!(cursor_id(&form), opened_on);

    form.set_input("OPUS-4-8");
    let list = form.list().expect("a list");
    assert_eq!(
        list.rows.iter().map(|row| row.id).collect::<Vec<_>>(),
        ["claude-opus-4-8"]
    );
    assert_eq!(
        list.cursor, 0,
        "the cursor is pulled back inside what is left"
    );
    assert_eq!(
        form.submit("OPUS-4-8"),
        Submit::Send("/model claude-opus-4-8 thread".into())
    );
}

#[test]
fn a_narrowed_filter_puts_the_cursor_on_the_first_match() {
    // The cursor opens on the current model, low in the list. Filtering it
    // away must not leave Enter on the match that shares its old row number.
    let mut form = recorded("model-picker");
    form.set_input("opus");
    let list = form.list().expect("a list");
    assert!(
        list.rows.len() > 1,
        "the recording lists several opus models"
    );
    assert_eq!(list.cursor, 0);
}

#[test]
fn a_narrowed_filter_keeps_the_cursor_on_a_row_still_listed() {
    let mut form = recorded("think-picker");
    assert_eq!(cursor_id(&form), "high");
    form.set_input("hig");
    assert_eq!(cursor_id(&form), "high", "not xhigh, the row number it had");
    // Widening the filter again follows the same row back to its place.
    assert!(form.move_selection(1));
    form.set_input("");
    assert_eq!(cursor_id(&form), "xhigh");
}

#[test]
fn an_unchanged_filter_leaves_a_moved_cursor_alone() {
    // The session tells the form the composer's text on every key.
    let mut form = recorded("model-picker");
    form.set_input("opus");
    assert!(form.move_selection(2));
    let moved_to = cursor_id(&form);
    form.set_input("opus\n");
    assert_eq!(cursor_id(&form), moved_to);
}

#[test]
fn a_cursor_moved_past_either_end_wraps_around() {
    let mut form = recorded("family-menu");
    let rows = form.list().expect("a list").rows.len();
    assert!(form.move_selection(-1));
    assert_eq!(form.list().expect("a list").cursor, rows - 1);
    assert!(form.move_selection(1));
    assert_eq!(form.list().expect("a list").cursor, 0);
    assert!(form.move_selection(isize::MAX));
    assert!(form.move_selection(isize::MIN));
}

#[test]
fn a_filter_that_matches_nothing_leaves_nothing_to_move_to_or_send() {
    let mut form = recorded("family-menu");
    form.set_input("zz-nothing");
    assert!(form.list().expect("a list").rows.is_empty());
    assert!(!form.move_selection(1));
    assert_eq!(form.submit("zz-nothing"), Submit::Close);
}

#[test]
fn space_checks_and_unchecks_only_in_a_checkbox_list() {
    let mut radio = recorded("think-picker");
    assert!(!radio.toggle());

    let mut form = recorded("checkbox-form");
    let checked = |form: &Form| {
        let list = form.list().expect("a list");
        list.rows
            .iter()
            .filter(|row| row.checked)
            .map(|row| row.id.to_owned())
            .collect::<Vec<_>>()
    };
    assert_eq!(
        checked(&form),
        ["alpha"],
        "the current option opens checked"
    );
    assert!(form.toggle());
    assert_eq!(checked(&form), ["beta", "alpha"]);
    assert!(form.toggle());
    assert_eq!(checked(&form), ["alpha"]);
}

#[test]
fn each_tab_keeps_its_own_typed_text_while_the_user_steps_between_them() {
    let mut form = recorded("chain-later-step");
    assert_eq!(form.active_tab(), 1);
    assert_eq!(form.move_tab(1, "pasted-code").as_deref(), Some(""));
    assert_eq!(form.input_text(), "");
    assert_eq!(form.move_tab(1, "typed on status").as_deref(), Some(""));
    assert_eq!(form.active_tab(), 0, "the rail wraps");
    assert_eq!(form.move_tab(1, "").as_deref(), Some("pasted-code"));
    assert_eq!(form.input_text(), "pasted-code");
    assert_eq!(
        form.move_tab(1, "pasted-code").as_deref(),
        Some("typed on status")
    );
}

#[test]
fn a_single_tab_form_does_not_step_and_keeps_the_composer_as_it_is() {
    let mut form = recorded("model-picker");
    form.set_input("opus");
    assert_eq!(form.move_tab(1, "opus"), None);
    assert_eq!(form.input_text(), "opus");
}

#[test]
fn a_chain_step_opens_on_its_active_step_with_the_reached_steps_on_the_rail() {
    let form = recorded("chain-later-step");
    assert_eq!(
        form.tabs().collect::<Vec<_>>(),
        ["Target", "Paste", "Status"]
    );
    assert_eq!(form.active_tab(), 1);
    assert_eq!(
        form.notes(),
        ["Callback delivered; waiting for the proxy to confirm the login."]
    );
}

#[test]
fn a_confirm_question_sends_the_typed_line_with_yes_whatever_is_typed() {
    let mut form = recorded("confirm-question");
    assert_eq!(
        form.input(),
        Some(Input::Action {
            description: "Clear conversation history (preserves notepad + tool config). This cannot be undone."
        })
    );
    assert!(form.list().is_none());
    assert_eq!(form.submit("ignored"), Submit::Send("/clear --yes".into()));
}

#[test]
fn a_form_of_another_version_or_shape_is_no_form() {
    let mut payload = json!({
        "version": 1,
        "title": "T",
        "submit": {"command": "x {v}"},
        "tabs": [{"label": "A", "fields": [{"kind": "text", "key": "v"}]}],
    });
    assert!(Form::from_payload(&payload).is_some());
    payload["version"] = json!(2);
    assert!(Form::from_payload(&payload).is_none());
    for odd in [json!(null), json!("form"), json!([1]), json!({}), json!(1)] {
        assert!(Form::from_payload(&odd).is_none(), "{odd}");
    }
}

#[test]
fn only_a_text_step_marked_secret_is_secret() {
    let mut chain = recorded("chain-later-step");
    assert!(chain.is_secret(), "the paste step");
    chain.move_tab(1, "");
    assert!(!chain.is_secret(), "the status step");

    assert!(recorded("chain-first-step").is_secret());
    assert!(!recorded("chain-text-step").is_secret());
    assert!(
        !recorded("model-picker").is_secret(),
        "a filter is never secret"
    );
}

#[test]
fn a_form_waiting_on_its_submit_ignores_every_key_but_shows_what_was_sent() {
    let mut form = recorded("chain-later-step");
    form.set_input("code-1");
    assert_eq!(
        sent(form.submit("code-1")),
        "/provider cliproxy paste code-1"
    );
    assert!(form.is_busy());
    assert_eq!(form.footer(), "Working… · Esc hide (it still finishes)");

    form.set_input("");
    assert_eq!(
        form.input_text(),
        "code-1",
        "the composer cleared for the next step"
    );
    assert_eq!(form.move_tab(1, "x"), None);
    assert_eq!(form.active_tab(), 1);
    assert_eq!(form.submit("again"), Submit::Busy);

    let mut list = recorded("checkbox-form");
    sent(list.submit(""));
    assert!(!list.toggle());
    assert!(!list.move_selection(1));
    assert_eq!(list.list().expect("a list").cursor, 0);
}

#[test]
fn a_quiet_close_leaves_the_form_open_to_keys() {
    let mut form = recorded("chain-first-step");
    assert_eq!(form.submit("   "), Submit::Close);
    assert!(!form.is_busy());
}

#[test]
fn the_footer_names_the_keys_of_the_step_unless_the_server_worded_it() {
    let footer = |payload: Value| {
        Form::from_payload(&payload)
            .expect("a form")
            .footer()
            .to_owned()
    };
    let tab = |fields: Value, submit: Option<&str>| {
        let mut tab = json!({"label": "A", "fields": fields});
        if let Some(command) = submit {
            tab["submit"] = json!({"command": command});
        }
        tab
    };
    let form = |tabs: Vec<Value>| json!({"version": 1, "title": "T", "submit": {"command": "x {v}"}, "tabs": tabs});
    let radio = json!([{"kind": "radio", "key": "v", "options": [{"id": "a"}]}]);
    let checkbox = json!([{"kind": "checkbox", "key": "v", "options": [{"id": "a"}]}]);
    let text = json!([{"kind": "text", "key": "v"}]);
    let action = || tab(json!([]), Some("x go"));

    assert_eq!(
        footer(form(vec![tab(radio.clone(), None)])),
        "↑↓ move · Enter set · Esc close"
    );
    assert_eq!(
        footer(form(vec![tab(checkbox, None)])),
        "↑↓ move · Space toggle · Enter set · Esc close"
    );
    assert_eq!(
        footer(form(vec![tab(text.clone(), None)])),
        "Enter submit · Esc close"
    );
    assert_eq!(
        footer(form(vec![tab(text, None), tab(radio.clone(), None)])),
        "←→ move · Tab step · Enter submit · Esc close"
    );
    assert_eq!(footer(form(vec![action()])), "Enter run · Esc close");
    assert_eq!(
        footer(form(vec![action(), tab(radio.clone(), None)])),
        "←→ step · Enter run · Esc close"
    );
    let mut worded = form(vec![tab(radio, None)]);
    worded["footer_hint"] = json!("Enter pick");
    assert_eq!(footer(worded), "Enter pick");
}

#[test]
fn server_text_is_cleaned_but_what_is_sent_back_is_exact() {
    let mut form = Form::from_payload(&json!({
        "version": 1,
        "title": "Pick\u{1b}[2J",
        "submit": {"command": "pick {v}"},
        "notes": ["done\u{1b}]0;title\u{7}"],
        "tabs": [{"label": "A\u{202e}", "fields": [{"kind": "radio", "key": "v", "options": [
            {"id": "raw\u{7}id", "label": "Label\u{1b}[31m", "meta": "m\r\n"}
        ]}]}],
    }))
    .expect("a form");
    assert_eq!(form.title(), "Pick");
    assert_eq!(form.notes(), ["done"]);
    assert_eq!(form.tabs().collect::<Vec<_>>(), ["A"]);
    let list = form.list().expect("a list");
    assert_eq!((list.rows[0].label, list.rows[0].meta), ("Label", "m\n"));
    assert_eq!(form.submit(""), Submit::Send("/pick raw\u{7}id".into()));
}

/// Words as a POSIX shell, or the server's `shlex.split`, reads them, for
/// lines whose quoting is the single quotes `shlex.quote` writes (with its
/// `"'"` for a quote inside).
fn shell_words(line: &str) -> Vec<String> {
    let mut words = Vec::new();
    let mut word: Option<String> = None;
    let mut chars = line.chars();
    while let Some(c) = chars.next() {
        match c {
            ' ' | '\t' | '\r' | '\n' => words.extend(word.take()),
            '\'' | '"' => {
                let word = word.get_or_insert_with(String::new);
                word.extend(chars.by_ref().take_while(|&inner| inner != c));
            }
            c => word.get_or_insert_with(String::new).push(c),
        }
    }
    words.extend(word);
    words
}

fn value_with_inner_space() -> impl Strategy<Value = String> {
    let edge = select(vec![
        'a', 'Z', '7', '\'', '"', '\\', '$', '{', 'é', '界', '🙂', '-',
    ]);
    let inner = vec(
        select(vec![
            'a', ' ', ' ', '\t', '\u{a0}', '\u{3000}', '\u{1c}', '\'', '"', '\\', '$', '`', '{',
            '}', '*', 'é',
        ]),
        0..10,
    );
    let space = select(vec![' ', '\t', '\u{2003}', '\u{3000}', '\u{85}']);
    (edge.clone(), inner, space, edge).prop_map(|(first, inner, space, last)| {
        let mut value = String::from(first);
        value.extend(inner);
        value.push(space);
        value.push(last);
        value
    })
}

fn loose_text() -> impl Strategy<Value = Value> {
    prop_oneof![
        4 => vec(select(vec!['a', 'b', ' ', '{', '}', 'v', '\n', '\u{1b}', '\u{202e}', 'é']), 0..8)
            .prop_map(|chars| Value::String(chars.into_iter().collect())),
        1 => Just(Value::Null),
        1 => any::<i64>().prop_map(Value::from),
        1 => any::<bool>().prop_map(Value::Bool),
        1 => Just(json!([])),
        1 => Just(json!({})),
    ]
}

fn payload() -> impl Strategy<Value = Value> {
    let option = (loose_text(), loose_text(), loose_text(), loose_text())
        .prop_map(|(id, label, meta, current)| json!({"id": id, "label": label, "meta": meta, "current": current}));
    let kind = prop_oneof![
        select(vec!["search", "text", "radio", "checkbox", "textarea"]).prop_map(Value::from),
        loose_text(),
    ];
    let key = prop_oneof![
        select(vec!["v", "w", " v "]).prop_map(Value::from),
        loose_text()
    ];
    let field = (kind, key, vec(option, 0..4), loose_text())
        .prop_map(|(kind, key, options, secret)| json!({"kind": kind, "key": key, "options": options, "secret": secret}));
    let submit = prop_oneof![
        select(vec!["x {v}", "x {w} {v}", "x go", "{v}", "  "])
            .prop_map(|command| json!({"command": command})),
        loose_text(),
    ];
    let tab = (loose_text(), vec(field, 0..3), submit.clone(), loose_text(), loose_text()).prop_map(
        |(label, fields, submit, active, description)| {
            json!({"label": label, "fields": fields, "submit": submit, "active": active, "description": description})
        },
    );
    let version = prop_oneof![
        Just(json!(1)),
        Just(json!(1.0)),
        Just(json!(true)),
        Just(json!(2)),
        loose_text()
    ];
    let named = select(vec!["T", "A", "B"]).prop_map(Value::from);
    (version, prop_oneof![named.clone(), loose_text()], submit, vec(tab, 0..4), vec(loose_text(), 0..3)).prop_map(
        |(version, title, submit, tabs, notes)| {
            json!({"version": version, "title": title, "submit": submit, "tabs": tabs, "notes": notes})
        },
    )
}

#[derive(Clone, Debug)]
enum Action {
    Type(String),
    Move(isize),
    Toggle,
    Tab(isize),
    Submit(String),
}

fn action() -> impl Strategy<Value = Action> {
    let typed = vec(select(vec!['a', 'v', ' ', '\n', '{', '}', 'é']), 0..5)
        .prop_map(|chars| chars.into_iter().collect::<String>());
    prop_oneof![
        typed.clone().prop_map(Action::Type),
        (-3isize..4).prop_map(Action::Move),
        Just(Action::Toggle),
        (-3isize..4).prop_map(Action::Tab),
        typed.prop_map(Action::Submit),
    ]
}

/// Every string the panel draws from the form.
fn drawn(form: &Form) -> Vec<String> {
    let mut drawn: Vec<String> = vec![form.title().into(), form.footer().into()];
    drawn.extend(form.notes().iter().cloned());
    drawn.extend(form.tabs().map(str::to_owned));
    match form.input() {
        Some(Input::Filter { placeholder }) => drawn.push(placeholder.into()),
        Some(Input::Text {
            label, placeholder, ..
        }) => drawn.extend([label.into(), placeholder.into()]),
        Some(Input::Action { description }) => drawn.push(description.into()),
        None => {}
    }
    if let Some(list) = form.list() {
        for row in list.rows {
            drawn.extend([row.label.into(), row.meta.into(), row.description.into()]);
        }
    }
    drawn
}

proptest! {
    #![proptest_config(ProptestConfig {
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    #[test]
    fn a_value_with_white_space_inside_reaches_the_server_as_one_argument_as_typed(value in value_with_inner_space()) {
        let mut form = text_form("name set {v}");
        let line = sent(form.submit(&value));
        prop_assert_eq!(shell_words(&line), vec!["/name".to_owned(), "set".to_owned(), value]);
    }

    #[test]
    fn no_payload_and_no_keys_make_the_form_engine_panic_or_break_its_promises(
        payload in payload(),
        actions in vec(action(), 0..12),
    ) {
        let Some(mut form) = Form::from_payload(&payload) else {
            return Ok(());
        };
        let tabs = form.tabs().len();
        prop_assert!(tabs > 0);
        let mut sent_line: Option<String> = None;
        for action in actions {
            match action {
                Action::Type(text) => form.set_input(&text),
                Action::Move(delta) => {
                    form.move_selection(delta);
                }
                Action::Toggle => {
                    form.toggle();
                }
                Action::Tab(delta) => {
                    form.move_tab(delta, "");
                }
                Action::Submit(text) => match form.submit(&text) {
                    Submit::Send(line) => {
                        prop_assert!(sent_line.is_none(), "a second line while busy");
                        prop_assert!(line.starts_with('/') && line.len() > 1);
                        prop_assert_eq!(line.trim_end(), line.as_str());
                        sent_line = Some(line);
                    }
                    Submit::Busy => prop_assert!(sent_line.is_some()),
                    Submit::Close => prop_assert!(sent_line.is_none()),
                },
            }
            prop_assert!(form.active_tab() < tabs);
            prop_assert!(!form.input_text().contains(['\n', '\r']));
            if let Some(list) = form.list() {
                prop_assert!(list.cursor < list.rows.len().max(1));
            }
            for text in drawn(&form) {
                prop_assert!(!text.chars().any(is_unsafe_char), "unclean {:?}", text);
            }
        }
    }
}
