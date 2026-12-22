//! The form a command result can carry: adapting the payload, the state of
//! an open form, and the command its confirm dispatches.
//!
//! The contract is version 1 of `data.form` (`Nymeria/nymeria/core/
//! command_forms.py`), read as the Python client reads it: `form_contract.py`
//! for the payload, the confirm and its quoting, `rendering/form_panel.py`
//! for the panel's state. `conformance/cli/forms/` holds payloads recorded
//! from a backend, what each must adapt to, and what each set of key presses
//! must send; both clients are tested against it.
//!
//! The composer is the only place text is typed. An open [`Form`] is told
//! the composer's text when it changes ([`Form::set_input`]) and reads it as
//! the list's filter or as the text field's value; when the step changes it
//! hands back the text the composer should hold next ([`Form::move_tab`]).
//!
//! A form never sends anything itself: [`Form::submit`] says which line to
//! send, and the session sends it as if typed.

mod adapt;
mod quote;

use std::collections::{BTreeSet, HashMap};

use serde_json::Value;

use crate::pytext;

pub(crate) use adapt::text;

/// An open form: what the server asked for and what the user has done with
/// it so far. Its `Debug` leaves out what was typed: a step may be secret.
#[derive(Clone, PartialEq, Eq)]
pub struct Form {
    title: String,
    footer_hint: String,
    notes: Vec<String>,
    tabs: Vec<Tab>,
    active: usize,
    /// The cursor row of each list, by field key, as an index into the
    /// rows the filter leaves (Python keys it the same way).
    cursors: HashMap<String, usize>,
    /// The checked ids of each checkbox list, by field key.
    checked: HashMap<String, BTreeSet<String>>,
    /// The composer's text as last told, line breaks removed.
    input: String,
    /// The composer's text as it was when each tab was left.
    drafts: Vec<String>,
    busy: bool,
}

