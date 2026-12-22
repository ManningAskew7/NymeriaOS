//! The steering machine against the plan's expected behaviors (milestone 4,
//! Q1 to Q9 and S1 to S6), one race or rule per test. The shared queue
//! scripts (`conformance/cli/queues/`) pin the same rules against the
//! Python client as well; these tests read the machine's own effects.

use super::*;
use crate::event::parse;

const THREAD: &str = "thread-1";
const TOOK: &str = r#"{"type": "turn_started", "turn_id": "turn-1"}"#;
const DONE: &str = r#"{"type": "done"}"#;
const RESTORED: &str = r#"{"type": "error", "code": "restored", "content": "Returned."}"#;
const CANCELLED: &str = r#"{"type": "error", "code": "cancelled", "content": "Stopped."}"#;

fn ev(payload: &str) -> Parsed {
    parse(payload, Some(THREAD)).expect("a payload")
}

fn receipt(prompt_id: &str) -> Parsed {
    ev(&format!(
        r#"{{"type": "prompt_queued", "prompt_id": "{prompt_id}", "queue_thread_id": "{THREAD}", "position": 1}}"#
    ))
}

fn injected(prompt_ids: &[&str]) -> Parsed {
    let ids = prompt_ids
        .iter()
        .map(|id| format!("\"{id}\""))
        .collect::<Vec<_>>()
        .join(", ");
    ev(&format!(
        r#"{{"type": "prompt_injected", "prompt_ids": [{ids}]}}"#
    ))
}

/// A machine with a turn for "first" on screen that holds the thread.
fn running() -> Steering {
    let mut machine = Steering::new(THREAD);
    let (_, effects) = machine.submit(Message::new("first"));
    assert!(matches!(&effects[..], [Effect::Start { text, .. }] if text == "first"));
    machine.turn_event(&ev(TOOK).event);
    machine
}

/// Submits a message sent into the running turn; returns its id.
fn steer(machine: &mut Steering, text: &str) -> MessageId {
    let (id, effects) = machine.submit(Message::new(text));
    assert!(
        matches!(&effects[..], [Effect::Send { text: sent, thread_id, .. }] if sent == text && thread_id == THREAD),
        "{effects:?}"
    );
    id
}

fn handed_back(effects: &[Effect]) -> Vec<String> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::HandBack { texts } => Some(texts.clone()),
            _ => None,
        })
        .flatten()
        .collect()
}

fn notices(effects: &[Effect]) -> Vec<(Level, String)> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Notice { level, text } => Some((*level, text.clone())),
            _ => None,
        })
        .collect()
}

fn sent_or_started(effects: &[Effect]) -> Vec<String> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Send { text, .. } | Effect::Start { text, .. } => Some(text.clone()),
            _ => None,
        })
        .collect()
}

fn withdrawal(effects: &[Effect]) -> (Ticket, String) {
    let found: Vec<(Ticket, String)> = effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Withdraw {
                ticket, prompt_id, ..
            } => Some((*ticket, prompt_id.clone())),
            _ => None,
        })
        .collect();
    assert_eq!(found.len(), 1, "{effects:?}");
    found[0].clone()
}

fn stop_ticket(effects: &[Effect]) -> Ticket {
    let found: Vec<Ticket> = effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Stop { ticket, .. } => Some(*ticket),
            _ => None,
        })
        .collect();
    assert_eq!(found.len(), 1, "{effects:?}");
    found[0]
}

fn rows(machine: &Steering) -> Vec<(&str, bool)> {
    machine
        .rows()
        .into_iter()
        .map(|row| (row.text, row.sent))
        .collect()
}

fn stopping(restored: &[(&str, &str)]) -> Option<StopAnswer> {
    Some(StopAnswer {
        idle: false,
        restored: restored
            .iter()
            .map(|(prompt_id, text)| Restored {
                prompt_id: (*prompt_id).to_owned(),
                text: (*text).to_owned(),
            })
            .collect(),
    })
}

// Q1, Q2: delivery.

#[test]
fn a_message_typed_while_the_turn_holds_the_thread_is_sent_into_it_and_listed() {
    let mut machine = running();
    steer(&mut machine, "second");
    assert_eq!(rows(&machine), [("second", true)]);
    assert_eq!(machine.count(), 1);
}

#[test]
fn a_message_typed_before_the_turn_shows_it_holds_the_thread_waits_and_runs_next() {
    let mut machine = Steering::new(THREAD);
    machine.submit(Message::new("first"));
    let (_, effects) = machine.submit(Message::new("second"));
    assert_eq!(effects, []);
    assert_eq!(rows(&machine), [("second", false)]);
    // The proof arriving later does not send it: it waits for its own turn.
    assert_eq!(machine.turn_event(&ev(TOOK).event), []);
    let effects = machine.turn_ended(Outcome::Complete);
    assert_eq!(sent_or_started(&effects), ["second"]);
    assert!(matches!(effects[0], Effect::Start { .. }));
}

#[test]
fn a_message_leaves_the_panel_only_when_the_turn_on_screen_shows_it() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    // Its own stream says a turn has it: still listed.
    machine.queued_event(second, &injected(&["p1"]));
    assert_eq!(rows(&machine), [("second", true)]);
    machine.turn_event(&injected(&["p1"]).event);
    assert_eq!(rows(&machine), []);
    let effects = machine.turn_ended(Outcome::Complete);
    assert_eq!(effects, []);
}

#[test]
fn a_message_the_turn_showed_before_its_receipt_is_done_when_the_receipt_comes() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.turn_event(&injected(&["p1"]).event);
    assert_eq!(rows(&machine), [("second", true)]);
    machine.queued_event(second, &receipt("p1"));
    assert_eq!(rows(&machine), []);
    let effects = machine.turn_ended(Outcome::Complete);
    assert_eq!(effects, [], "nothing withdrawn, nothing returned");
}

// Q3: one unanswered at a time.

