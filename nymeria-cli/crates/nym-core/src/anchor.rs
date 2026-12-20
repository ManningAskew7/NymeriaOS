//! A running turn's anchor in a loaded history: the user message the turn
//! answers, named by the thread's status (`turn.user_message_id`).
//!
//! A thread opened while a turn runs on it is drawn up to and including
//! that message, and the turn then comes from its start through the attach
//! stream (`watch`), so nothing of it is printed twice. The history must be
//! loaded with `include_hidden_anchors=true`: an autonomous turn's anchor is
//! a wakeup the default history leaves out, and that flag puts it back as a
//! stub `{"role": "user", "hidden": true, "content": "", "message_id": ...}`
//! that [`crate::history::session_from_history`] never draws.
//!
//! Only `message_id` is an anchor. An entry's `id` is positional (it shifts
//! when stubs are included), and assistant entries carry no `message_id`.
//! A queued batch carries one per input, under `queued_batch.inputs`.

use serde_json::Value;

use crate::event::JsonMap;

/// The anchors of a loaded history, hidden stubs and queued inputs
/// included, and the ones its last entry holds.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Anchors {
    ids: Vec<String>,
    /// The anchors of the history's last entry: the history ends at each of
    /// them, with nothing after it.
    last: Vec<String>,
}

impl Anchors {
    /// The anchors of `history`: the endpoint's body (`{"messages": [...]}`)
    /// or the bare message list.
    #[must_use]
    pub fn of(history: &Value) -> Self {
        let entries = entries(history);
        let mut ids = Vec::new();
        for entry in entries {
            ids.extend(entry_anchors(entry));
        }
        let last = entries
            .iter()
            .rev()
            .find(|entry| entry.is_object())
            .map(entry_anchors)
            .unwrap_or_default();
        Self { ids, last }
    }

    /// The history holds the message `id`.
    #[must_use]
    pub fn contains(&self, id: &str) -> bool {
        self.ids.iter().any(|known| known == id)
    }

    /// The history ends at the message `id`: nothing follows it.
    #[must_use]
    pub fn ends_at(&self, id: &str) -> bool {
        self.last.iter().any(|known| known == id)
    }

    /// Every anchor, in history order.
    #[must_use]
    pub fn ids(&self) -> &[String] {
        &self.ids
    }
}

/// `history` up to and including the entry that holds the message
/// `anchor`, in the shape it came in; `None` when no entry holds it.
#[must_use]
pub fn trim_after(history: &Value, anchor: &str) -> Option<Value> {
    let entries = entries(history);
    let index = entries
        .iter()
        .position(|entry| entry_anchors(entry).iter().any(|id| id == anchor))?;
    let kept = Value::Array(entries[..=index].to_vec());
    Some(match history {
        Value::Object(body) => {
            let mut body = body.clone();
            body.insert("messages".to_owned(), kept);
            Value::Object(body)
        }
        _ => kept,
    })
}

fn entries(history: &Value) -> &[Value] {
    let list = match history {
        Value::Object(body) => body.get("messages").and_then(Value::as_array),
        Value::Array(items) => Some(items),
        _ => None,
    };
    list.map_or(&[], Vec::as_slice)
}