impl std::fmt::Debug for Form {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Form")
            .field("title", &self.title)
            .field("tabs", &self.tabs)
            .field("active", &self.active)
            .field("busy", &self.busy)
            .field("typed_chars", &self.input.chars().count())
            .finish_non_exhaustive()
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Tab {
    label: String,
    /// The tab's own submit template, else the form's.
    template: String,
    /// Kept for a tab with no fields only, as Python keeps it.
    description: String,
    fields: Vec<Field>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Field {
    key: String,
    kind: Kind,
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum Kind {
    Search {
        placeholder: String,
    },
    Text {
        label: String,
        placeholder: String,
        secret: bool,
    },
    List {
        multiple: bool,
        choices: Vec<Choice>,
    },
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Choice {
    id: String,
    label: String,
    meta: String,
    description: String,
    current: bool,
}

/// The row between the step rail and the list: what typing does on this
/// tab, or what Enter runs on a tab that has nothing to type.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Input<'a> {
    /// Typing filters the list. The panel shows the typed text
    /// ([`Form::input_text`]) after `Filter: `, or the placeholder alone.
    Filter { placeholder: &'a str },
    /// Typing fills a value the composer shows (masked when `secret`); the
    /// panel only counts its characters. Python names the composer's prompt
    /// after `label`, or `Input` when it is empty.
    Text {
        label: &'a str,
        placeholder: &'a str,
        secret: bool,
    },
    /// A tab with no fields: Enter runs its command as it is.
    /// `description` says what it does and may be empty.
    Action { description: &'a str },
}

/// The active tab's list, with the filter applied.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct List<'a> {
    /// Checkboxes (Space toggles) rather than radio buttons.
    pub multiple: bool,
    /// The rows the filter leaves, in the server's order. Empty when
    /// nothing matches.
    pub rows: Vec<Row<'a>>,
    /// The cursor's row in `rows`; 0 when `rows` is empty.
    pub cursor: usize,
}

/// One row of a [`List`].
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Row<'a> {
    /// What the confirm sends for this row.
    pub id: &'a str,
    pub label: &'a str,
    /// Drawn beside the label; when empty, `description` is drawn there.
    pub meta: &'a str,
    pub description: &'a str,
    /// The server marked this row as the current value. A radio list marks
    /// it; the cursor opens on it.
    pub current: bool,
    /// Checked, in a checkbox list.
    pub checked: bool,
}

/// What Enter on a form asks the session to do.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Submit {
    /// Send this line as a typed command. The form is now busy: keep it on
    /// screen, frozen, until the result arrives, then close it or replace
    /// it with the form the result carries.
    Send(String),
    /// Nothing to send (every value the command needs is blank): close the
    /// form quietly.
    Close,
    /// A submit is already out: the key does nothing.
    Busy,
}

const FOOTER_BUSY: &str = "Working… · Esc hide (it still finishes)";
const FOOTER_CHECKBOX: &str = "↑↓ move · Space toggle · Enter set · Esc close";
const FOOTER_RADIO: &str = "↑↓ move · Enter set · Esc close";
// A list tab on a rail names the keys that step between tabs, as the text
// and action tabs do. A rail that mixes typed and list steps sends no hint
// of its own, so these are the only words its list tabs get.
const FOOTER_CHECKBOX_RAIL: &str = "←→ step · ↑↓ move · Space toggle · Enter set · Esc close";
const FOOTER_RADIO_RAIL: &str = "←→ step · ↑↓ move · Enter set · Esc close";
const FOOTER_TEXT: &str = "←→ move · Tab step · Enter submit · Esc close";
const FOOTER_TEXT_ONE_TAB: &str = "Enter submit · Esc close";
const FOOTER_ACTION: &str = "←→ step · Enter run · Esc close";
const FOOTER_ACTION_ONE_TAB: &str = "Enter run · Esc close";

impl Form {
    /// The form a command result carries in `data.form`, or `None` when
    /// there is none the client can show (another version, a missing title
    /// or command, no usable tab): the caller then shows the markdown.
    ///
    /// ```
    /// # use nym_core::form::Form;
    /// let payload = serde_json::json!({"version": 1, "title": "Pick", "submit": {"command": "pick {x}"},
    ///     "tabs": [{"label": "One", "fields": [{"kind": "radio", "key": "x", "options": [{"id": "a"}]}]}]});
    /// assert_eq!(Form::from_payload(&payload).map(|form| form.title().to_owned()), Some("Pick".into()));
    /// ```
    #[must_use]
    pub fn from_payload(payload: &Value) -> Option<Self> {
        adapt::form(payload)
    }

    /// A question of this client's own, written as the payload of a form it
    /// can show.
    ///
    /// # Panics
    ///
    /// When `payload` is no such form: a mistake in this client.
    #[must_use]
    pub fn local(payload: &Value) -> Self {
        Self::from_payload(payload).unwrap_or_else(|| unreachable!("a valid version 1 form"))
    }

    fn open(
        title: String,
        footer_hint: String,
        notes: Vec<String>,
        tabs: Vec<Tab>,
        active: usize,
    ) -> Self {
        let mut cursors = HashMap::new();
        let mut checked = HashMap::new();
        for field in tabs.iter().flat_map(|tab| &tab.fields) {
            match &field.kind {
                Kind::List {
                    multiple: false,
                    choices,
                } => {
                    let current = choices.iter().position(|choice| choice.current);
                    cursors.insert(field.key.clone(), current.unwrap_or(0));
                }
                Kind::List {
                    multiple: true,
                    choices,
                } => {
                    cursors.entry(field.key.clone()).or_insert(0);
                    checked.entry(field.key.clone()).or_insert_with(|| {
                        choices
                            .iter()
                            .filter(|choice| choice.current)
                            .map(|choice| choice.id.clone())
                            .collect()
                    });
                }
                Kind::Search { .. } | Kind::Text { .. } => {}
            }
        }
        let drafts = vec![String::new(); tabs.len()];
        Self {
            title,
            footer_hint,
            notes,
            tabs,
            active,
            cursors,
            checked,
            input: String::new(),
            drafts,
            busy: false,
        }
    }

    #[must_use]
    pub fn title(&self) -> &str {
        &self.title
    }

    /// The lines that say what the last step did. When there are any, the
    /// session prints them instead of the result's markdown, which repeats
    /// the rail the panel already shows.
    #[must_use]
    pub fn notes(&self) -> &[String] {
        &self.notes
    }

    /// The labels of the tabs, the step rail. Python draws the rail only
    /// when there is more than one.
    pub fn tabs(&self) -> impl ExactSizeIterator<Item = &str> {
        self.tabs.iter().map(|tab| tab.label.as_str())
    }

    #[must_use]
    pub fn active_tab(&self) -> usize {
        self.active
    }

    /// The row under the rail; `None` for a tab that is only a list.
    #[must_use]
    pub fn input(&self) -> Option<Input<'_>> {
        let tab = self.tab();
        let typed = tab.fields.iter().find_map(|field| match &field.kind {
            Kind::Search { placeholder } => Some(Input::Filter { placeholder }),
            Kind::Text {
                label,
                placeholder,
                secret,
            } => Some(Input::Text {
                label,
                placeholder,
                secret: *secret,
            }),
            Kind::List { .. } => None,
        });
        typed.or_else(|| {
            tab.fields.is_empty().then_some(Input::Action {
                description: &tab.description,
            })
        })
    }

    /// True while the active step's typed value is a secret: the composer
    /// masks it and nothing typed reaches the history file.
    #[must_use]
    pub fn is_secret(&self) -> bool {
        matches!(self.input(), Some(Input::Text { secret: true, .. }))
    }

    /// The active tab's list, filtered by the typed text; `None` when the
    /// tab has none (Up and Down then move the composer's caret).
    #[must_use]
    pub fn list(&self) -> Option<List<'_>> {
        let (key, multiple, _) = self.list_field()?;
        let checked = self.checked.get(key);
        let rows = self
            .visible()
            .into_iter()
            .map(|choice| Row {
                id: &choice.id,
                label: &choice.label,
                meta: &choice.meta,
                description: &choice.description,
                current: choice.current,
                checked: multiple && checked.is_some_and(|set| set.contains(&choice.id)),
            })
            .collect();
        Some(List {
            multiple,
            rows,
            cursor: self.cursor(),
        })
    }