#[test]
fn a_second_quick_message_waits_until_the_first_is_answered() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let (_, effects) = machine.submit(Message::new("third"));
    assert_eq!(effects, []);
    assert_eq!(rows(&machine), [("second", true), ("third", false)]);
    let effects = machine.queued_event(second, &receipt("p1"));
    assert_eq!(sent_or_started(&effects), ["third"]);
    assert_eq!(rows(&machine), [("second", true), ("third", true)]);
}

// Q4: what the queue cannot carry.

#[test]
fn files_a_leading_at_or_a_command_wait_here_and_hold_what_follows() {
    for first in [
        Message {
            text: "look at this".into(),
            typed: "look at this @a.txt".into(),
            attachments: true,
        },
        Message::new("  @helper summarize"),
        Message::new("/compact"),
    ] {
        let mut machine = running();
        let (_, effects) = machine.submit(first.clone());
        assert_eq!(effects, []);
        let (_, effects) = machine.submit(Message::new("and compare"));
        assert_eq!(effects, [], "nothing overtakes it");
        assert_eq!(
            rows(&machine),
            [(first.text.as_str(), false), ("and compare", false)]
        );
        let effects = machine.turn_ended(Outcome::Complete);
        assert_eq!(sent_or_started(&effects), std::slice::from_ref(&first.text));
        machine.turn_event(&ev(TOOK).event);
        let effects = machine.turn_ended(Outcome::Complete);
        assert_eq!(sent_or_started(&effects), ["and compare"]);
    }
}

// Q5: a message that became a turn of its own.

#[test]
fn a_message_that_took_the_thread_renders_after_the_turn_on_screen() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &ev(TOOK));
    machine.queued_event(second, &ev(r#"{"type": "response", "content": "Second."}"#));
    assert_eq!(rows(&machine), [("second", true)]);
    let effects = machine.turn_ended(Outcome::Complete);
    let [
        Effect::Render {
            text,
            events,
            ended,
            ..
        },
    ] = &effects[..]
    else {
        panic!("{effects:?}")
    };
    assert_eq!((text.as_str(), events.len(), *ended), ("second", 2, false));
    assert_eq!(rows(&machine), []);
    assert!(machine.busy());
    // Its stream is the session's now; the machine ignores it.
    assert_eq!(machine.queued_event(second, &ev(DONE)), []);
    assert_eq!(machine.queued_end(second), []);
    assert_eq!(machine.turn_ended(Outcome::Complete), []);
    assert!(!machine.busy());
}

#[test]
fn a_message_typed_during_the_turn_a_message_became_is_sent_into_it() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &ev(TOOK));
    let effects = machine.turn_ended(Outcome::Complete);
    let Effect::Render { events, .. } = &effects[0] else {
        panic!("{effects:?}")
    };
    for parsed in events {
        machine.turn_event(&parsed.event);
    }
    steer(&mut machine, "third");
}

// Q6: stranded by the turn's end.

#[test]
fn a_message_left_queued_when_the_turn_ends_is_withdrawn_and_returned_once() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let effects = machine.turn_ended(Outcome::Complete);
    let (ticket, prompt_id) = withdrawal(&effects);
    assert_eq!(prompt_id, "p1");
    assert!(machine.busy(), "the turn is not over until it is settled");
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::Withdrawn);
    assert_eq!(handed_back(&effects), ["second"]);
    assert_eq!(
        notices(&effects),
        [(
            Level::Warning,
            "Message returned to the composer: the turn ended before it could pick it up.".into()
        )]
    );
    assert!(!machine.busy());
    // Its own stream then says it was withdrawn: not a second time.
    let effects = machine.queued_event(
        second,
        &ev(r#"{"type": "error", "code": "withdrawn", "content": "Queued prompt withdrawn."}"#),
    );
    assert_eq!(handed_back(&effects), Vec::<String>::new());
}

#[test]
fn a_stranded_message_whose_withdrawal_fails_comes_back_with_a_warning() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let (ticket, _) = withdrawal(&machine.turn_ended(Outcome::Complete));
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::Failed);
    assert_eq!(handed_back(&effects), ["second"]);
    assert_eq!(
        notices(&effects),
        [(
            Level::Warning,
            format!("Message returned to the composer: {UNCONFIRMED}")
        )]
    );
}

// S6: not queued any more.

#[test]
fn a_withdrawal_answered_not_queued_hands_nothing_back_and_its_stream_decides() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let (ticket, _) = withdrawal(&machine.turn_ended(Outcome::Complete));
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    assert_eq!(effects, []);
    assert!(machine.busy(), "waiting for its stream to say what took it");
    let effects = machine.queued_event(second, &injected(&["p1"]));
    assert_eq!(handed_back(&effects), Vec::<String>::new());
    assert_eq!(
        notices(&effects),
        [(
            Level::Warning,
            "A queued message was picked up by a turn this terminal is not showing. The reply is in the thread.".into()
        )]
    );
    assert!(!machine.busy());
}

// Q7: the message's own stream drops.

#[test]
fn a_stream_dropped_after_the_receipt_keeps_the_message_listed() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    assert_eq!(machine.queued_end(second), []);
    assert_eq!(rows(&machine), [("second", true)]);
    machine.turn_event(&injected(&["p1"]).event);
    assert_eq!(rows(&machine), []);
    assert_eq!(machine.turn_ended(Outcome::Complete), []);
}

#[test]
fn a_stream_dropped_before_any_receipt_returns_the_message_with_a_warning() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let effects = machine.queued_end(second);
    assert_eq!(handed_back(&effects), ["second"]);
    assert_eq!(
        notices(&effects),
        [(
            Level::Warning,
            format!("Message returned to the composer: {DROPPED}")
        )]
    );
}

// Q9: the panel's order.

#[test]
fn the_panel_lists_sent_messages_before_those_waiting_here() {
    let mut machine = running();
    steer(&mut machine, "second");
    machine.submit(Message {
        text: "with a file".into(),
        typed: "with a file @a.txt".into(),
        attachments: true,
    });
    machine.submit(Message::new("last"));
    assert_eq!(
        rows(&machine),
        [("second", true), ("with a file", false), ("last", false)]
    );
    assert_eq!(machine.count(), 3);
}