/// The message ids an entry holds: a user entry's own (a hidden stub's
/// too), or each input of a queued batch.
fn entry_anchors(entry: &Value) -> Vec<String> {
    let Some(entry) = entry.as_object() else {
        return Vec::new();
    };
    let role = ["role", "type"]
        .iter()
        .find_map(|key| {
            entry
                .get(*key)
                .and_then(Value::as_str)
                .filter(|role| !role.is_empty())
        })
        .unwrap_or_default()
        .to_lowercase();
    let id = |item: &JsonMap| {
        item.get("message_id")
            .and_then(Value::as_str)
            .filter(|id| !id.is_empty())
            .map(str::to_owned)
    };
    match role.as_str() {
        "user" | "human" => id(entry).into_iter().collect(),
        "system" => entry
            .get("queued_batch")
            .and_then(|batch| batch.get("inputs"))
            .and_then(Value::as_array)
            .map(|inputs| {
                inputs
                    .iter()
                    .filter_map(Value::as_object)
                    .filter_map(id)
                    .collect()
            })
            .unwrap_or_default(),
        _ => Vec::new(),
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::history::session_from_history;
    use crate::state::Entry;

    fn user(n: u32, text: &str, message_id: &str) -> Value {
        json!({"id": format!("t-{n}"), "role": "user", "content": text, "message_id": message_id})
    }

    fn reply(n: u32, text: &str) -> Value {
        json!({"id": format!("t-{n}"), "role": "assistant", "content": text})
    }

    fn stub(n: u32, message_id: &str) -> Value {
        json!({"id": format!("t-{n}"), "role": "user", "hidden": true, "content": "", "message_id": message_id})
    }

    #[test]
    fn the_history_is_kept_up_to_and_including_the_anchor_in_its_own_shape() {
        let history = json!({"thread_id": "t", "messages": [
            user(1, "one", "m-1"), reply(2, "a"), user(3, "two", "m-2"), reply(4, "partial"),
        ]});
        let trimmed = trim_after(&history, "m-2").expect("the anchor is there");
        assert_eq!(
            trimmed,
            json!({"thread_id": "t", "messages": [user(1, "one", "m-1"), reply(2, "a"), user(3, "two", "m-2")]})
        );
        let bare = Value::Array(history["messages"].as_array().unwrap().clone());
        assert_eq!(
            trim_after(&bare, "m-1"),
            Some(json!([user(1, "one", "m-1")])),
            "a bare list stays a list"
        );
        assert_eq!(trim_after(&history, "m-9"), None, "not found is said");
    }

    #[test]
    fn a_hidden_anchor_is_found_and_still_never_drawn() {
        let history = json!({"messages": [
            user(1, "one", "m-1"), reply(2, "a"), stub(3, "wake-1"), reply(4, "the task's reply"),
        ]});
        let anchors = Anchors::of(&history);
        assert!(anchors.contains("wake-1"));
        assert!(!anchors.ends_at("wake-1"), "the reply follows it");
        let trimmed = trim_after(&history, "wake-1").expect("found");
        assert!(Anchors::of(&trimmed).ends_at("wake-1"));
        let session = session_from_history(&trimmed, Some("t"));
        assert_eq!(session.transcript.len(), 2, "{:?}", session.transcript);
        assert!(
            matches!(&session.transcript[..], [Entry::User(first), Entry::Assistant(_)] if first.text == "one")
        );
    }

    #[test]
    fn only_message_ids_are_anchors_never_the_positional_entry_id() {
        let history = json!({"messages": [user(1, "one", "m-1"), reply(2, "a")]});
        assert_eq!(trim_after(&history, "t-1"), None);
        assert_eq!(trim_after(&history, "t-2"), None);
        assert!(!Anchors::of(&history).contains("t-1"));
        assert_eq!(Anchors::of(&history).ids(), ["m-1".to_owned()]);
    }

    #[test]
    fn a_queued_input_is_an_anchor_of_its_batch_entry() {
        let batch = json!({"id": "t-3", "role": "system", "kind": "queued_batch",
            "queued_batch": {"id": "b", "total": 2, "inputs": [
                {"text": "x", "message_id": "q-1"}, {"text": "y", "message_id": "q-2"}]}});
        let history = json!([user(1, "one", "m-1"), batch.clone(), reply(4, "r")]);
        let anchors = Anchors::of(&history);
        assert_eq!(anchors.ids(), ["m-1", "q-1", "q-2"].map(str::to_owned));
        assert_eq!(
            trim_after(&history, "q-2"),
            Some(json!([user(1, "one", "m-1"), batch]))
        );
    }

    #[test]
    fn the_end_is_the_last_entry_whatever_it_is() {
        let ends_on_user = json!([reply(1, "a"), user(2, "q", "m-2")]);
        assert!(Anchors::of(&ends_on_user).ends_at("m-2"));
        let ends_on_reply = json!([user(1, "q", "m-1"), reply(2, "a")]);
        assert!(!Anchors::of(&ends_on_reply).ends_at("m-1"));
        let ends_on_garbage = json!([user(1, "q", "m-1"), 5]);
        assert!(
            Anchors::of(&ends_on_garbage).ends_at("m-1"),
            "an entry that is not an object is skipped, as the loader skips it"
        );
        assert_eq!(Anchors::of(&json!({"messages": "x"})), Anchors::default());
        let no_id = json!([{"role": "user", "content": "q"}]);
        assert!(Anchors::of(&no_id).ids().is_empty());
    }
}
