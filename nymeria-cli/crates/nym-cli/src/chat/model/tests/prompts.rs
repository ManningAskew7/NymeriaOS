//! Prompts a turn waits on, answered from a form (plan-m5 behaviors P1 to
//! P8): when the form opens and what it holds, the Enter guard, one form at
//! a time, the answer over REST, and one outcome line per record. The
//! backend's answers are given by hand.

use nym_core::prompt::{Answer, Prompt, Sent};
use serde_json::Value;

use super::commands::executes;
use super::*;

fn approval(record: &str, thread: &str) -> Value {
    json!({"type": "hook_approval", "thread_id": thread, "record_id": record,
        "tool_name": "bash_execute", "prompt": "Deploy now?", "tool_args_preview": "deploy.sh"})
}

fn approval_resolved(record: &str, outcome: &str, by: &str) -> Value {
    json!({"type": "hook_approval_resolved", "thread_id": THREAD, "record_id": record,
        "tool_name": "bash_execute", "outcome": outcome, "resolved_by": by})
}

fn swap(record: &str) -> Value {
    json!({"type": "fallback_prompt", "thread_id": THREAD, "record_id": record,
        "from_model": "model-a", "to_model": "model-b", "kind": "transport",
        "reason": "overloaded", "hold_options": [600, 3600], "default_hold_seconds": 3600,
        "allow_permanent": true})
}

/// The answers among `effects`.
fn answers(effects: &[Effect]) -> Vec<(String, Answer)> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Watch(WatchEffect::Answer { prompt, answer }) => {
                Some((prompt.record_id().to_owned(), *answer))
            }
            _ => None,
        })
        .collect()
}

fn enter(chat: &mut Chat, now: Duration) -> Vec<Effect> {
    chat.key(Key::plain(KeyCode::Enter), now)
}

/// The prompt behind the answer `effects` sent.
fn answered_prompt(effects: &[Effect]) -> Prompt {
    effects
        .iter()
        .find_map(|effect| match effect {
            Effect::Watch(WatchEffect::Answer { prompt, .. }) => Some(prompt.clone()),
            _ => None,
        })
        .expect("an answer")
}

/// The transcript's notices that name a record's end or arrival.
fn lines_about(chat: &Chat, words: &str) -> Vec<String> {
    notices(chat)
        .into_iter()
        .filter(|line| line.contains(words))
        .collect()
}

// ----- P1, P3: the form, the guard, the answer ----------------------------------

#[test]
fn p1_an_approval_opens_a_form_whose_enter_sends_the_row_and_one_line_tells_the_end() {
    let mut chat = ready();
    chat.composer.load("half a thought");
    feed(&mut chat, feed_event(approval("rec-1", THREAD)));
    let form = chat.form_view().expect("a form");
    assert!(
        format!("{form:?}").contains("Approve bash_execute"),
        "{form:?}"
    );
    assert!(format!("{form:?}").contains("Deny"), "{form:?}");
    assert_eq!(
        lines_about(&chat, "Approval needed"),
        ["Approval needed: bash_execute (Deploy now?)"]
    );
    // The first row approves.
    let effects = enter(&mut chat, at(1000));
    assert_eq!(
        answers(&effects),
        [("rec-1".to_owned(), Answer::Hook { approved: true })]
    );
    assert!(chat.form().is_none(), "closed at once");
    assert_eq!(chat.composer.text(), "half a thought", "the draft is back");
    assert!(
        executes(&effects).is_empty(),
        "no command goes to the server"
    );
    let prompt = answered_prompt(&effects);
    chat.heard(
        Heard::Answered {
            prompt,
            answer: Answer::Hook { approved: true },
            sent: Sent::Taken,
        },
        at(1100),
    );
    assert_eq!(lines_about(&chat, "Approved"), ["Approved bash_execute"]);
    // The feed's end, after: no second line.
    feed(
        &mut chat,
        feed_event(approval_resolved("rec-1", "approved", "terminal")),
    );
    assert_eq!(lines_about(&chat, "Approved").len(), 1);
}

#[test]
fn p3_enter_within_750_ms_of_the_form_opening_sends_nothing() {
    let mut chat = ready();
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    assert!(answers(&enter(&mut chat, at(100))).is_empty());
    assert!(answers(&enter(&mut chat, at(849))).is_empty());
    assert!(chat.form().is_some(), "still open");
    assert_eq!(answers(&enter(&mut chat, at(850))).len(), 1);
}

#[test]
fn p2_a_model_swap_answers_its_hold_and_a_decline_carries_none() {
    let mut chat = ready();
    feed(&mut chat, feed_event(swap("fb-1")));
    let form = format!("{:?}", chat.form_view().expect("a form"));
    assert!(form.contains("Swap until reverted"), "{form}");
    // The default hold is the row under the cursor.
    let effects = enter(&mut chat, at(1000));
    assert_eq!(
        answers(&effects),
        [(
            "fb-1".to_owned(),
            Answer::Swap {
                approved: true,
                hold_seconds: Some(3600),
                hold_permanent: false
            }
        )]
    );
    let mut chat = ready();
    feed(&mut chat, feed_event(swap("fb-2")));
    // From the default hold, past "until reverted", to the decline.
    for _ in 0..2 {
        chat.key(Key::plain(KeyCode::Down), at(10));
    }
    assert_eq!(
        answers(&enter(&mut chat, at(1000))),
        [(
            "fb-2".to_owned(),
            Answer::Swap {
                approved: false,
                hold_seconds: None,
                hold_permanent: false
            }
        )]
    );
}