// S1: stop, in every order.

fn stop_with_one_sent_one_waiting(restored_first: bool) {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    machine.submit(Message {
        text: "third".into(),
        typed: "third @a.txt".into(),
        attachments: true,
    });
    let effects = machine.stop_asked();
    assert_eq!(notices(&effects), [(Level::Info, "Stopping...".into())]);
    let ticket = stop_ticket(&effects);
    assert_eq!(machine.stop_asked(), [], "a repeat is swallowed");
    let mut returned = Vec::new();
    if restored_first {
        returned.extend(handed_back(&machine.queued_event(second, &ev(RESTORED))));
    }
    let effects = machine.stop_answered(ticket, stopping(&[("p1", "second")]));
    returned.extend(handed_back(&effects));
    assert_eq!(
        notices(&effects),
        [(
            Level::Info,
            "Stop requested; 2 queued messages returned to the composer.".into()
        )]
    );
    if !restored_first {
        returned.extend(handed_back(&machine.queued_event(second, &ev(RESTORED))));
    }
    assert_eq!(returned, ["second", "third @a.txt"]);
    assert_eq!(rows(&machine), []);
    machine.turn_event(&ev(CANCELLED).event);
    let effects = machine.turn_ended(Outcome::Cancelled);
    assert_eq!(effects, [], "nothing is sent after a stop");
}

#[test]
fn a_stop_returns_each_queued_message_once_when_its_answer_comes_first() {
    stop_with_one_sent_one_waiting(false);
}

#[test]
fn a_stop_returns_each_queued_message_once_when_the_stream_restore_comes_first() {
    stop_with_one_sent_one_waiting(true);
}

#[test]
fn a_stop_naming_a_message_before_its_receipt_settles_it_when_the_receipt_comes() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let ticket = stop_ticket(&machine.stop_asked());
    let effects = machine.stop_answered(ticket, stopping(&[("p9", "second")]));
    assert_eq!(handed_back(&effects), ["second"]);
    assert_eq!(rows(&machine), [("second", true)]);
    machine.queued_event(second, &receipt("p9"));
    assert_eq!(rows(&machine), []);
    let effects = machine.queued_event(second, &ev(RESTORED));
    assert_eq!(handed_back(&effects), Vec::<String>::new());
}

// Found by the property test: a stop's answer names a message whose
// receipt never arrives (its stream drops first). Both reports return the
// same text; it comes back once, in either order.

#[test]
fn a_stop_answer_then_a_stream_lost_before_its_receipt_return_the_text_once() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let ticket = stop_ticket(&machine.stop_asked());
    let effects = machine.stop_answered(ticket, stopping(&[("p1", "second")]));
    assert_eq!(handed_back(&effects), ["second"]);
    let effects = machine.queued_end(second);
    assert_eq!(handed_back(&effects), Vec::<String>::new());
    assert_eq!(notices(&effects), []);
    assert_eq!(rows(&machine), []);
}

#[test]
fn a_stream_lost_before_its_receipt_then_a_stop_answer_return_the_text_once() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let ticket = stop_ticket(&machine.stop_asked());
    assert_eq!(handed_back(&machine.queued_end(second)), ["second"]);
    let effects = machine.stop_answered(ticket, stopping(&[("p1", "second")]));
    assert_eq!(handed_back(&effects), Vec::<String>::new());
    assert_eq!(notices(&effects), [(Level::Info, "Stop requested.".into())]);
}

#[test]
fn a_stop_answer_naming_another_clients_identical_text_is_not_claimed_by_a_receipt() {
    // The id decides when the receipt comes: the stop's prompt was not ours.
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let ticket = stop_ticket(&machine.stop_asked());
    let effects = machine.stop_answered(ticket, stopping(&[("desk-1", "second")]));
    assert_eq!(handed_back(&effects), ["second"]);
    machine.queued_event(second, &receipt("p1"));
    let effects = machine.queued_event(second, &ev(RESTORED));
    assert_eq!(handed_back(&effects), ["second"]);
}

#[test]
fn a_stop_returns_other_clients_prompts_too() {
    let mut machine = running();
    let ticket = stop_ticket(&machine.stop_asked());
    let effects = machine.stop_answered(ticket, stopping(&[("desktop-1", "from the phone")]));
    assert_eq!(handed_back(&effects), ["from the phone"]);
}

#[test]
fn a_stop_that_cannot_be_asked_still_returns_what_waits_here() {
    let mut machine = running();
    steer(&mut machine, "second");
    machine.submit(Message::new("third"));
    let ticket = stop_ticket(&machine.stop_asked());
    let effects = machine.stop_answered(ticket, None);
    assert_eq!(handed_back(&effects), ["third"]);
    assert_eq!(
        notices(&effects),
        [(
            Level::Warning,
            "Could not reach the backend to stop the turn; 1 queued message returned to the composer.".into()
        )]
    );
}

// S2: a message that reached the thread after the stop.

#[test]
fn a_message_that_takes_the_thread_after_a_stop_is_stopped_and_returned() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let ticket = stop_ticket(&machine.stop_asked());
    machine.stop_answered(ticket, stopping(&[]));
    machine.turn_ended(Outcome::Cancelled);
    let effects = machine.queued_event(second, &ev(TOOK));
    let late = stop_ticket(&effects);
    assert!(machine.busy(), "held off screen until its stream says");
    let effects = machine.queued_event(second, &ev(CANCELLED));
    assert_eq!(handed_back(&effects), ["second"]);
    machine.queued_event(second, &ev(DONE));
    let effects = machine.queued_end(second);
    assert_eq!(effects, [], "never rendered, never sent again");
    assert!(!machine.busy());
    assert_eq!(machine.stop_answered(late, stopping(&[])), []);
}

