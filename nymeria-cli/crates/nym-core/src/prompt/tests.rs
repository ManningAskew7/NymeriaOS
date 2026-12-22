//! Prompt forms, answers and outcome lines (D131 to D135), worded as the
//! Python client words them. An id in a test's name (`p5_`) groups it with the
//! session's tests of the same behavior (`nym-cli`
//! `chat/model/tests/prompts.rs`).

use serde_json::{Value, json};

use super::*;
use crate::event::parse;
use crate::form::Row;

fn event(payload: &Value) -> Event {
    parse(&payload.to_string(), None).expect("an event").event
}

fn hook_event(fields: &Value) -> Prompt {
    let mut payload = json!({"type": "hook_approval", "record_id": "r-1", "thread_id": "t-1",
        "tool_name": "bash", "tool_args_preview": "{\"command\": \"ls\"}"});
    merge(&mut payload, fields);
    Prompt::from_event(&event(&payload)).expect("a prompt")
}

fn swap_event(fields: &Value) -> Prompt {
    let mut payload = json!({"type": "fallback_prompt", "record_id": "s-1", "thread_id": "t-1",
        "kind": "transport", "from_model": "model-a", "to_model": "model-b",
        "reason": "overloaded", "http_status": 529,
        "hold_options": [600, 3600, 7200, 28800], "allow_permanent": true,
        "default_hold_seconds": 3600});
    merge(&mut payload, fields);
    Prompt::from_event(&event(&payload)).expect("a prompt")
}

fn merge(payload: &mut Value, fields: &Value) {
    for (key, value) in fields.as_object().expect("fields") {
        payload[key] = value.clone();
    }
}

/// The form's rows as (id, label, meta, description, current).
fn rows(prompt: &Prompt) -> Vec<(String, String, String, String, bool)> {
    let form = prompt.form();
    let list = form.list().expect("a list");
    list.rows
        .iter()
        .map(|row: &Row<'_>| {
            (
                row.id.to_owned(),
                row.label.to_owned(),
                row.meta.to_owned(),
                row.description.to_owned(),
                row.current,
            )
        })
        .collect()
}

fn ids(prompt: &Prompt) -> Vec<String> {
    rows(prompt).into_iter().map(|row| row.0).collect()
}

/// The id of the row the form's cursor opens on.
fn opens_on(prompt: &Prompt) -> String {
    let form = prompt.form();
    let list = form.list().expect("a list");
    list.rows[list.cursor].id.to_owned()
}

fn resolved(payload: &Value) -> Resolved {
    Resolved::from_event(&event(payload)).expect("an outcome")
}

// P1: a hook approval.

#[test]
fn p1_a_hook_approval_asks_with_its_preview_beside_approve() {
    let prompt = hook_event(&json!({"prompt": "Allow a shell command?"}));
    let form = prompt.form();
    assert_eq!(form.title(), "Allow a shell command?");
    assert_eq!(form.tabs().collect::<Vec<_>>(), ["Approval"]);
    assert_eq!(
        form.footer(),
        "Enter decide · Esc later (/hooks approvals) · no answer = deny"
    );
    assert_eq!(
        rows(&prompt),
        [
            (
                "approve".into(),
                "Approve bash".into(),
                r#"{"command": "ls"}"#.into(),
                String::new(),
                false
            ),
            (
                "deny".into(),
                "Deny".into(),
                String::new(),
                "The agent is told not to retry.".into(),
                false
            ),
        ]
    );
    assert_eq!(opens_on(&prompt), "approve");
    assert_eq!(
        prompt.arrival(),
        "Approval needed: bash (Allow a shell command?)"
    );
    assert_eq!((prompt.record_id(), prompt.thread_id()), ("r-1", "t-1"));
}

#[test]
fn p1_a_hook_without_a_question_or_tool_name_uses_pythons_defaults() {
    let prompt = hook_event(&json!({"tool_name": "", "prompt": "  "}));
    assert_eq!(prompt.form().title(), "Approve tool call a tool?");
    assert_eq!(rows(&prompt)[0].1, "Approve a tool");
    assert_eq!(prompt.arrival(), "Approval needed: a tool");
}