    /// The composer's text as last told, without line breaks: the filter
    /// shown after `Filter: `, or the value whose length a text step shows.
    #[must_use]
    pub fn input_text(&self) -> &str {
        &self.input
    }

    /// The key hints of the panel's last row: the busy line while a submit
    /// is out, else the server's wording, else the words for this tab.
    #[must_use]
    pub fn footer(&self) -> &str {
        if self.busy {
            return FOOTER_BUSY;
        }
        if !self.footer_hint.is_empty() {
            return &self.footer_hint;
        }
        let one_tab = self.tabs.len() <= 1;
        match self.list_field() {
            None if self.tab().fields.is_empty() && one_tab => FOOTER_ACTION_ONE_TAB,
            None if self.tab().fields.is_empty() => FOOTER_ACTION,
            None if one_tab => FOOTER_TEXT_ONE_TAB,
            None => FOOTER_TEXT,
            Some((_, true, _)) if one_tab => FOOTER_CHECKBOX,
            Some((_, false, _)) if one_tab => FOOTER_RADIO,
            Some((_, true, _)) => FOOTER_CHECKBOX_RAIL,
            Some((_, false, _)) => FOOTER_RADIO_RAIL,
        }
    }

    /// The user began to fill this form in: something is typed in one of
    /// its tabs, or a checkbox differs from what the form opened with.
    /// Moving through a list to look at it is not a start.
    #[must_use]
    pub fn is_started(&self) -> bool {
        let typed = |text: &String| !text.trim().is_empty();
        if typed(&self.input) || self.drafts.iter().any(typed) {
            return true;
        }
        self.tabs
            .iter()
            .flat_map(|tab| &tab.fields)
            .any(|field| match &field.kind {
                Kind::List {
                    multiple: true,
                    choices,
                } => self.checked.get(&field.key).is_some_and(|checked| {
                    choices
                        .iter()
                        .any(|choice| choice.current != checked.contains(&choice.id))
                }),
                _ => false,
            })
    }

    /// A submit is out: the panel is frozen until the result arrives.
    #[must_use]
    pub fn is_busy(&self) -> bool {
        self.busy
    }