#[test]
fn a_late_turn_that_ran_before_its_stop_arrived_is_shown() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let ticket = stop_ticket(&machine.stop_asked());
    machine.stop_answered(ticket, stopping(&[]));
    machine.turn_ended(Outcome::Cancelled);
    machine.queued_event(second, &ev(TOOK));
    let effects = machine.queued_event(second, &ev(r#"{"type": "response", "content": "Ran."}"#));
    assert!(
        matches!(&effects[..], [Effect::Render { text, .. }] if text == "second"),
        "{effects:?}"
    );
}

#[test]
fn a_late_turn_whose_stop_cannot_be_asked_is_shown_at_once() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let ticket = stop_ticket(&machine.stop_asked());
    machine.stop_answered(ticket, stopping(&[]));
    machine.turn_ended(Outcome::Cancelled);
    let late = stop_ticket(&machine.queued_event(second, &ev(TOOK)));
    let effects = machine.stop_answered(late, None);
    assert!(
        matches!(&effects[..], [Effect::Render { text, .. }] if text == "second"),
        "{effects:?}"
    );
}

#[test]
fn nothing_is_sent_into_a_late_turn_shown_while_its_stop_is_out() {
    // Found by the property test: the late turn renders, its stop is out.
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let ticket = stop_ticket(&machine.stop_asked());
    machine.stop_answered(ticket, stopping(&[]));
    machine.turn_ended(Outcome::Cancelled);
    stop_ticket(&machine.queued_event(second, &ev(TOOK)));
    machine.queued_event(second, &ev(r#"{"type": "response", "content": "Ran."}"#));
    machine.turn_event(&ev(TOOK).event);
    let (_, effects) = machine.submit(Message::new("third"));
    assert_eq!(effects, []);
    assert_eq!(rows(&machine), [("third", false)]);
    machine.turn_event(&ev(CANCELLED).event);
    let effects = machine.turn_ended(Outcome::Cancelled);
    assert_eq!(
        handed_back(&effects),
        ["third"],
        "D72: nothing sent after a stop"
    );
}

// S3, S4: recall.

#[test]
fn recall_withdraws_what_the_backend_holds_and_returns_everything_in_order() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let third = steer(&mut machine, "third");
    machine.queued_event(third, &receipt("p2"));
    machine.submit(Message::new("@notes fourth"));
    let effects = machine.recall_asked();
    assert_eq!(
        notices(&effects),
        [(Level::Info, "Taking queued messages back...".into())]
    );
    let (first_ticket, prompt_id) = withdrawal(&effects);
    assert_eq!(prompt_id, "p1");
    assert_eq!(machine.recall_asked(), [], "one recall at a time");
    let (second_ticket, prompt_id) =
        withdrawal(&machine.withdraw_answered(first_ticket, WithdrawAnswer::Withdrawn));
    assert_eq!(prompt_id, "p2");
    let effects = machine.withdraw_answered(second_ticket, WithdrawAnswer::Unreached);
    assert_eq!(handed_back(&effects), ["second", "@notes fourth"]);
    assert_eq!(
        notices(&effects),
        [(
            Level::Warning,
            "2 queued messages returned to the composer. Could not reach the backend to take a queued message back; it is still queued.".into()
        )]
    );
    assert_eq!(rows(&machine), [("third", true)]);
}

#[test]
fn recall_waits_for_the_receipt_of_a_message_just_sent() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let effects = machine.recall_asked();
    assert!(!effects.iter().any(|e| matches!(e, Effect::Withdraw { .. })));
    let (ticket, _) = withdrawal(&machine.queued_event(second, &receipt("p1")));
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::Withdrawn);
    assert_eq!(handed_back(&effects), ["second"]);
}

#[test]
fn a_message_lost_sight_of_during_a_recall_comes_back_with_its_warning() {
    // Found by the property test; the Python client drops the reason.
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.recall_asked();
    let effects = machine.queued_end(second);
    assert_eq!(handed_back(&effects), ["second"]);
    assert_eq!(
        notices(&effects),
        [
            (
                Level::Info,
                "1 queued message returned to the composer.".to_owned()
            ),
            (
                Level::Warning,
                format!("Message returned to the composer: {DROPPED}")
            ),
        ]
    );
}

#[test]
fn what_a_recall_gathered_comes_back_even_when_a_turn_renders_meanwhile() {
    // Found by the property test: the rendered turn forgot the message.
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let third = steer(&mut machine, "third");
    let (ticket, _) = withdrawal(&machine.recall_asked());
    machine.queued_event(
        third,
        &ev(r#"{"type": "error", "code": "rejected", "content": "Refused."}"#),
    );
    machine.queued_end(third);
    machine.queued_event(second, &ev(TOOK));
    let effects = machine.turn_ended(Outcome::Complete);
    assert!(effects.iter().any(|e| matches!(e, Effect::Render { .. })));
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    assert_eq!(handed_back(&effects), ["third"]);
}

#[test]
fn a_recall_that_cannot_reach_a_message_the_turn_showed_picked_up_says_nothing_of_it() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let (ticket, _) = withdrawal(&machine.recall_asked());
    machine.turn_event(&injected(&["p1"]).event);
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::Failed);
    assert_eq!(handed_back(&effects), Vec::<String>::new());
    assert_eq!(notices(&effects), []);
}

#[test]
fn a_withdrawal_goes_to_the_thread_whose_queue_holds_the_message() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(
        second,
        &ev(r#"{"type": "prompt_queued", "prompt_id": "p1", "queue_thread_id": "thread-9"}"#),
    );
    let effects = machine.turn_ended(Outcome::Complete);
    assert!(
        effects.contains(&Effect::Withdraw {
            ticket: withdrawal(&effects).0,
            thread_id: "thread-9".into(),
            prompt_id: "p1".into(),
        }),
        "{effects:?}"
    );
}

#[test]
fn recall_with_nothing_queued_does_nothing() {
    let mut machine = running();
    assert_eq!(machine.recall_asked(), []);
}

#[test]
fn a_message_typed_during_a_recall_is_sent_once_it_is_over() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let (ticket, _) = withdrawal(&machine.recall_asked());
    let (_, effects) = machine.submit(Message::new("third"));
    assert_eq!(effects, []);
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::Withdrawn);
    assert_eq!(handed_back(&effects), ["second"]);
    assert_eq!(sent_or_started(&effects), ["third"]);
}

