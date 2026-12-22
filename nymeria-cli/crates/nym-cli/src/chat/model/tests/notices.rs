//! Notices the bar cuts: what does not fit there is written to the
//! transcript, once, so what to do about it can be read.

use nym_core::prompt::{Answer, Prompt, Sent};
use nym_core::state::Step;
use nym_render::status::notice_is_cut;

use super::commands::{admin, key, run};
use super::crossings::{switch_lands, switched_before_the_first_message_landed};
use super::steering::{holding, steer, took_the_thread};
use super::*;

/// 60 cells is the bar's room for a notice, `Warning: ` included.
const FITS: &str = "Forty and eleven cells, the most a warning can hold";
const LONG: &str =
    "It may have been delivered already: open the thread and check before resending.";

fn warning(text: &str) -> StatusNotice {
    StatusNotice {
        text: text.to_owned(),
        level: NoticeLevel::Warning,
    }
}

#[test]
fn a_notice_the_bar_cuts_is_written_to_the_transcript_whole_and_once() {
    let mut chat = ready();
    chat.warn(LONG, at(10));
    assert_eq!(chat.notice(at(11)), Some(warning(LONG)), "in the bar still");
    assert_eq!(notices(&chat), [LONG]);
    // Said again while it shows, and right after it went.
    chat.warn(LONG, at(20));
    chat.warn(LONG, at(20) + NOTICE_TTL + at(1));
    assert_eq!(notices(&chat), [LONG]);
    // Something else came between: it is news again.
    submit(&mut chat, "hello", at(30_000));
    complete_turn(&mut chat, at(30_010));
    chat.warn(LONG, at(30_020));
    assert_eq!(notices(&chat), [LONG, LONG]);
}

#[test]
fn said_again_while_it_shows_it_is_not_written_again_below_what_came_since() {
    // A key pressed twice while a reply streams.
    let mut chat = ready();
    submit(&mut chat, "hello", at(1));
    chat.turn(reply("one "), at(2));
    chat.warn(LONG, at(10));
    chat.turn(reply("two "), at(20));
    chat.warn(LONG, at(1000));
    assert_eq!(notices(&chat), [LONG]);
    // Gone from the bar, and the reply still being written: the line under
    // it is the last thing written.
    chat.turn(reply("three "), at(8000));
    chat.tick(at(8000));
    assert_eq!(chat.notice(at(8000)), None);
    chat.warn(LONG, at(8001));
    assert_eq!(notices(&chat), [LONG]);
}

/// The replies in the transcript, each as its steps.
fn replies(chat: &Chat) -> Vec<&[Step]> {
    chat.session
        .transcript
        .iter()
        .filter_map(|entry| match entry {
            Entry::Assistant(reply) => Some(reply.steps.as_slice()),
            _ => None,
        })
        .collect()
}

/// The screen's side of this is in `chat/screen.rs`
/// (`a_long_notice_at_any_moment_of_a_reply_changes_no_row_of_it`).
#[test]
fn a_long_notice_leaves_the_reply_it_came_during_one_entry() {
    // Refused with a sentence the bar cannot hold, inside a code fence.
    let mut chat = holding();
    chat.turn(reply("```python\ndef one():\n    return 1\n"), at(15));
    let id = steer(&mut chat, "and the logs", at(20));
    chat.stream(
        id,
        wire(
            json!({"type": "error", "content": "HTTP 429: At the turn limit; not started.",
            "code": "api_transport_error", "thread_id": THREAD}),
        ),
        at(30),
    );
    chat.stream(id, ended(Delivery::NotSent), at(30));
    let code = "```python\ndef one():\n    return 1\n\ndef two():\n    return 2\n```\nDone.\n";
    chat.turn(reply("\ndef two():\n    return 2\n```\nDone.\n"), at(40));
    assert_eq!(replies(&chat), [[Step::Text(code.to_owned())]]);
    let notice = "Message returned to the composer: HTTP 429: At the turn limit; not started.";
    assert_eq!(notices(&chat), [notice]);
    // It has its place under the reply and its summary.
    chat.turn(done(), at(50));
    let last = chat.session.transcript.last();
    assert_eq!(last, Some(&Entry::Command(CommandExchange::note(notice))));
}

/// What one session says of something else than the turn on screen.
type Says = fn(&mut Chat);