    /// Tells the form what the composer holds now. Line breaks are dropped
    /// (the filter is one line). Ignored while busy: the composer is
    /// cleared for the next step, and the frozen panel keeps the value
    /// that was sent.
    pub fn set_input(&mut self, composer: &str) {
        if self.busy {
            return;
        }
        let typed = without_line_breaks(composer);
        if typed == self.input {
            return;
        }
        let held = self
            .visible()
            .get(self.cursor())
            .map(|choice| choice.id.clone());
        self.input = typed;
        self.follow(held.as_deref());
    }

    /// Moves the list's cursor by `delta` rows, wrapping at both ends.
    /// False when there is no row to move to, or while busy.
    pub fn move_selection(&mut self, delta: isize) -> bool {
        if self.busy {
            return false;
        }
        let Some((key, _, _)) = self.list_field() else {
            return false;
        };
        let count = self.visible().len();
        if count == 0 {
            return false;
        }
        let key = key.to_owned();
        let step = delta.rem_euclid(count as isize).unsigned_abs();
        let row = (self.cursor() + step) % count;
        self.cursors.insert(key, row);
        true
    }

    /// Checks or unchecks the cursor's row of a checkbox list. False when
    /// the tab has no checkbox list or no row is left, or while busy.
    pub fn toggle(&mut self) -> bool {
        if self.busy {
            return false;
        }
        let Some((key, true, _)) = self.list_field() else {
            return false;
        };
        let key = key.to_owned();
        let Some(id) = self
            .visible()
            .get(self.cursor())
            .map(|choice| choice.id.clone())
        else {
            return false;
        };
        let set = self.checked.entry(key).or_default();
        if !set.remove(&id) {
            set.insert(id);
        }
        true
    }

    /// Moves to another tab, `delta` steps along the rail and wrapping.
    /// `typed` is what the composer holds now: it is kept for this tab, and
    /// the text kept for the tab moved to is returned for the composer to
    /// hold (load it with no undo history, so a secret leaves no trace).
    /// `None` when nothing moved: one tab only, or busy.
    ///
    /// ```
    /// # use nym_core::form::Form;
    /// # let payload = serde_json::json!({"version": 1, "title": "T", "submit": {"command": "x {a}"},
    /// #     "tabs": [{"label": "A", "fields": [{"kind": "text", "key": "a"}]},
    /// #              {"label": "B", "fields": [{"kind": "text", "key": "a"}]}]});
    /// let mut form = Form::from_payload(&payload).unwrap();
    /// assert_eq!(form.move_tab(1, "typed on A").as_deref(), Some(""));
    /// assert_eq!(form.move_tab(-1, "").as_deref(), Some("typed on A"));
    /// ```
    pub fn move_tab(&mut self, delta: isize, typed: &str) -> Option<String> {
        let count = self.tabs.len();
        if self.busy || count <= 1 {
            return None;
        }
        typed.clone_into(&mut self.drafts[self.active]);
        let step = delta.rem_euclid(count as isize).unsigned_abs();
        self.active = (self.active + step) % count;
        let incoming = self.drafts[self.active].clone();
        self.input = without_line_breaks(&incoming);
        self.clamp();
        Some(incoming)
    }

    /// Enter: the line the active tab's command asks to send, with the
    /// composer's text (`typed`) and the selection put in its place, each
    /// value quoted when it holds white space. The form turns busy when
    /// there is a line to send.
    ///
    /// ```
    /// # use nym_core::form::{Form, Submit};
    /// # let payload = serde_json::json!({"version": 1, "title": "T", "submit": {"command": "name set {v}"},
    /// #     "tabs": [{"label": "A", "fields": [{"kind": "text", "key": "v"}]}]});
    /// let mut form = Form::from_payload(&payload).unwrap();
    /// assert_eq!(form.submit("two words"), Submit::Send("/name set 'two words'".into()));
    /// assert!(form.is_busy());
    /// ```
    pub fn submit(&mut self, typed: &str) -> Submit {
        if self.busy {
            return Submit::Busy;
        }
        self.set_input(typed);
        let template = &self.tab().template;
        let values = self.values();
        let named: Vec<&str> = values
            .iter()
            .filter(|(key, _)| template.contains(&format!("{{{key}}}")))
            .map(|(_, value)| value.as_str())
            .collect();
        if !named.is_empty() && named.iter().all(|value| value.is_empty()) {
            return Submit::Close;
        }
        let line = quote::substitute(template, &values);
        let line = pytext::strip(&line);
        if line.is_empty() {
            return Submit::Close;
        }
        self.busy = true;
        Submit::Send(format!("/{line}"))
    }