#[test]
fn a_recall_does_nothing_while_a_stop_is_out() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    machine.stop_asked();
    assert_eq!(machine.recall_asked(), []);
}

// S5: a request only queued behind another client's turn.

fn queued_behind_another_turn() -> Steering {
    let mut machine = Steering::new(THREAD);
    machine.submit(Message::new("first"));
    machine.turn_event(&ev(r#"{"type": "queued", "content": "Waiting"}"#).event);
    machine.turn_event(&receipt("p7").event);
    machine
}

#[test]
fn a_stop_while_this_clients_request_is_only_queued_withdraws_it() {
    let mut machine = queued_behind_another_turn();
    machine.submit(Message::new("second"));
    let effects = machine.stop_asked();
    let (ticket, prompt_id) = withdrawal(&effects);
    assert_eq!(prompt_id, "p7");
    assert!(!effects.iter().any(|e| matches!(e, Effect::Stop { .. })));
    assert_eq!(machine.stop_asked(), [], "a second press is swallowed");
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::Withdrawn);
    assert_eq!(handed_back(&effects), ["first", "second"]);
    machine.turn_event(&ev(r#"{"type": "error", "code": "withdrawn"}"#).event);
    let effects = machine.turn_ended(Outcome::Error);
    assert_eq!(effects, [], "nothing sent, nothing returned twice");
}

#[test]
fn a_queued_request_that_left_the_queue_and_took_the_thread_is_stopped() {
    let mut machine = queued_behind_another_turn();
    let (ticket, _) = withdrawal(&machine.stop_asked());
    assert_eq!(
        machine
            .withdraw_answered(ticket, WithdrawAnswer::NotQueued)
            .iter()
            .filter(|e| matches!(e, Effect::Stop { .. }))
            .count(),
        0
    );
    let effects = machine.turn_event(&ev(TOOK).event);
    stop_ticket(&effects);
}

const STOPPED_LATER: &str = "Already picked up: it is stopped when it starts.";
const RUNS: &str = "Already picked up: its reply will be in the thread.";

fn info(text: &str) -> (Level, String) {
    (Level::Info, text.to_owned())
}

/// What the bar says of a request the withdrawal missed is what this client
/// then does: it stops it, or lets it run.
#[test]
fn a_request_picked_up_before_it_was_taken_back_says_whether_it_is_stopped() {
    // It is on its way to the thread: the stop waits for it.
    let mut machine = queued_behind_another_turn();
    let (ticket, _) = withdrawal(&machine.stop_asked());
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    assert_eq!(notices(&effects), [info(STOPPED_LATER)]);
    stop_ticket(&machine.turn_event(&ev(TOOK).event));

    // The turn ahead takes it in after all: nothing will be stopped, and the
    // promise on the bar is taken back.
    let mut machine = queued_behind_another_turn();
    let (ticket, _) = withdrawal(&machine.stop_asked());
    machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    let effects = machine.turn_event(&injected(&["p7"]).event);
    assert_eq!((stops(&effects), notices(&effects)), (0, vec![info(RUNS)]));

    // It took it in before the answer came.
    let mut machine = queued_behind_another_turn();
    let (ticket, _) = withdrawal(&machine.stop_asked());
    let effects = machine.turn_event(&injected(&["p7"]).event);
    assert_eq!(notices(&effects), [], "nothing was promised yet");
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    assert_eq!(notices(&effects), [info(RUNS)]);
    assert_eq!(stops(&machine.turn_event(&ev(TOOK).event)), 0);

    // Sent on to another thread: it takes no thread here.
    let mut machine = Steering::new(THREAD);
    machine.submit(Message::new("@helper summarize"));
    let sent_on =
        ev(r#"{"type": "dispatched", "target_thread_id": "thread-2", "title": "helper"}"#);
    machine.turn_event(&sent_on.event);
    machine.turn_event(&receipt("p7").event);
    let (ticket, _) = withdrawal(&machine.stop_asked());
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    assert_eq!(notices(&effects), [info(RUNS)]);
}

#[test]
fn a_withdrawal_that_failed_says_still_queued_only_when_it_never_reached_the_backend() {
    let said = |answer| {
        let mut machine = queued_behind_another_turn();
        let (ticket, _) = withdrawal(&machine.stop_asked());
        let effects = machine.withdraw_answered(ticket, answer);
        assert_eq!(handed_back(&effects), Vec::<String>::new());
        notices(&effects)
    };
    assert_eq!(
        said(WithdrawAnswer::Unreached),
        [(
            Level::Warning,
            "Still queued: the backend did not answer.".to_owned()
        )]
    );
    assert_eq!(
        said(WithdrawAnswer::Failed),
        [(
            Level::Warning,
            "Could not take the message back; it may still be queued.".to_owned()
        )]
    );
}

/// The recall's words for the same: one withdrawal that may have arrived is
/// enough to say no more than `may` of all that did not come back.
#[test]
fn a_recall_says_still_queued_only_of_what_it_never_asked_for() {
    let said = |answers: &[WithdrawAnswer]| {
        let mut machine = running();
        for index in 0..answers.len() {
            let id = steer(&mut machine, &format!("message {index}"));
            machine.queued_event(id, &receipt(&format!("p{index}")));
        }
        let mut effects = machine.recall_asked();
        for answer in answers {
            let (ticket, _) = withdrawal(&effects);
            effects = machine.withdraw_answered(ticket, *answer);
        }
        assert_eq!(rows(&machine).len(), answers.len(), "all stay listed");
        notices(&effects)
    };
    let warning = |text: &str| [(Level::Warning, text.to_owned())];
    let (unreached, failed) = (WithdrawAnswer::Unreached, WithdrawAnswer::Failed);
    assert_eq!(
        said(&[unreached, unreached]),
        warning(
            "Could not reach the backend to take 2 queued messages back; they are still queued."
        )
    );
    assert_eq!(
        said(&[failed]),
        warning("Could not take a queued message back; it may still be queued.")
    );
    for mixed in [[failed, unreached], [unreached, failed]] {
        assert_eq!(
            said(&mixed),
            warning("Could not take 2 queued messages back; they may still be queued.")
        );
    }
}

#[test]
fn a_withdrawal_answered_after_the_turn_ahead_picked_the_request_up_keeps_no_stop() {
    let mut machine = queued_behind_another_turn();
    let (ticket, _) = withdrawal(&machine.stop_asked());
    machine.turn_event(&injected(&["p7"]).event);
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    assert_eq!(stops(&effects), 0);
    assert!(!machine.stop_wanted(), "nothing to wait for before leaving");
    let effects = machine.turn_event(&ev(TOOK).event);
    assert_eq!(stops(&effects), 0, "the turn ahead keeps running");
}

// D74: a stop that came before the turn took the thread.

fn stops(effects: &[Effect]) -> usize {
    effects
        .iter()
        .filter(|effect| matches!(effect, Effect::Stop { .. }))
        .count()
}

const IDLE: Option<StopAnswer> = Some(StopAnswer {
    idle: true,
    restored: Vec::new(),
});

#[test]
fn a_stop_that_found_nothing_before_the_turn_took_the_thread_is_sent_again_when_it_does() {
    for (answer, said) in [
        (IDLE, (Level::Info, "Stop requested.")),
        (
            None,
            (
                Level::Warning,
                "Could not reach the backend to stop the turn.",
            ),
        ),
    ] {
        let mut machine = Steering::new(THREAD);
        machine.submit(Message::new("first"));
        let ticket = stop_ticket(&machine.stop_asked());
        let effects = machine.stop_answered(ticket, answer);
        assert_eq!(stops(&effects), 0, "{effects:?}");
        assert_eq!(notices(&effects), [(said.0, said.1.to_owned())]);
        // The legacy `queued` and the receipt that follows it say another
        // turn holds the thread: stopping now would stop that turn.
        let queued = ev(r#"{"type": "queued", "content": "Waiting for current turn to halt..."}"#);
        assert_eq!(stops(&machine.turn_event(&queued.event)), 0);
        assert_eq!(stops(&machine.turn_event(&receipt("p7").event)), 0);
        let output = ev(r#"{"type": "response", "content": "Early."}"#);
        assert_eq!(stops(&machine.turn_event(&output.event)), 0);
        stop_ticket(&machine.turn_event(&ev(TOOK).event));
        assert_eq!(stops(&machine.turn_event(&ev(TOOK).event)), 0, "once");
    }
}

#[test]
fn a_stop_that_found_nothing_is_sent_again_at_once_when_the_turn_took_the_thread_meanwhile() {
    let mut machine = Steering::new(THREAD);
    machine.submit(Message::new("first"));
    let ticket = stop_ticket(&machine.stop_asked());
    // The answer crossed the turn's start on the wire.
    machine.turn_event(&ev(TOOK).event);
    stop_ticket(&machine.stop_answered(ticket, IDLE));
}

#[test]
fn a_stop_that_found_nothing_after_the_turn_took_the_thread_is_final() {
    let mut machine = running();
    let ticket = stop_ticket(&machine.stop_asked());
    let effects = machine.stop_answered(ticket, IDLE);
    assert_eq!(stops(&effects), 0);
    assert_eq!(
        notices(&effects),
        [(Level::Info, "Nothing is running on this thread.".to_owned())]
    );
    assert_eq!(stops(&machine.turn_event(&ev(TOOK).event)), 0);
}

/// What the session asks to know whether leaving with a stop still waits
/// for one the machine means to send (D16, D74, D107).
#[test]
fn a_wanted_stop_is_known_until_it_is_sent_or_can_no_longer_be() {
    // The withdrawal found the request gone from the queue: wanted, then
    // sent when the request takes the thread.
    let mut machine = queued_behind_another_turn();
    let (ticket, _) = withdrawal(&machine.stop_asked());
    machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    assert!(machine.stop_wanted());
    assert_eq!(machine.stop_out(), None);
    stop_ticket(&machine.turn_event(&ev(TOOK).event));
    assert!(!machine.stop_wanted(), "sent");
    // The turn ahead picked the request up: its own stop is dropped.
    let mut machine = queued_behind_another_turn();
    let (ticket, _) = withdrawal(&machine.stop_asked());
    machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    machine.turn_event(&injected(&["p7"]).event);
    assert!(!machine.stop_wanted(), "picked up");
    assert_eq!(stops(&machine.turn_event(&ev(TOOK).event)), 0);
    // The turn ended before it took the thread.
    let mut machine = Steering::new(THREAD);
    machine.submit(Message::new("first"));
    let ticket = stop_ticket(&machine.stop_asked());
    machine.stop_answered(ticket, IDLE);
    assert!(machine.stop_wanted());
    machine.turn_ended(Outcome::Error);
    assert!(!machine.stop_wanted(), "ended");
    // A request sent on to another thread takes no thread here: a stop is
    // never wanted for it.
    let mut machine = Steering::new(THREAD);
    machine.submit(Message::new("@helper summarize"));
    let sent_on =
        ev(r#"{"type": "dispatched", "target_thread_id": "thread-2", "title": "helper"}"#);
    machine.turn_event(&sent_on.event);
    machine.turn_event(&receipt("p7").event);
    let (ticket, _) = withdrawal(&machine.stop_asked());
    machine.withdraw_answered(ticket, WithdrawAnswer::NotQueued);
    assert!(!machine.stop_wanted(), "sent on, then taken back too late");
    let mut machine = Steering::new(THREAD);
    machine.submit(Message::new("@helper summarize"));
    machine.turn_event(&sent_on.event);
    let ticket = stop_ticket(&machine.stop_asked());
    let effects = machine.stop_answered(ticket, IDLE);
    assert!(!machine.stop_wanted(), "sent on, then stopped");
    assert_eq!(
        notices(&effects),
        [(Level::Info, "Nothing is running on this thread.".to_owned())]
    );
}

#[test]
fn a_stop_after_the_turn_ahead_picked_the_request_up_stops_the_thread() {
    let mut machine = queued_behind_another_turn();
    machine.turn_event(&injected(&["p7"]).event);
    stop_ticket(&machine.stop_asked());
}

// D72, D95/D106 and the session's own gates.

#[test]
fn a_failed_turn_hands_back_what_waited_instead_of_sending_it() {
    let mut machine = running();
    machine.submit(Message::new("@notes later"));
    let effects = machine.turn_ended(Outcome::Error);
    assert_eq!(handed_back(&effects), ["@notes later"]);
    assert_eq!(sent_or_started(&effects), Vec::<String>::new());
    // The next message starts as usual.
    let (_, effects) = machine.submit(Message::new("again"));
    assert_eq!(sent_or_started(&effects), ["again"]);
}

#[test]
fn a_thread_switch_returns_what_waited_and_lets_sent_messages_go() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    machine.submit(Message::new("@notes third"));
    let effects = machine.thread_switched("thread-2");
    assert_eq!(handed_back(&effects), ["@notes third"]);
    assert!(effects.contains(&Effect::LetGo { id: second }));
    assert_eq!(rows(&machine), []);
    assert!(!machine.busy());
    assert_eq!(machine.queued_event(second, &injected(&["p1"])), []);
    let (_, effects) = machine.submit(Message::new("fresh"));
    assert_eq!(sent_or_started(&effects), ["fresh"]);
}

#[test]
fn a_message_back_in_the_composer_is_not_let_go_by_a_switch() {
    // Its fate is settled: letting its stream go would have the session
    // hand it back a second time when that stream ends unsent.
    let mut machine = running();
    let second = steer(&mut machine, "second");
    let refused = ev(r#"{"type": "error", "code": "rejected", "content": "Refused."}"#);
    assert_eq!(
        handed_back(&machine.queued_event(second, &refused)),
        ["second"]
    );
    let effects = machine.thread_switched("thread-2");
    assert!(
        !effects.contains(&Effect::LetGo { id: second }),
        "{effects:?}"
    );
    assert_eq!(handed_back(&effects), Vec::<String>::new());
    assert_eq!(machine.queued_end(second), []);
}

#[test]
fn a_withdrawal_answered_after_a_switch_still_returns_its_text() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let (ticket, _) = withdrawal(&machine.recall_asked());
    machine.thread_switched("thread-2");
    let effects = machine.withdraw_answered(ticket, WithdrawAnswer::Withdrawn);
    assert_eq!(handed_back(&effects), ["second"]);
}

#[test]
fn a_switch_during_a_recall_returns_what_the_recall_had_gathered() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let third = steer(&mut machine, "third");
    withdrawal(&machine.recall_asked());
    // Lost before its receipt: the recall carries it back with the rest.
    assert_eq!(
        handed_back(&machine.queued_end(third)),
        Vec::<String>::new()
    );
    let effects = machine.thread_switched("thread-2");
    assert_eq!(handed_back(&effects), ["third"]);
    assert!(
        notices(&effects).contains(&(
            Level::Warning,
            format!("Message returned to the composer: {DROPPED}")
        )),
        "{effects:?}"
    );
}

#[test]
fn a_stop_answered_after_a_switch_still_returns_what_it_took() {
    let mut machine = running();
    let second = steer(&mut machine, "second");
    machine.queued_event(second, &receipt("p1"));
    let ticket = stop_ticket(&machine.stop_asked());
    machine.thread_switched("thread-2");
    let effects = machine.stop_answered(ticket, stopping(&[("p1", "second")]));
    assert_eq!(handed_back(&effects), ["second"]);
}

#[test]
fn a_held_session_keeps_messages_until_released() {
    let mut machine = Steering::new(THREAD);
    machine.hold(true);
    let (_, effects) = machine.submit(Message::new("first"));
    assert_eq!(effects, []);
    let effects = machine.hold(false);
    assert_eq!(sent_or_started(&effects), ["first"]);
}

/// The launch's connection opens the thread a message typed while it
/// connected was meant for: it stays, and goes there once the session can
/// start it. (No queue script: the Python client has no such step.)
#[test]
fn a_thread_named_keeps_what_waits_and_sends_it_there() {
    let mut machine = Steering::new("new-thread");
    machine.hold(true);
    let (_, effects) = machine.submit(Message::new("typed while connecting"));
    assert!(effects.is_empty(), "held: {effects:?}");
    assert!(machine.thread_named(THREAD).is_empty());
    assert_eq!(machine.count(), 1, "nothing came back");
    let effects = machine.hold(false);
    assert!(
        matches!(&effects[..], [Effect::Start { text, .. }] if text == "typed while connecting"),
        "{effects:?}"
    );
    // A message sent into that turn goes to the named thread.
    machine.turn_event(&ev(TOOK).event);
    steer(&mut machine, "more");
}

/// What the session asks to know whether the user's stop is still out: to
/// leave once a stop-and-leave is answered, and to tell its answer from a
/// stop asked for a thread since left.
#[test]
fn the_users_stop_is_out_until_answered_and_a_switch_ends_it() {
    let mut machine = running();
    assert_eq!(machine.stop_out(), None);
    let ticket = stop_ticket(&machine.stop_asked());
    assert_eq!(machine.stop_out(), Some(ticket));
    machine.stop_answered(ticket, stopping(&[]));
    assert_eq!(machine.stop_out(), None);

    // A stop that became a withdrawal of the turn's own queued request.
    let mut machine = Steering::new(THREAD);
    machine.submit(Message::new("mine"));
    machine.turn_event(&receipt("own").event);
    let (ticket, prompt_id) = withdrawal(&machine.stop_asked());
    assert_eq!(prompt_id, "own");
    assert_eq!(machine.stop_out(), Some(ticket));
    machine.withdraw_answered(ticket, WithdrawAnswer::Withdrawn);
    assert_eq!(machine.stop_out(), None);

    let mut machine = running();
    let ticket = stop_ticket(&machine.stop_asked());
    machine.thread_switched("thread-2");
    assert_eq!(machine.stop_out(), None, "asked for the thread left");
    assert!(machine.stop_answered(ticket, stopping(&[])).is_empty());
}

// Plan-m5 W11: a turn this client did not start, on screen, is steered and
// stopped like an own one.

/// A machine with a turn started elsewhere on screen.
fn watching() -> Steering {
    let mut machine = Steering::new(THREAD);
    assert_eq!(machine.watched(THREAD), []);
    assert!(machine.busy(), "the prompt reads as busy");
    machine
}

#[test]
fn w11_a_plain_message_typed_during_a_watched_turn_is_sent_into_it_and_listed() {
    let mut machine = watching();
    steer(&mut machine, "and the other one");
    assert_eq!(rows(&machine), [("and the other one", true)]);
    // Messages that waited for a hold go into a watched turn told of while
    // held, once the hold is let go: not before, since the session may still
    // be changing the thread or the turn it shows.
    let mut machine = Steering::new(THREAD);
    machine.hold(true);
    let (_, effects) = machine.submit(Message::new("typed while held"));
    assert_eq!(effects, []);
    assert_eq!(machine.watched(THREAD), [], "nothing is sent while held");
    let effects = machine.hold(false);
    assert_eq!(sent_or_started(&effects), ["typed while held"]);
    assert!(
        matches!(&effects[..], [Effect::Send { thread_id, .. }] if thread_id == THREAD),
        "{effects:?}"
    );
}

#[test]
fn nothing_is_sent_into_the_turn_on_screen_while_held() {
    let mut machine = watching();
    machine.hold(true);
    let (_, effects) = machine.submit(Message::new("typed while a switch loads"));
    assert_eq!(effects, [], "it waits");
    assert_eq!(rows(&machine), [("typed while a switch loads", false)]);
    // Held again: still nothing.
    assert_eq!(machine.hold(true), []);
    let effects = machine.hold(false);
    assert_eq!(sent_or_started(&effects), ["typed while a switch loads"]);
    assert!(matches!(effects[..], [Effect::Send { .. }]), "{effects:?}");
}

#[test]
fn a_watched_turn_on_another_thread_than_the_one_messages_go_to_changes_nothing() {
    // The provisional id of a session still connecting, and the thread the
    // launch opens: the turn is the opened thread's, told before the
    // machine knows that thread.
    let mut machine = Steering::new("0000abcd");
    machine.hold(true);
    machine.submit(Message::new("typed early"));
    assert_eq!(machine.watched("thread-1"), []);
    assert!(
        !machine.busy(),
        "no turn on screen for the provisional thread"
    );
    // Named first, then told: the turn is the thread's, and what waited
    // goes into it on that thread once let go.
    let mut machine = Steering::new("0000abcd");
    machine.hold(true);
    machine.submit(Message::new("typed early"));
    assert_eq!(machine.thread_named("thread-1"), []);
    assert_eq!(machine.watched("thread-1"), []);
    assert!(machine.busy());
    let sent: Vec<String> = machine
        .hold(false)
        .into_iter()
        .filter_map(|effect| match effect {
            Effect::Send { thread_id, .. } => Some(thread_id),
            _ => None,
        })
        .collect();
    assert_eq!(sent, ["thread-1"]);
    let stops: Vec<String> = machine
        .stop_asked()
        .into_iter()
        .filter_map(|effect| match effect {
            Effect::Stop { thread_id, .. } => Some(thread_id),
            _ => None,
        })
        .collect();
    assert_eq!(stops, ["thread-1"]);
}

#[test]
fn w11_a_message_with_files_waits_for_the_watched_turn_to_end_then_starts_its_own() {
    let mut machine = watching();
    let (_, effects) = machine.submit(Message {
        text: "look at this".into(),
        typed: "look at this @a.txt".into(),
        attachments: true,
    });
    assert_eq!(effects, []);
    assert_eq!(rows(&machine), [("look at this", false)]);
    let effects = machine.watched_ended(Outcome::Complete);
    assert_eq!(sent_or_started(&effects), ["look at this"]);
    assert!(matches!(effects[0], Effect::Start { .. }));
}

#[test]
fn w11_ctrl_c_during_a_watched_turn_asks_one_stop_for_its_thread() {
    let mut machine = watching();
    let effects = machine.stop_asked();
    let stops: Vec<&String> = effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Stop { thread_id, .. } => Some(thread_id),
            _ => None,
        })
        .collect();
    assert_eq!(stops, [THREAD]);
    assert_eq!(
        machine
            .stop_asked()
            .iter()
            .filter(|e| matches!(e, Effect::Stop { .. }))
            .count(),
        0,
        "a second press while the first is out sends nothing"
    );
}

#[test]
fn a_watched_turn_under_an_own_turn_changes_nothing_and_its_end_leaves_the_own_turn_running() {
    let mut machine = running();
    assert_eq!(machine.watched(THREAD), []);
    assert_eq!(machine.watched_ended(Outcome::Complete), []);
    assert!(machine.busy(), "the own turn is still on screen");
    steer(&mut machine, "still steering the own turn");
}

#[test]
fn a_message_is_known_as_sent_from_here_by_its_id_and_before_its_receipt_by_its_text() {
    let mut machine = running();
    let id = steer(&mut machine, "mine");
    assert!(machine.sent_from_here("p1", "mine"), "no receipt yet");
    assert!(!machine.sent_from_here("p1", "theirs"));
    machine.queued_event(id, &receipt("p1"));
    machine.turn_event(&injected(&["p1"]).event);
    machine.queued_end(id);
    assert!(machine.sent_from_here("p1", "mine"), "while its turn runs");
    assert!(
        !machine.sent_from_here("p2", "mine"),
        "another client's, in the same words"
    );
    // One that became a turn of its own has no id, and is no message that
    // came without one.
    let id = steer(&mut machine, "late");
    machine.queued_event(id, &ev(TOOK));
    assert!(!machine.sent_from_here("", "theirs"));
}
