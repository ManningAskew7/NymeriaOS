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
//!
//! The same anchors name what `/undo` and `/retry` take back
//! ([`rewind_target`]).

use serde_json::Value;

use crate::event::JsonMap;
use crate::state::copy::truthy_text;
use crate::state::{Entry, UserMessage, absorbed_entry};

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

/// The id to rewind the thread to (`POST /threads/{id}/rewind`
/// `to_message_id`) so that exactly the exchange `user` began goes: `None`
/// when the thread does not end with that message.
///
/// A rewind to a message removes it and everything after it, so the
/// message must be the last user message the thread holds. That is the
/// history's last entry that stands for one: a typed message, a hidden
/// wakeup stub (`include_hidden_anchors`), the last input of a queued batch,
/// or a compaction or tool-expiry notice (each a user message on the
/// server). Only a typed message, or a queued input typed by a user, can
/// be `user`'s; anything else after it means something ran since.
///
/// The same message is the same text and the same files, read as the
/// loader reads a history entry ([`crate::history::session_from_history`]).
/// The server puts its own notes about the files (where it saved them)
/// above the text of a message with files, each ending in a blank line, and
/// may add a line about an image under it, so a message with files is the
/// same when its text is the whole or stands after a blank line and ends
/// the entry or a line. Anything else is not the same, so a message the
/// server shows differently (a thread set to show prompt metadata) is
/// refused rather than guessed at.
#[must_use]
pub fn rewind_target(history: &Value, user: &UserMessage) -> Option<String> {
    let entry = entries(history)
        .iter()
        .rev()
        .filter_map(Value::as_object)
        .find(|entry| stands_for_a_user_message(entry))?;
    if role(entry) == "system" {
        let input = entry
            .get("queued_batch")
            .and_then(|batch| batch.get("inputs"))
            .and_then(Value::as_array)
            .and_then(|inputs| inputs.last())
            .and_then(Value::as_object)?;
        let Some(Entry::User(queued)) = absorbed_entry(input, &[]) else {
            return None;
        };
        return message_id(input)
            .filter(|_| user.attachments.is_empty() && queued.text == user.text);
    }
    if entry.get("hidden") == Some(&Value::Bool(true))
        || !truthy_text(entry.get("autonomous_source")).is_empty()
    {
        return None;
    }
    let stored = crate::history::user(entry);
    let names = |message: &UserMessage| {
        let mut names: Vec<String> = message
            .attachments
            .iter()
            .map(|attachment| attachment.name.clone())
            .collect();
        names.sort();
        names
    };
    let same_text = stored.text == user.text
        || (!user.attachments.is_empty() && follows_notes(&stored.text, &user.text));
    message_id(entry).filter(|_| same_text && names(&stored) == names(user))
}

/// An entry of the history that is a user message on the server.
fn stands_for_a_user_message(entry: &JsonMap) -> bool {
    match role(entry).as_str() {
        "user" | "human" => true,
        "system" => matches!(
            entry.get("kind").and_then(Value::as_str),
            Some("queued_batch" | "compaction_notice" | "tool_expiry_notice")
        ),
        _ => false,
    }
}

/// `text` stands in `content` after a blank line, and ends it or a line.
fn follows_notes(content: &str, text: &str) -> bool {
    !text.is_empty()
        && content.match_indices('\n').any(|(at, _)| {
            content[..at].ends_with('\n')
                && content[at + 1..]
                    .strip_prefix(text)
                    .is_some_and(|after| after.is_empty() || after.starts_with('\n'))
        })
}

fn message_id(item: &JsonMap) -> Option<String> {
    item.get("message_id")
        .and_then(Value::as_str)
        .filter(|id| !id.is_empty())
        .map(str::to_owned)
}