    fn tab(&self) -> &Tab {
        &self.tabs[self.active]
    }

    /// The first list field: its key, whether it is a checkbox list, its
    /// choices.
    fn list_field(&self) -> Option<(&str, bool, &[Choice])> {
        self.tab()
            .fields
            .iter()
            .find_map(|field| match &field.kind {
                Kind::List { multiple, choices } => {
                    Some((field.key.as_str(), *multiple, &choices[..]))
                }
                Kind::Search { .. } | Kind::Text { .. } => None,
            })
    }

    /// The list's choices the typed text leaves: those whose label, id or
    /// meta holds it, case folded by lowercasing (D86). Whatever the tab's
    /// fields, the typed text filters the list, as in Python.
    fn visible(&self) -> Vec<&Choice> {
        let Some((_, _, choices)) = self.list_field() else {
            return Vec::new();
        };
        let needle = pytext::strip(&self.input).to_lowercase();
        if needle.is_empty() {
            return choices.iter().collect();
        }
        choices
            .iter()
            .filter(|choice| {
                [&choice.label, &choice.id, &choice.meta]
                    .iter()
                    .any(|text| text.to_lowercase().contains(&needle))
            })
            .collect()
    }

    fn cursor(&self) -> usize {
        let Some((key, _, _)) = self.list_field() else {
            return 0;
        };
        let count = self.visible().len();
        let stored = self.cursors.get(key).copied().unwrap_or(0);
        stored.min(count.saturating_sub(1))
    }

    /// Puts the cursor where a changed filter leaves it: on the row it was
    /// on when that row is still listed, else on the first row. Both clients
    /// do this (`conformance/cli/forms/README.md`): a row number carried
    /// over from the longer list lands on an unrelated row, usually the last.
    fn follow(&mut self, held: Option<&str>) {
        let Some((key, _, _)) = self.list_field() else {
            return;
        };
        let key = key.to_owned();
        let row = held
            .and_then(|id| self.visible().iter().position(|choice| choice.id == id))
            .unwrap_or(0);
        self.cursors.insert(key, row);
    }

    /// Pulls the stored cursor back inside the rows the filter leaves.
    fn clamp(&mut self) {
        if let Some((key, _, _)) = self.list_field() {
            let key = key.to_owned();
            let row = self.cursor();
            self.cursors.insert(key, row);
        }
    }

    /// Each field key of the active tab with its value, in field order (a
    /// repeated key keeps its first place and its last value): the radio
    /// list's cursor row, the checkbox list's checked ids sorted, or the
    /// typed text, each quoted.
    fn values(&self) -> Vec<(String, String)> {
        let list = self.list_field();
        let radio = match list {
            Some((_, false, _)) => self
                .visible()
                .get(self.cursor())
                .copied()
                .map(|choice| choice.id.as_str()),
            _ => None,
        };
        let ticked: Vec<&str> = match list {
            Some((key, true, _)) => self
                .checked
                .get(key)
                .map(|set| set.iter().map(String::as_str).collect())
                .unwrap_or_default(),
            _ => Vec::new(),
        };
        let mut values: Vec<(String, String)> = Vec::new();
        for field in &self.tab().fields {
            let value = match &field.kind {
                Kind::List {
                    multiple: false, ..
                } => quote::quote_value(radio.unwrap_or("")),
                Kind::List { multiple: true, .. } => ticked
                    .iter()
                    .map(|id| quote::quote_value(id))
                    .collect::<Vec<_>>()
                    .join(" "),
                Kind::Search { .. } | Kind::Text { .. } => quote::quote_value(&self.input),
            };
            match values.iter_mut().find(|(key, _)| *key == field.key) {
                Some(slot) => slot.1 = value,
                None => values.push((field.key.clone(), value)),
            }
        }
        values
    }
}

fn without_line_breaks(text: &str) -> String {
    text.chars().filter(|c| !matches!(c, '\r' | '\n')).collect()
}