#[test]
fn p1_the_preview_is_one_clean_line_cut_to_sixty_cells() {
    let long = "x".repeat(100);
    let prompt = hook_event(&json!({"tool_args_preview": long}));
    let meta = rows(&prompt)[0].2.clone();
    assert_eq!(meta, format!("{}...", "x".repeat(57)));
    // Wide characters are cut whole, and the cut is trimmed before "...".
    let wide = format!("ab {}", "語".repeat(40));
    let meta = rows(&hook_event(&json!({"tool_args_preview": wide})))[0]
        .2
        .clone();
    assert_eq!(meta, format!("ab {}...", "語".repeat(27)));
    assert_eq!(crate::text::width(&meta), 60);
    let messy = "{\"a\":\n  1,\t\"b\": \"\u{1b}[31mred\u{1b}[0m\"}";
    let meta = rows(&hook_event(&json!({"tool_args_preview": messy})))[0]
        .2
        .clone();
    assert_eq!(meta, r#"{"a": 1, "b": "red"}"#);
    let exact = "y".repeat(60);
    assert_eq!(
        rows(&hook_event(&json!({"tool_args_preview": exact.clone()})))[0].2,
        exact
    );
}

#[test]
fn p1_a_hook_row_answers_approved_or_not_and_nothing_else() {
    let prompt = hook_event(&json!({}));
    assert_eq!(
        prompt.answer("approve"),
        Some(Answer::Hook { approved: true })
    );
    assert_eq!(
        prompt.answer("deny"),
        Some(Answer::Hook { approved: false })
    );
    assert_eq!(prompt.answer("permanent"), None);
    assert_eq!(prompt.answer("3600"), None);
}

// P2: a model swap.

#[test]
fn p2_a_swap_lists_a_row_per_hold_with_the_default_marked() {
    let prompt = swap_event(&json!({}));
    let form = prompt.form();
    assert_eq!(
        form.title(),
        "model-a is failing (overloaded, HTTP 529). Swap to model-b?"
    );
    assert_eq!(form.tabs().collect::<Vec<_>>(), ["Model swap"]);
    assert_eq!(
        form.footer(),
        "Enter decide · Esc later (/fallback approvals) · no answer = auto-swap"
    );
    let decline = "The turn fails with the original provider error.";
    assert_eq!(
        rows(&prompt),
        [
            (
                "600".into(),
                "Swap for 10 min".into(),
                String::new(),
                String::new(),
                false
            ),
            (
                "3600".into(),
                "Swap for 1 hour".into(),
                String::new(),
                String::new(),
                true
            ),
            (
                "7200".into(),
                "Swap for 2 hours".into(),
                String::new(),
                String::new(),
                false
            ),
            (
                "28800".into(),
                "Swap for 8 hours".into(),
                String::new(),
                String::new(),
                false
            ),
            (
                "permanent".into(),
                "Swap until reverted".into(),
                String::new(),
                "Hold the fallback until /fallback revert.".into(),
                false
            ),
            (
                "deny".into(),
                "Don't swap".into(),
                String::new(),
                decline.into(),
                false
            ),
        ]
    );
    assert_eq!(opens_on(&prompt), "3600");
    assert_eq!(prompt.arrival(), "Swap models? model-a is failing");
}

#[test]
fn p2_the_answer_carries_the_hold_in_seconds() {
    let prompt = swap_event(&json!({"hold_options": [0, 600]}));
    let swap = |hold, permanent| Answer::Swap {
        approved: true,
        hold_seconds: hold,
        hold_permanent: permanent,
    };
    assert_eq!(
        prompt.answer("0"),
        Some(swap(Some(0), false)),
        "this turn only stays 0 s"
    );
    assert_eq!(prompt.answer("600"), Some(swap(Some(600), false)));
    assert_eq!(prompt.answer("permanent"), Some(swap(None, true)));
    assert_eq!(
        prompt.answer("deny"),
        Some(Answer::Swap {
            approved: false,
            hold_seconds: None,
            hold_permanent: false
        })
    );
    assert_eq!(prompt.answer("3600"), None, "not offered");
    assert_eq!(prompt.answer("approve"), None);
    assert_eq!(rows(&prompt)[0].1, "Swap for this turn");
}

#[test]
fn p2_until_reverted_only_when_allowed_and_the_decline_by_kind() {
    let prompt = swap_event(&json!({"kind": "refusal", "allow_permanent": false}));
    assert_eq!(
        prompt.form().title(),
        "model-a refused this turn. Swap to model-b?"
    );
    assert!(!ids(&prompt).contains(&"permanent".to_owned()));
    assert_eq!(prompt.answer("permanent"), None);
    let last = rows(&prompt).pop().expect("a row");
    assert_eq!(
        last.3,
        "Rewind and rephrase; if it still refuses, rewind further, compact the thread, or switch \
         models."
    );
    assert_eq!(
        prompt.arrival(),
        "Swap models? model-a refused this turn (a safety filter, often a false positive)"
    );
    // Missing: allowed, as Python defaults it.
    let mut payload = json!({"type": "fallback_prompt", "record_id": "s-2"});
    assert!(ids(&Prompt::from_event(&event(&payload)).unwrap()).contains(&"permanent".to_owned()));
    payload["allow_permanent"] = json!(null);
    assert!(ids(&Prompt::from_event(&event(&payload)).unwrap()).contains(&"permanent".to_owned()));
}

#[test]
fn p2_the_default_hold_falls_back_as_python_marks_it() {
    let marked = |fields: Value| opens_on(&swap_event(&fields));
    assert_eq!(
        marked(json!({"default_hold_seconds": null})),
        "7200",
        "none: the 2 h row"
    );
    assert_eq!(
        marked(json!({"hold_options": [0, 600], "default_hold_seconds": 0})),
        "0"
    );
    assert_eq!(
        marked(json!({"default_hold_seconds": 999})),
        "7200",
        "not offered: 2 h"
    );
    assert_eq!(
        marked(json!({"hold_options": [60, 600], "default_hold_seconds": 999})),
        "60",
        "no 2 h row: the first"
    );
    assert_eq!(marked(json!({"default_hold_seconds": "junk"})), "7200");
    assert_eq!(
        marked(json!({"hold_options": [0, 60], "default_hold_seconds": -5})),
        "0"
    );
    // Below zero is this turn only (Python's `max(0, ...)`), not the 2 h
    // row, wherever the 0 s row is listed.
    assert_eq!(
        marked(json!({"hold_options": [60, 7200, 0], "default_hold_seconds": -5})),
        "0"
    );
}

#[test]
fn p2_holds_the_server_would_refuse_are_not_offered() {
    let prompt = swap_event(&json!({"hold_options": [600, -1, 604_801, "x", 600, 604_800]}));
    assert_eq!(ids(&prompt)[..2], ["600".to_owned(), "604800".to_owned()]);
    let prompt = swap_event(&json!({"hold_options": []}));
    assert_eq!(
        ids(&prompt)[..4],
        ["600", "3600", "7200", "28800"].map(str::to_owned)
    );
    let prompt = swap_event(&json!({"hold_options": "x"}));
    assert_eq!(
        ids(&prompt).len(),
        6,
        "the presets, until reverted, don't swap"
    );
}

#[test]
fn p2_a_failure_without_reason_or_status_is_a_provider_error() {
    let prompt =
        swap_event(&json!({"reason": "", "http_status": 0, "from_model": "", "to_model": ""}));
    assert_eq!(
        prompt.form().title(),
        "the model is failing (provider error). Swap to the fallback model?"
    );
}

// Reading prompts: events and the pending lists.

#[test]
fn a_prompt_needs_a_record_id_and_reads_the_same_from_the_list() {
    assert_eq!(
        Prompt::from_event(&event(&json!({"type": "hook_approval", "tool_name": "x"}))),
        None
    );
    assert_eq!(
        Prompt::from_event(&event(&json!({"type": "response", "content": "x"}))),
        None
    );
    let entry = json!({"record_id": "r-1", "thread_id": "t-1", "tool_name": "bash",
        "tool_args_preview": "{\"command\": \"ls\"}", "prompt": "", "is_autonomous": false});
    assert_eq!(Prompt::hook_entry(&entry), Some(hook_event(&json!({}))));
    assert_eq!(Prompt::hook_entry(&json!("r-1")), None);
    let entry = json!({"record_id": "s-1", "thread_id": "t-1", "kind": "transport",
        "from_model": "model-a", "to_model": "model-b", "reason": "overloaded",
        "http_status": 529, "hold_options": [600, 3600, 7200, 28800],
        "allow_permanent": true, "default_hold_seconds": 3600});
    assert_eq!(Prompt::swap_entry(&entry), Some(swap_event(&json!({}))));
}

#[test]
fn p7_a_prompt_on_another_thread_is_a_notice_naming_it() {
    let prompt = hook_event(&json!({"thread_id": "t-9\n"}));
    assert_eq!(
        prompt.elsewhere(),
        "/hooks approvals: bash waits on thread t-9."
    );
    // An ordinary thread id by its first eight characters.
    let id = "c62f0a1e-7d3b-4f7e-9a51-2f0d6b1c9e44";
    assert_eq!(
        swap_event(&json!({"thread_id": id})).elsewhere(),
        "/fallback approvals: a model swap waits on thread c62f0a1e."
    );
}

// P5: outcomes from the feed, every one worded.

#[test]
fn p5_every_hook_outcome_is_one_line() {
    let line = |outcome: &str, by: &str| {
        resolved(
            &json!({"type": "hook_approval_resolved", "record_id": "r-1",
            "tool_name": "bash", "outcome": outcome, "resolved_by": by}),
        )
        .line()
    };
    assert_eq!(line("approved", "default"), "Approved bash (default).");
    assert_eq!(line("approved", ""), "Approved bash.");
    assert_eq!(line("denied", "phone"), "Denied bash (phone).");
    assert_eq!(line("declined", ""), "Denied bash.");
    assert_eq!(line("timeout", "x"), "Approval timed out; bash was denied.");
    assert_eq!(line("aborted", ""), "Turn cancelled; bash was denied.");
    assert_eq!(line("stale", ""), "Approval for bash is no longer pending.");
    assert_eq!(line("weird", ""), "Approval for bash is no longer pending.");
    let nameless = resolved(&json!({"type": "hook_approval_resolved", "outcome": "approved"}));
    assert_eq!(nameless.line(), "Approved tool call.");
    assert_eq!(nameless.record_id, "");
    assert_eq!(nameless.outcome, Outcome::Approved);
}

#[test]
fn p5_every_swap_outcome_is_one_line() {
    let line = |fields: Value| {
        let mut payload = json!({"type": "fallback_prompt_resolved", "record_id": "s-1",
            "kind": "transport"});
        merge(&mut payload, &fields);
        resolved(&payload).line()
    };
    assert_eq!(
        line(json!({"outcome": "approved", "resolved_by": "default", "hold_seconds": 600})),
        "Model swap approved by default; on the fallback for 10 min."
    );
    assert_eq!(
        line(json!({"outcome": "approved", "hold_seconds": null})),
        "Model swap approved; on the fallback."
    );
    assert_eq!(
        line(json!({"outcome": "approved", "hold_seconds": 0})),
        "Model swap approved; on the fallback for this turn."
    );
    assert_eq!(
        line(json!({"outcome": "approved", "hold_permanent": true})),
        "Model swap approved; on the fallback until reverted."
    );
    assert_eq!(
        line(json!({"outcome": "declined", "resolved_by": "phone"})),
        "Model swap declined by phone; the turn fails with the original provider error."
    );
    assert_eq!(
        line(json!({"outcome": "declined", "kind": "refusal"})),
        "Model swap declined; the refusal stands."
    );
    assert_eq!(
        line(json!({"outcome": "denied", "kind": "refusal"})),
        "Model swap declined; the refusal stands."
    );
    assert_eq!(
        line(json!({"outcome": "timeout"})),
        "No answer in time; swapped to the fallback model."
    );
    assert_eq!(
        line(json!({"outcome": "aborted"})),
        "Turn cancelled; the model-swap prompt was dropped."
    );
    assert_eq!(
        line(json!({"outcome": "stale"})),
        "The model-swap prompt is no longer pending."
    );
    assert_eq!(
        line(json!({"outcome": ""})),
        "The model-swap prompt is no longer pending."
    );
}

#[test]
fn only_resolved_events_are_outcomes() {
    assert_eq!(
        Resolved::from_event(&event(&json!({"type": "hook_approval", "record_id": "r"}))),
        None
    );
    assert_eq!(Resolved::from_event(&event(&json!({"type": "done"}))), None);
    let cleaned = resolved(
        &json!({"type": "hook_approval_resolved", "tool_name": "rm\n-rf\u{1b}[2J",
        "outcome": "approved", "resolved_by": "a\tb"}),
    );
    assert_eq!(cleaned.line(), "Approved rm -rf (a b).");
}

// The resolve call's own answer (P1, P2, P8).

#[test]
fn p8_the_resolve_calls_answer_is_one_line_for_each_way_it_ends() {
    let hook = hook_event(&json!({}));
    let yes = Answer::Hook { approved: true };
    assert_eq!(
        hook.sent(yes, &Sent::Taken),
        "Approved bash.",
        "as the event, without who"
    );
    assert_eq!(
        hook.sent(Answer::Hook { approved: false }, &Sent::Taken),
        "Denied bash."
    );
    assert_eq!(
        hook.sent(yes, &Sent::Stale),
        "Approval for bash is no longer pending."
    );
    assert_eq!(
        hook.sent(yes, &Sent::Gone),
        "Approval for bash is no longer pending: it was answered elsewhere, timed out, or its \
         turn ended."
    );
    assert_eq!(
        hook.sent(yes, &Sent::Failed("connection refused.\n".to_owned())),
        "Could not answer the approval for bash: connection refused. If it still waits, /hooks \
         approvals lists it."
    );
    let swap = swap_event(&json!({}));
    let hold = |seconds| Answer::Swap {
        approved: true,
        hold_seconds: Some(seconds),
        hold_permanent: false,
    };
    assert_eq!(
        swap.sent(hold(3600), &Sent::Taken),
        "Model swap approved; on the fallback for 1 hour."
    );
    let no = swap.answer("deny").unwrap();
    assert_eq!(
        swap.sent(no, &Sent::Taken),
        "Model swap declined; the turn fails with the original provider error."
    );
    let refused = swap_event(&json!({"kind": "refusal"}));
    assert_eq!(
        refused.sent(no, &Sent::Taken),
        "Model swap declined; the refusal stands."
    );
    assert_eq!(
        swap.sent(no, &Sent::Gone),
        "The model-swap prompt is no longer pending: it was answered elsewhere, timed out, or \
         its turn ended."
    );
    assert_eq!(
        swap.sent(no, &Sent::Failed("timed out".to_owned())),
        "Could not answer the model-swap prompt: timed out. If it still waits, /fallback \
         approvals lists it."
    );
}

#[test]
fn an_own_answer_reads_the_same_from_the_event_once_who_is_cleared() {
    let hook = hook_event(&json!({}));
    let mut event = resolved(
        &json!({"type": "hook_approval_resolved", "record_id": "r-1",
        "tool_name": "bash", "outcome": "approved", "resolved_by": "default"}),
    );
    event.resolved_by.clear();
    assert_eq!(
        event.line(),
        hook.sent(Answer::Hook { approved: true }, &Sent::Taken)
    );
}

// The note above the form, the owner, and prompts told elsewhere.

#[test]
fn the_note_carries_every_argument_up_to_the_servers_cap_and_the_row_their_start() {
    let arguments = format!("{{\"command\": \"{}\"}}", "x".repeat(300));
    let prompt = hook_event(&json!({"tool_args_preview": arguments, "prompt": "Deploy?"}));
    assert_eq!(
        prompt.note(),
        format!("Approval needed: bash (Deploy?)\nArguments: {arguments}")
    );
    assert_eq!(rows(&prompt)[0].2, format!("{}...", &arguments[..57]));
    // A record read from disk is not cut by the server: cut here, marked.
    let long = "y".repeat(ARGUMENTS_CHARS + 500);
    let prompt = hook_event(&json!({"tool_args_preview": long}));
    let shown = prompt.note();
    let shown = shown.split_once("\nArguments: ").expect("arguments").1;
    assert_eq!(shown, format!("{}...", "y".repeat(ARGUMENTS_CHARS)));
    // Cleaned onto one line, as the row is.
    let prompt = hook_event(&json!({"tool_args_preview": "{\"a\":\n 1,\u{1b}[31m \"b\": 2}"}));
    assert_eq!(
        prompt.note(),
        "Approval needed: bash\nArguments: {\"a\": 1, \"b\": 2}"
    );
    // No arguments, or a swap: the arrival alone.
    let prompt = hook_event(&json!({"tool_args_preview": ""}));
    assert_eq!(prompt.note(), "Approval needed: bash");
    let prompt = swap_event(&json!({}));
    assert_eq!(prompt.note(), prompt.arrival());
}

#[test]
fn a_prompt_names_the_account_it_waits_for_exactly() {
    let entry = json!({"record_id": "r-1", "thread_id": "t-1", "user_id": "alice"});
    assert_eq!(
        Prompt::hook_entry(&entry).expect("a prompt").user_id(),
        "alice"
    );
    let entry = json!({"record_id": "s-1", "thread_id": "t-1", "user_id": "bob"});
    assert_eq!(
        Prompt::swap_entry(&entry).expect("a prompt").user_id(),
        "bob"
    );
    assert_eq!(hook_event(&json!({})).user_id(), "", "none named");
}

#[test]
fn prompts_told_on_other_threads_together_are_counted_in_one_line() {
    let one = hook_event(&json!({"thread_id": "t-2", "tool_name": "web_fetch"}));
    assert_eq!(told_elsewhere(std::slice::from_ref(&one)), one.elsewhere());
    let two = hook_event(&json!({"record_id": "r-2", "thread_id": "t-3", "tool_name": ""}));
    assert_eq!(
        told_elsewhere(&[one.clone(), two.clone()]),
        "2 prompts wait on other threads: /hooks approvals"
    );
    let swap = swap_event(&json!({"thread_id": "t-4\n"}));
    assert_eq!(
        told_elsewhere(&[swap.clone(), swap.clone()]),
        "2 prompts wait on other threads: /fallback approvals"
    );
    assert_eq!(
        told_elsewhere(&[swap, one, two]),
        "3 prompts wait on other threads: /hooks approvals and more"
    );
}