fn role(entry: &JsonMap) -> String {
    ["role", "type"]
        .iter()
        .find_map(|key| {
            entry
                .get(*key)
                .and_then(Value::as_str)
                .filter(|role| !role.is_empty())
        })
        .unwrap_or_default()
        .to_lowercase()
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
    match role(entry).as_str() {
        "user" | "human" => message_id(entry).into_iter().collect(),
        "system" => entry
            .get("queued_batch")
            .and_then(|batch| batch.get("inputs"))
            .and_then(Value::as_array)
            .map(|inputs| {
                inputs
                    .iter()
                    .filter_map(Value::as_object)
                    .filter_map(message_id)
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

    /// The message this client drew for `text`, with files of these names.
    fn sent(text: &str, files: &[&str]) -> UserMessage {
        UserMessage {
            text: text.to_owned(),
            attachments: files
                .iter()
                .map(|name| crate::state::Attachment {
                    name: (*name).to_owned(),
                    ..crate::state::Attachment::default()
                })
                .collect(),
            ..UserMessage::default()
        }
    }

    fn with_files(content: &str, message_id: &str, files: &[&str]) -> Value {
        let attachments: Vec<Value> = files
            .iter()
            .map(|name| json!({"name": name, "type": "document"}))
            .collect();
        json!({"role": "user", "content": content, "message_id": message_id,
            "attachments": attachments})
    }

    #[test]
    fn the_target_is_the_last_message_when_it_is_the_one_sent() {
        let history = json!({"messages": [
            user(1, "hello", "m-1"), reply(2, "a"), user(3, "again", "m-2"), reply(4, "b"),
        ]});
        assert_eq!(
            rewind_target(&history, &sent("again", &[])),
            Some("m-2".to_owned())
        );
        assert_eq!(
            rewind_target(&history, &sent("hello", &[])),
            None,
            "an earlier message is never the target: the one after it would go too"
        );
        let ends_on_the_message = json!([user(1, "hello", "m-1")]);
        assert_eq!(
            rewind_target(&ends_on_the_message, &sent("hello", &[])),
            Some("m-1".to_owned()),
            "no reply yet"
        );
    }

    #[test]
    fn anything_that_stands_for_a_later_message_makes_it_no_target() {
        let later = [
            stub(5, "wake-1"),
            user(5, "from the phone", "m-9"),
            json!({"role": "user", "content": "hello", "message_id": "m-9",
                "autonomous_source": "todo"}),
            json!({"role": "system", "kind": "compaction_notice", "content": "Context compacted"}),
            json!({"role": "system", "kind": "tool_expiry_notice", "content": "[System: x]"}),
            json!({"role": "system", "kind": "queued_batch", "queued_batch": {"id": "b",
                "inputs": [{"text": "hello", "source": "system", "message_id": "q-1"}]}}),
            json!({"role": "user", "content": "hello"}),
        ];
        for entry in later {
            let history = json!([
                user(1, "hello", "m-1"),
                reply(2, "a"),
                entry.clone(),
                reply(6, "b")
            ]);
            assert_eq!(
                rewind_target(&history, &sent("hello", &[])),
                None,
                "{entry}"
            );
        }
        // Entries that are no message of their own do not count.
        let history = json!([
            user(1, "hello", "m-1"),
            json!({"role": "system", "kind": "fallback_notice", "content": "swapped"}),
            reply(2, "a"),
            json!({"role": "system", "content": "a system message"}),
        ]);
        assert_eq!(
            rewind_target(&history, &sent("hello", &[])),
            Some("m-1".to_owned())
        );
    }

    #[test]
    fn the_same_message_is_the_same_text_and_files() {
        let plain = json!([user(1, "hello", "m-1")]);
        for drawn in [
            sent("hello ", &[]),
            sent("Hello", &[]),
            sent("hello", &["a.md"]),
        ] {
            assert_eq!(rewind_target(&plain, &drawn), None, "{drawn:?}");
        }
        // Prompt metadata shown on the thread: refused, never guessed at.
        let stamped = json!([user(
            1,
            "[Current Time: now (UTC)]\n[Trigger: CLI]\n\nhello",
            "m-1"
        )]);
        assert_eq!(rewind_target(&stamped, &sent("hello", &[])), None);
        // A text that only ends the same way.
        let longer = json!([user(1, "oh\n\nhello", "m-1")]);
        assert_eq!(
            rewind_target(&longer, &sent("hello", &[])),
            None,
            "no files"
        );
        // A message that starts with a mention, kept here as typed.
        let mention = json!([user(1, "@bob hi", "m-1")]);
        assert_eq!(
            rewind_target(&mention, &sent("@bob hi", &[])),
            Some("m-1".to_owned())
        );
        // Text is compared as the client draws it: cleaned.
        let escaped = json!([user(1, "hi\u{1b}[31m there", "m-1")]);
        assert_eq!(
            rewind_target(&escaped, &sent("hi there", &[])),
            Some("m-1".to_owned())
        );
    }

    #[test]
    fn a_message_with_files_is_found_under_the_servers_notes() {
        let notes = "The user attached 2 files in your sandbox under /w. Use file_read.\n\
                     - a.md (1 KB) at /w/a.md\n- b.pdf (3 KB) at /w/b.pdf\n\n";
        let image = "[Attached image saved to: /w/img.png\nYou can already see this image.]\n\n";
        let both = sent("compare them", &["b.pdf", "a.md"]);
        for content in [
            format!("{notes}compare them"),
            format!("{image}{notes}compare them"),
            format!("{notes}compare them\n[img.png was resized to fit]"),
            "compare them".to_owned(),
        ] {
            let history = json!([with_files(&content, "m-1", &["a.md", "b.pdf"])]);
            assert_eq!(
                rewind_target(&history, &both),
                Some("m-1".to_owned()),
                "{content:?}"
            );
        }
        for (content, files) in [
            (format!("{notes}compare them"), vec!["a.md"]),
            (format!("{notes}compare them"), vec!["a.md", "c.md"]),
            (format!("{notes}compare them too"), vec!["a.md", "b.pdf"]),
            (format!("{notes}xcompare them"), vec!["a.md", "b.pdf"]),
            (format!("{notes}\ncompare"), vec!["a.md", "b.pdf"]),
            // Only a blank line ends the notes: a line of a longer message
            // is no message of its own.
            (
                "see the list\ncompare them".to_owned(),
                vec!["a.md", "b.pdf"],
            ),
        ] {
            let history = json!([with_files(&content, "m-1", &files)]);
            assert_eq!(
                rewind_target(&history, &both),
                None,
                "{content:?} {files:?}"
            );
        }
        // A lone file is sent as `[attachment]`.
        let lone = json!([with_files(
            "The user attached 1 file.\n\n[attachment]",
            "m-1",
            &["a.md"]
        )]);
        assert_eq!(
            rewind_target(&lone, &sent("[attachment]", &["a.md"])),
            Some("m-1".to_owned())
        );
        // The message as a reopened thread drew it: the stored text whole.
        let stored = format!("{notes}compare them");
        let history = json!([with_files(&stored, "m-1", &["a.md", "b.pdf"])]);
        let reopened = crate::history::session_from_history(&history, Some("t"));
        let Some(crate::state::Entry::User(drawn)) = reopened.transcript.first() else {
            panic!("a user message");
        };
        assert_eq!(rewind_target(&history, drawn), Some("m-1".to_owned()));
    }

    #[test]
    fn a_message_a_turn_picked_up_is_its_queued_input() {
        let batch = |inputs: Value| {
            json!({"role": "system", "kind": "queued_batch",
                "queued_batch": {"id": "b", "total": 2, "inputs": inputs}})
        };
        let history = json!([
            user(1, "first", "m-1"),
            reply(2, "a"),
            batch(
                json!([{"text": "one", "source": "user", "message_id": "q-1"},
                         {"text": "two", "source": "user", "message_id": "q-2"}])
            ),
            reply(4, "b"),
        ]);
        assert_eq!(
            rewind_target(&history, &sent("two", &[])),
            Some("q-2".to_owned())
        );
        assert_eq!(
            rewind_target(&history, &sent("one", &[])),
            None,
            "two came after it"
        );
        let no_id = json!([batch(json!([{"text": "two", "source": "user"}]))]);
        assert_eq!(rewind_target(&no_id, &sent("two", &[])), None);
    }
}