// ----- P4, P5: left pending, or ended elsewhere ------------------------------------

#[test]
fn p4_escape_leaves_the_prompt_pending_and_its_later_end_is_one_line() {
    let mut chat = ready();
    chat.composer.load("my draft");
    feed(&mut chat, feed_event(approval("rec-1", THREAD)));
    let effects = chat.key(Key::plain(KeyCode::Escape), at(10));
    // Escape is held a moment to tell it from an arrow key's start.
    let effects = [effects, chat.tick(at(1000))].concat();
    assert!(answers(&effects).is_empty());
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), "my draft");
    assert!(notice_text(&chat, at(1000)).contains("/hooks approvals"));
    // Not opened again by the lists read later.
    let prompt = Prompt::hook_entry(&approval("rec-1", THREAD)).expect("a prompt");
    chat.heard(Heard::Prompts(vec![prompt]), at(1100));
    assert!(chat.form().is_none());
    feed(
        &mut chat,
        feed_event(approval_resolved("rec-1", "timeout", "")),
    );
    assert_eq!(
        lines_about(&chat, "timed out"),
        ["Approval timed out; bash_execute was denied."]
    );
}

#[test]
fn p5_a_prompt_ended_elsewhere_closes_its_form_and_says_who() {
    let mut chat = ready();
    chat.composer.load("my draft");
    feed(&mut chat, feed_event(approval("rec-1", THREAD)));
    feed(
        &mut chat,
        feed_event(approval_resolved("rec-1", "denied", "desktop")),
    );
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), "my draft");
    assert_eq!(
        lines_about(&chat, "Denied"),
        ["Denied bash_execute (desktop)"]
    );
}

// ----- P6, P7: one form at a time, prompts already waiting ----------------------

#[test]
fn p6_a_second_prompt_waits_for_the_first_form_and_none_is_lost() {
    let mut chat = ready();
    feed(&mut chat, feed_event(approval("rec-1", THREAD)));
    feed(&mut chat, feed_event(swap("fb-1")));
    assert!(notice_text(&chat, at(1)).contains("It opens when this closes"));
    let effects = enter(&mut chat, at(1000));
    assert_eq!(answers(&effects)[0].0, "rec-1");
    // The second is up now, its guard counted from its own opening.
    assert!(format!("{:?}", chat.form_view()).contains("model-b"));
    assert!(answers(&enter(&mut chat, at(1200))).is_empty());
    assert_eq!(answers(&enter(&mut chat, at(1800)))[0].0, "fb-1");
    // A slash panel in the way also makes one wait.
    let mut chat = ready();
    chat.key(Key::char('/'), at(1));
    feed(&mut chat, feed_event(approval("rec-2", THREAD)));
    assert!(chat.form().is_none(), "the panel is up");
    chat.key(Key::plain(KeyCode::Backspace), at(2));
    assert!(chat.form().is_some(), "opened once the panel closed");
}

#[test]
fn p7_a_prompt_waiting_when_the_thread_opens_is_asked_and_one_elsewhere_is_a_notice() {
    let mut chat = chat();
    let effects = chat.connected(connection(Some(opened("A title"))), at(0));
    assert!(effects.contains(&Effect::Watch(WatchEffect::FetchPrompts)));
    let here = Prompt::hook_entry(&approval("rec-1", THREAD)).expect("a prompt");
    let there = Prompt::hook_entry(&approval("rec-2", "thread-2")).expect("a prompt");
    chat.heard(Heard::Prompts(vec![there, here]), at(5));
    assert!(chat.form().is_some(), "this thread's opens");
    assert!(
        notice_text(&chat, at(6)).contains("(thread thread-2)"),
        "{}",
        notice_text(&chat, at(6))
    );
    // The same lists read again open nothing twice.
    let again = Prompt::hook_entry(&approval("rec-1", THREAD)).expect("a prompt");
    enter(&mut chat, at(1000));
    chat.heard(Heard::Prompts(vec![again]), at(1100));
    assert!(chat.form().is_none());
}

// ----- P8: the answer could not be given -----------------------------------------

#[test]
fn p8_a_resolve_call_that_fails_says_why_once_and_retries_nothing() {
    for (sent, words) in [
        (Sent::Gone, "no longer pending"),
        (
            Sent::Failed("the backend did not answer".to_owned()),
            "the backend did not answer",
        ),
    ] {
        let mut chat = ready();
        feed(&mut chat, feed_event(approval("rec-1", THREAD)));
        let effects = enter(&mut chat, at(1000));
        let prompt = answered_prompt(&effects);
        let after = chat.heard(
            Heard::Answered {
                prompt,
                answer: Answer::Hook { approved: true },
                sent,
            },
            at(1100),
        );
        assert!(answers(&after).is_empty(), "{words}: nothing sent again");
        assert!(chat.form().is_none(), "{words}");
        assert_eq!(
            lines_about(&chat, words).len(),
            1,
            "{words}: {:?}",
            notices(&chat)
        );
    }
}