/// Sessions about to say something of another thread, or of the feed, with
/// how it comes about.
fn asides() -> Vec<(&'static str, Chat, Says)> {
    let feed_trouble: Says = |chat| {
        let trouble = json!({"type": "error", "content": "The feed fell behind."});
        chat.feed(feed_event(trouble), at(100));
    };
    let turn_left: Says = |chat| {
        chat.turn(TurnUpdate::Sent, at(100));
    };
    // Sent into the turn on the thread left, and it never went out.
    let mut steered = admin();
    submit(&mut steered, "first", at(1));
    steered.turn(took_the_thread(), at(2));
    let id = steer(&mut steered, "and the logs", at(3));
    run(&mut steered, "/thread switch thread-2", at(4));
    switch_lands(&mut steered, at(5));
    assert_eq!(
        id,
        steered.steered.keys().next().copied().expect("its stream")
    );
    let steer_unsent: Says = |chat| {
        let id = chat.steered.keys().next().copied().expect("its stream");
        chat.stream(id, ended(Delivery::NotSent), at(100));
    };
    // Answered on the thread left; the answer's result comes later.
    let approval = json!({"type": "hook_approval", "thread_id": THREAD, "record_id": "rec-1",
        "tool_name": "bash_execute", "prompt": "Deploy now?", "tool_args_preview": "ls"});
    let mut answered = admin();
    answered.feed(feed_event(approval), at(1));
    key(&mut answered, KeyCode::Enter, at(1000));
    run(&mut answered, "/thread switch thread-2", at(1001));
    switch_lands(&mut answered, at(1002));
    let prompt_answered: Says = |chat| {
        let entry = json!({"record_id": "rec-1", "thread_id": THREAD,
            "tool_name": "bash_execute"});
        chat.heard(
            Heard::Answered {
                prompt: Prompt::hook_entry(&entry).expect("a prompt"),
                answer: Answer::Hook { approved: true },
                sent: Sent::Taken,
            },
            at(1100),
        );
    };
    vec![
        ("Live updates: The feed fell behind.", ready(), feed_trouble),
        (
            "The turn on thread 0000abcd keeps running on the backend; its reply will be in that \
             thread.",
            switched_before_the_first_message_landed().0,
            turn_left,
        ),
        (
            "A message for thread thread-1 was not sent; it is back in the composer.",
            steered,
            steer_unsent,
        ),
        (
            "Thread thread-1: Approved bash_execute.",
            answered,
            prompt_answered,
        ),
    ]
}

#[test]
fn what_is_said_of_another_thread_or_of_the_feed_never_splits_the_reply_on_screen() {
    for (line, mut chat, says) in asides() {
        let response = |text: &str| {
            let payload = json!({"type": "response", "content": text}).to_string();
            event::parse(&payload, None).expect("an event")
        };
        chat.session.start_turn("hello", Vec::new(), at(50));
        chat.session.apply(&response("The important wo"), at(60));
        says(&mut chat);
        chat.session.apply(&response("rd is here."), at(2000));
        assert_eq!(notices(&chat).last().map(String::as_str), Some(line));
        assert_eq!(
            replies(&chat).last(),
            Some(&[Step::Text("The important word is here.".to_owned())].as_slice()),
            "{line}"
        );
    }
}

#[test]
fn said_again_with_only_another_notice_between_it_is_not_written_twice() {
    let mut chat = ready();
    chat.warn(LONG, at(10));
    chat.warn(FITS, at(20));
    chat.warn(LONG, at(30));
    assert_eq!(notices(&chat), [LONG]);
    assert_eq!(chat.notice(at(31)), Some(warning(LONG)));
}

#[test]
fn a_notice_that_fits_the_bar_stays_out_of_the_transcript() {
    let mut chat = ready();
    assert!(!notice_is_cut(&warning(FITS)));
    chat.warn(FITS, at(10));
    assert_eq!(chat.notice(at(11)), Some(warning(FITS)));
    assert_eq!(notices(&chat), Vec::<String>::new());
    // One more cell and it is cut: `Warning: ` takes nine of the sixty.
    let over = format!("{FITS}.");
    assert!(notice_is_cut(&warning(&over)));
    chat.warn(&over, at(20));
    assert_eq!(notices(&chat), [over.as_str()]);
    // The same words without that lead have the room.
    let mut chat = ready();
    chat.say(&over, at(10));
    assert_eq!(notices(&chat), Vec::<String>::new());
}

#[test]
fn before_the_connection_a_long_notice_is_one_of_the_launchs_notes() {
    let mut chat = chat();
    chat.warn(LONG, at(10));
    chat.warn(LONG, at(20));
    assert_eq!(chat.notes(), [said(LONG)]);
    assert_eq!(notices(&chat), Vec::<String>::new());
}

#[test]
fn a_stream_errors_copy_in_the_bar_is_not_written_a_second_time() {
    let mut chat = ready();
    submit(&mut chat, "hello", at(10));
    let words = format!("The provider refused the request. {LONG}");
    chat.turn(
        wire(json!({"type": "error", "content": words, "code": "http_400", "thread_id": THREAD})),
        at(20),
    );
    assert_eq!(chat.notice(at(21)).map(|notice| notice.text), Some(words));
    assert_eq!(notices(&chat), Vec::<String>::new(), "the turn shows it");
}

/// The case the rule is for: resending a message that did arrive makes two.
#[test]
fn a_message_that_may_have_arrived_comes_back_with_the_advice_to_check_first() {
    let mut chat = holding();
    let id = steer(&mut chat, "and the logs", at(20));
    chat.stream(id, ended(Delivery::Unanswered), at(30));
    assert_eq!(chat.composer.text(), "and the logs");
    let shown = chat.notice(at(31)).expect("a notice");
    assert!(notice_is_cut(&shown), "the bar cannot hold it");
    assert_eq!(notices(&chat), [shown.text.as_str()]);
    assert!(
        shown.text.ends_with("Check the thread before resending."),
        "{}",
        shown.text
    );
}
