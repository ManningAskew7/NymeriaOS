//! Prompts a turn waits on, answered from a form (D131 to D135): when the
//! form opens and what it holds, the Enter guard, one form at a time, the
//! answer over REST, and one outcome line per record. The backend's answers
//! are given by hand. An id in a test's name (`p4_`) groups it with the
//! tests of the same behavior in `nym-core` and `tests/watch_pty.rs`; the
//! rest of the name says what holds.

use nym_core::prompt::{Answer, Prompt, Sent};
use nym_render::form_panel::FormBody;
use serde_json::Value;

use super::commands::{admin, answer, escape, executes, form_fixture, opened_thread, run};
use super::*;

/// The account the sessions here are signed in as.
const ME: &str = "me";

/// A session like [`ready`], signed in as [`ME`].
fn signed_in() -> Chat {
    let mut chat = chat();
    let mut connected = connection(Some(opened("A title")));
    connected.identity.id = ME.to_owned();
    chat.connected(connected, at(0));
    chat.catalog_fetched(Err("refused".to_owned()), at(0));
    chat
}

/// An entry of the waiting lists, owned by `user` ("" for none).
fn listed(record: &str, thread: &str, user: &str) -> Prompt {
    let mut entry = approval(record, thread);
    entry["user_id"] = json!(user);
    Prompt::hook_entry(&entry).expect("a prompt")
}

/// The open form's row labels and what its filter holds.
fn shown(chat: &Chat) -> (Vec<String>, String) {
    match chat.form_view().expect("a form").body {
        FormBody::List(list) => (
            list.options
                .into_iter()
                .map(|option| option.label)
                .collect(),
            list.filter.map(|filter| filter.text).unwrap_or_default(),
        ),
        other => panic!("{other:?}"),
    }
}

/// The open prompt form's title, or "" with none.
fn form_title(chat: &Chat) -> String {
    chat.form()
        .map(|form| form.title().to_owned())
        .unwrap_or_default()
}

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
        ["Approval needed: bash_execute (Deploy now?)\nArguments: deploy.sh"]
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
    assert_eq!(lines_about(&chat, "Approved"), ["Approved bash_execute."]);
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
        ["Denied bash_execute (desktop)."]
    );
}

// ----- P6, P7: one form at a time, prompts already waiting ----------------------

#[test]
fn p6_a_second_prompt_waits_for_the_first_form_and_none_is_lost() {
    let mut chat = ready();
    feed(&mut chat, feed_event(approval("rec-1", THREAD)));
    feed(&mut chat, feed_event(swap("fb-1")));
    assert_eq!(
        notice_text(&chat, at(1)),
        "Next question: swap models. Answer this one first."
    );
    let effects = enter(&mut chat, at(1000));
    assert_eq!(answers(&effects)[0].0, "rec-1");
    // The second is up now, its guard counted from its own opening, and
    // nothing calls it the next one beside it.
    assert!(format!("{:?}", chat.form_view()).contains("model-b"));
    assert_eq!(notice_text(&chat, at(1001)), "");
    assert!(answers(&enter(&mut chat, at(1200))).is_empty());
    assert_eq!(answers(&enter(&mut chat, at(1800)))[0].0, "fb-1");
    // A slash panel in the way also makes one wait.
    let mut chat = ready();
    chat.key(Key::char('/'), at(1));
    feed(&mut chat, feed_event(approval("rec-2", THREAD)));
    assert!(chat.form().is_none(), "the panel is up");
    let first = "Next question: approve bash_ex... It opens when this closes.";
    assert_eq!(notice_text(&chat, at(1)), first);
    chat.key(Key::plain(KeyCode::Backspace), at(2));
    assert!(chat.form().is_some(), "opened once the panel closed");
    assert_eq!(notice_text(&chat, at(3)), "");
}

/// A third prompt does not name itself the next question: the second is.
/// What names it goes with it, however it went.
#[test]
fn the_next_question_named_is_the_one_that_opens_next_and_only_while_it_waits() {
    let second = "Next question: swap models. Answer this one first.";
    let two_waiting = || {
        let mut chat = ready();
        submit(&mut chat, "go", at(0));
        feed(&mut chat, feed_event(approval("rec-1", THREAD)));
        feed(&mut chat, feed_event(swap("fb-1")));
        feed(&mut chat, feed_event(approval("rec-3", THREAD)));
        assert_eq!(notice_text(&chat, at(1)), second);
        chat
    };
    // Left pending: what is said of that stays, and the second opens.
    let mut chat = two_waiting();
    escape(&mut chat, at(1000));
    assert!(format!("{:?}", chat.form_view()).contains("model-b"));
    assert_eq!(
        notice_text(&chat, at(1001)),
        "Left pending: answer it with /hooks approvals."
    );
    // The second ended on another surface before its turn.
    let mut chat = two_waiting();
    let ended = json!({"type": "fallback_prompt_resolved", "thread_id": THREAD,
        "record_id": "fb-1", "outcome": "declined", "resolved_by": "desktop"});
    feed(&mut chat, feed_event(ended));
    assert_eq!(notice_text(&chat, at(2)), "");
    escape(&mut chat, at(1000));
    assert_eq!(form_title(&chat), "Deploy now?", "the third is up");
    // The third ended: the second is still the next.
    let mut chat = two_waiting();
    feed(
        &mut chat,
        feed_event(approval_resolved("rec-3", "denied", "desktop")),
    );
    assert_eq!(notice_text(&chat, at(2)), second);
    // The question about leaving takes the first's place: neither line
    // about `this one` is about it.
    let mut chat = two_waiting();
    chat.key(Key::ctrl('d'), at(20));
    assert!(chat.leave_asked());
    assert_eq!(notice_text(&chat, at(21)), "");
}

/// With a command's form open, and while the editor has the terminal.
#[test]
fn a_prompt_behind_another_form_says_it_opens_when_that_closes_until_it_does() {
    let mut chat = admin();
    run(&mut chat, "/model", at(1));
    answer(&mut chat, &form_fixture("model-picker")["response"], at(2));
    chat.feed(feed_event(swap("fb-1")), at(3));
    assert_eq!(form_title(&chat), "Select model");
    assert_eq!(
        notice_text(&chat, at(4)),
        "Next question: swap models. It opens when this closes."
    );
    escape(&mut chat, at(5));
    assert!(form_title(&chat).contains("Swap"), "{}", form_title(&chat));
    assert_eq!(notice_text(&chat, at(6)), "");

    // Nobody saw it, so it is not said on the return: the form is up.
    let mut chat = ready();
    chat.key(Key::ctrl('x'), at(1));
    chat.key(Key::ctrl('e'), at(2));
    chat.feed(feed_event(swap("fb-1")), at(3));
    chat.edited(Ok("draft".to_owned()), at(50));
    assert!(form_title(&chat).contains("Swap"), "{}", form_title(&chat));
    assert_eq!(notice_text(&chat, at(51)), "");
    // Ended while the editor was open: nothing opens, nothing is next.
    let mut chat = ready();
    chat.key(Key::ctrl('x'), at(1));
    chat.key(Key::ctrl('e'), at(2));
    chat.feed(feed_event(approval("rec-1", THREAD)), at(3));
    chat.feed(
        feed_event(approval_resolved("rec-1", "denied", "desktop")),
        at(4),
    );
    chat.edited(Ok("draft".to_owned()), at(50));
    assert!(chat.form().is_none());
    assert_eq!(notice_text(&chat, at(51)), "");
}

/// Its form comes soon enough: a line about the next question is never long
/// enough to be written to the transcript, whatever the tool is called.
#[test]
fn a_next_question_with_a_long_name_fits_the_bar_and_keeps_what_to_do() {
    let mut chat = ready();
    feed(&mut chat, feed_event(approval("rec-1", THREAD)));
    let before = notices(&chat);
    let mut long = approval("rec-2", THREAD);
    long["tool_name"] = json!("mcp__github__create_pull_request");
    feed(&mut chat, feed_event(long));
    assert_eq!(
        notice_text(&chat, at(1)),
        "Next question: approve mcp__github... Answer this one first."
    );
    assert_eq!(notices(&chat), before, "the bar holds it");
}

#[test]
fn p7_a_prompt_waiting_when_the_thread_opens_is_asked_and_one_elsewhere_is_a_notice() {
    let mut chat = chat();
    let mut connected = connection(Some(opened("A title")));
    connected.identity.id = ME.to_owned();
    let effects = chat.connected(connected, at(0));
    assert!(effects.contains(&Effect::Watch(WatchEffect::FetchPrompts)));
    let here = listed("rec-1", THREAD, ME);
    let there = listed("rec-2", "thread-2", ME);
    chat.heard(Heard::Prompts(vec![there, here]), at(5));
    assert!(chat.form().is_some(), "this thread's opens");
    assert!(
        notice_text(&chat, at(6)).contains("waits on thread thread-2."),
        "{}",
        notice_text(&chat, at(6))
    );
    // The same lists read again open nothing twice.
    enter(&mut chat, at(1000));
    chat.heard(Heard::Prompts(vec![listed("rec-1", THREAD, ME)]), at(1100));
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

/// The transcript's lines about how prompts ended or did not take: every
/// notice but an arrival.
fn ends(chat: &Chat) -> Vec<String> {
    notices(chat)
        .into_iter()
        .filter(|line| !line.starts_with("Approval needed"))
        .collect()
}

// ----- M4: the arguments, whole -----------------------------------------------------

#[test]
fn the_arrival_note_carries_every_argument_and_the_row_only_their_start() {
    let mut chat = ready();
    let command = format!(
        "cd /srv/app && git pull && ./deploy.sh --prod && curl {}",
        "x".repeat(300)
    );
    let arguments = json!({ "command": command }).to_string();
    let mut held = approval("rec-1", THREAD);
    held["tool_args_preview"] = json!(arguments);
    feed(&mut chat, feed_event(held));
    let note = lines_about(&chat, "Approval needed")
        .pop()
        .expect("the note");
    assert_eq!(
        note,
        format!("Approval needed: bash_execute (Deploy now?)\nArguments: {arguments}")
    );
    let Some(FormBody::List(list)) = chat.form_view().map(|view| view.body) else {
        panic!("a list");
    };
    assert!(
        list.options[0].meta.ends_with("..") && list.options[0].meta.len() <= 60,
        "{}",
        list.options[0].meta
    );
}

// ----- M1, M5: the editor and the pager have the terminal --------------------------

#[test]
fn a_prompt_that_arrives_while_the_editor_runs_opens_on_its_return_and_the_edited_text_is_the_draft()
 {
    let mut chat = ready();
    for character in "draft".chars() {
        chat.key(Key::char(character), at(1));
    }
    chat.key(Key::ctrl('x'), at(2));
    assert_eq!(
        chat.key(Key::ctrl('e'), at(3)),
        vec![Effect::OpenEditor("draft".to_owned())]
    );
    // The loop reads the feed while the editor has the terminal.
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    assert!(chat.form().is_none(), "nothing opens under the editor");
    chat.edited(
        Ok("a long message written in the editor\n".to_owned()),
        at(60_000),
    );
    // Back: the prompt opens now, its arrival said once, and the edited
    // text is the draft it put aside, never its filter.
    assert_eq!(form_title(&chat), "Deploy now?");
    assert_eq!(shown(&chat).1, "");
    assert_eq!(lines_about(&chat, "Approval needed").len(), 1);
    chat.key(Key::plain(KeyCode::Escape), at(60_010));
    chat.tick(at(61_000));
    assert!(chat.form().is_none());
    assert_eq!(chat.composer.text(), "a long message written in the editor");
}

#[test]
fn the_edited_text_filters_no_prompt_row_and_enter_counts_from_the_editors_return() {
    let mut chat = ready();
    chat.key(Key::ctrl('x'), at(2));
    chat.key(Key::ctrl('e'), at(3));
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    // Text that matches only the approve row (its arguments).
    chat.edited(Ok("deploy\n".to_owned()), at(60_000));
    assert_eq!(
        shown(&chat),
        (
            vec!["Approve bash_execute".to_owned(), "Deny".to_owned()],
            String::new()
        )
    );
    // The Enter that quit the editor, and any within the guard, answer
    // nothing.
    assert!(answers(&enter(&mut chat, at(60_001))).is_empty());
    assert!(answers(&enter(&mut chat, at(60_749))).is_empty());
    chat.key(Key::plain(KeyCode::Down), at(60_760));
    assert_eq!(
        answers(&enter(&mut chat, at(60_760))),
        [("rec-1".to_owned(), Answer::Hook { approved: false })]
    );
    assert_eq!(chat.composer.text(), "deploy", "the draft, as edited");
}

#[test]
fn a_prompt_that_arrives_while_the_pager_runs_opens_on_its_return_with_the_guard_from_then() {
    for result in [
        Ok(()),
        Err("No pager to show the transcript in.".to_owned()),
    ] {
        let mut chat = ready();
        submit(&mut chat, "go", at(10));
        complete_turn(&mut chat, at(20));
        assert!(run(&mut chat, "/transcript", at(30)).contains(&Effect::OpenPager));
        chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
        assert!(chat.form().is_none(), "nothing opens under the pager");
        chat.paged(result.clone(), at(30_000));
        assert_eq!(form_title(&chat), "Deploy now?", "{result:?}");
        // The Enter that ended `more` at the end of the file answers
        // nothing.
        assert!(answers(&enter(&mut chat, at(30_001))).is_empty());
        assert_eq!(answers(&enter(&mut chat, at(30_750))).len(), 1);
    }
}

#[test]
fn a_form_that_opened_before_the_editor_took_the_terminal_keeps_the_edited_text_as_the_draft() {
    let mut chat = ready();
    submit(&mut chat, "go", at(10));
    chat.key(Key::ctrl('x'), at(20));
    assert_eq!(
        chat.key(Key::ctrl('e'), at(21)),
        vec![Effect::OpenEditor(String::new())]
    );
    // Before the loop handed the terminal over: the question about leaving.
    chat.key(Key::ctrl('d'), at(22));
    assert!(chat.leave_asked());
    chat.edited(Ok("written in the editor\n".to_owned()), at(5000));
    assert_eq!(shown(&chat).1, "", "not in the question's filter");
    escape(&mut chat, at(5010));
    assert!(chat.form().is_none(), "stayed");
    assert_eq!(chat.composer.text(), "written in the editor");
}

// ----- L1: a prompt's form takes no text ---------------------------------------------

#[test]
fn typing_into_a_prompts_form_filters_nothing_restarts_its_guard_and_loses_no_draft() {
    let mut chat = ready();
    chat.composer.load("my draft");
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    for character in "ap".chars() {
        chat.key(Key::char(character), at(300));
    }
    chat.key(Key::plain(KeyCode::Backspace), at(300));
    assert_eq!(
        shown(&chat),
        (
            vec!["Approve bash_execute".to_owned(), "Deny".to_owned()],
            String::new()
        )
    );
    // Past the guard from the opening, but a line was being typed.
    assert!(answers(&enter(&mut chat, at(900))).is_empty());
    assert!(chat.form().is_some());
    // An Enter once the typing has stopped long enough is a decision.
    chat.key(Key::plain(KeyCode::Down), at(1060));
    assert_eq!(
        answers(&enter(&mut chat, at(1060))),
        [("rec-1".to_owned(), Answer::Hook { approved: false })]
    );
    assert_eq!(chat.composer.text(), "my draft");
}

// ----- M2: only the signed-in account's prompts ----------------------------------------

#[test]
fn only_the_signed_in_accounts_prompts_from_the_lists_are_shown() {
    // An admin's lists hold every account's prompts.
    let mut chat = signed_in();
    chat.heard(
        Heard::Prompts(vec![
            listed("rec-8", "their-thread", "someone-else"),
            listed("rec-9", THREAD, "someone-else"),
            listed("rec-7", THREAD, ""),
        ]),
        at(5),
    );
    assert!(chat.form().is_none(), "another account's, or no one's");
    assert_eq!(notice_text(&chat, at(6)), "", "and no notice either");
    assert!(notices(&chat).is_empty());
    chat.heard(Heard::Prompts(vec![listed("rec-1", THREAD, ME)]), at(10));
    assert_eq!(form_title(&chat), "Deploy now?");
}

// ----- L2: who answered --------------------------------------------------------------------

#[test]
fn an_end_told_while_the_answer_was_out_waits_for_it_and_names_who_unless_this_answer_took() {
    // Deny chosen here; the desktop's approval got there first, so this
    // client's call finds nothing (404).
    let mut chat = ready();
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    chat.key(Key::plain(KeyCode::Down), at(200));
    let prompt = answered_prompt(&enter(&mut chat, at(1000)));
    chat.feed(
        feed_event(approval_resolved("rec-1", "approved", "desktop")),
        at(1010),
    );
    assert!(
        ends(&chat).is_empty(),
        "nothing said before the call answers"
    );
    chat.heard(
        Heard::Answered {
            prompt,
            answer: Answer::Hook { approved: false },
            sent: Sent::Gone,
        },
        at(1020),
    );
    assert_eq!(ends(&chat), ["Approved bash_execute (desktop)."]);

    // The call took: this answer is the one that took effect, whatever the
    // event that came first says about who.
    let mut chat = ready();
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    let prompt = answered_prompt(&enter(&mut chat, at(1000)));
    chat.feed(
        feed_event(approval_resolved("rec-1", "approved", "me")),
        at(1010),
    );
    chat.heard(
        Heard::Answered {
            prompt,
            answer: Answer::Hook { approved: true },
            sent: Sent::Taken,
        },
        at(1020),
    );
    assert_eq!(ends(&chat), ["Approved bash_execute."]);
}

#[test]
fn a_failed_answer_is_not_asked_again_and_its_later_end_names_who() {
    let mut chat = signed_in();
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    let prompt = answered_prompt(&enter(&mut chat, at(1000)));
    chat.heard(
        Heard::Answered {
            prompt,
            answer: Answer::Hook { approved: true },
            sent: Sent::Failed("the backend did not answer".to_owned()),
        },
        at(1100),
    );
    // The lists read again: not opened again this session.
    chat.heard(Heard::Prompts(vec![listed("rec-1", THREAD, ME)]), at(1200));
    assert!(chat.form().is_none());
    chat.feed(
        feed_event(approval_resolved("rec-1", "denied", "desktop")),
        at(1300),
    );
    assert_eq!(
        ends(&chat),
        [
            "Could not answer the approval for bash_execute: the backend did not answer. If it \
             still waits, /hooks approvals lists it.",
            "Denied bash_execute (desktop)."
        ]
    );
}

// ----- L3: a prompt put back opens when the screen is free ----------------------------

#[test]
fn a_prompt_the_question_about_leaving_put_back_opens_when_a_timed_escape_closes_it() {
    let mut chat = ready();
    submit(&mut chat, "go", at(10));
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    assert_eq!(form_title(&chat), "Deploy now?");
    chat.key(Key::ctrl('d'), at(200));
    assert!(chat.leave_asked(), "the question about leaving is up");
    // Escape ("stay"), released by the loop's timer, with no key after it.
    chat.key(Key::plain(KeyCode::Escape), at(300));
    chat.tick(at(2000));
    assert_eq!(form_title(&chat), "Deploy now?", "open again");
    assert_eq!(
        lines_about(&chat, "Approval needed").len(),
        1,
        "its arrival said once"
    );
}

#[test]
fn a_commands_form_that_takes_a_prompts_place_gives_it_back_when_it_closes() {
    let mut chat = admin();
    run(&mut chat, "/model", at(1));
    chat.feed(feed_event(approval("rec-1", THREAD)), at(2));
    assert_eq!(form_title(&chat), "Deploy now?");
    answer(&mut chat, &form_fixture("model-picker")["response"], at(3));
    assert_eq!(form_title(&chat), "Select model", "the command's form");
    escape(&mut chat, at(4));
    assert_eq!(form_title(&chat), "Deploy now?", "the prompt is back");
    assert_eq!(lines_about(&chat, "Approval needed").len(), 1);
}

#[test]
fn a_prompt_waits_behind_the_path_menu_the_history_search_and_a_stop_on_the_way_out() {
    // The `@path` menu.
    let mut chat = ready();
    for character in "see @src/m".chars() {
        chat.key(Key::char(character), at(1));
    }
    chat.key(Key::plain(KeyCode::Tab), at(2));
    assert!(chat.paths_listed(
        "src/m",
        vec!["src/main.rs".to_owned(), "src/mod/".to_owned()]
    ));
    chat.feed(feed_event(approval("rec-1", THREAD)), at(3));
    assert!(chat.form().is_none(), "the menu is up");
    escape(&mut chat, at(4));
    assert_eq!(form_title(&chat), "Deploy now?", "the menu closed");

    // The history search.
    let mut chat = ready();
    chat.key(Key::ctrl('r'), at(1));
    chat.feed(feed_event(approval("rec-1", THREAD)), at(3));
    assert!(chat.form().is_none(), "the search is up");
    chat.key(Key::ctrl('g'), at(4));
    assert_eq!(form_title(&chat), "Deploy now?", "the search ended");

    // Leaving, once the stop asked on the way out is answered.
    let mut chat = ready();
    submit(&mut chat, "go", at(10));
    chat.turn(TurnUpdate::Sent, at(11));
    chat.leave_default = Some(LeaveChoice::Stop);
    assert_eq!(stops(&chat.key(Key::ctrl('d'), at(20))), 1);
    chat.feed(feed_event(approval("rec-1", THREAD)), at(30));
    assert!(chat.form().is_none(), "the session is leaving");
}

// ----- N2, N6, and once per record ---------------------------------------------------------

#[test]
fn prompts_on_other_threads_in_a_burst_are_counted_in_one_notice_and_each_is_told_once() {
    let mut chat = signed_in();
    chat.heard(
        Heard::Prompts(vec![
            listed("rec-2", "thread-2", ME),
            listed("rec-3", "thread-3", ME),
        ]),
        at(5),
    );
    assert_eq!(
        notice_text(&chat, at(6)),
        "2 prompts wait on other threads: /hooks approvals"
    );
    // One more while that shows joins it.
    let mut elsewhere = swap("fb-4");
    elsewhere["thread_id"] = json!("thread-4");
    chat.feed(feed_event(elsewhere), at(1000));
    assert_eq!(
        notice_text(&chat, at(1001)),
        "3 prompts wait on other threads: /hooks approvals and more"
    );
    // Once it is gone, one already told says nothing; a new one is told
    // alone.
    chat.heard(
        Heard::Prompts(vec![listed("rec-2", "thread-2", ME)]),
        at(10_000),
    );
    assert_eq!(notice_text(&chat, at(10_001)), "");
    chat.feed(feed_event(approval("rec-5", "thread-5")), at(10_002));
    assert_eq!(
        notice_text(&chat, at(10_003)),
        "/hooks approvals: bash_execute waits on thread thread-5."
    );
}

/// An ordinary thread id is long: the thread goes by its first characters,
/// so the notice fits the bar and nothing is copied into this thread.
#[test]
fn a_prompt_on_another_thread_fits_the_bar_and_leaves_this_transcript_alone() {
    let thread = "c62f0a1e-7d3b-4f7e-9a51-2f0d6b1c9e44";
    let mut chat = signed_in();
    chat.feed(feed_event(approval("rec-1", thread)), at(5));
    assert_eq!(
        notice_text(&chat, at(6)),
        "/hooks approvals: bash_execute waits on thread c62f0a1e."
    );
    for index in 2..12 {
        let mut prompt = if index % 2 == 0 {
            swap(&format!("fb-{index}"))
        } else {
            approval(&format!("rec-{index}"), "")
        };
        prompt["thread_id"] = json!(thread);
        chat.feed(feed_event(prompt), at(10 + index));
    }
    assert_eq!(
        notice_text(&chat, at(40)),
        "11 prompts wait on other threads: /hooks approvals and more"
    );
    assert_eq!(notices(&chat), Vec::<String>::new());
}

#[test]
fn an_answer_whose_result_arrives_after_a_switch_names_its_thread() {
    let mut chat = admin();
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    let prompt = answered_prompt(&enter(&mut chat, at(1000)));
    run(&mut chat, "/thread switch thread-2", at(1100));
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(1200),
    );
    chat.thread_opened(Ok(opened_thread("thread-2", "")), at(1300));
    chat.heard(
        Heard::Answered {
            prompt,
            answer: Answer::Hook { approved: true },
            sent: Sent::Taken,
        },
        at(1400),
    );
    assert_eq!(
        lines_about(&chat, "Approved"),
        ["Thread thread-1: Approved bash_execute."]
    );
}

#[test]
fn a_prompts_form_a_switch_closes_goes_with_the_thread_left() {
    let mut chat = admin();
    // Typed before the prompt came; its answer switches threads.
    run(&mut chat, "/thread switch thread-2", at(1));
    chat.feed(feed_event(approval("rec-1", THREAD)), at(2));
    assert_eq!(form_title(&chat), "Deploy now?");
    answer(
        &mut chat,
        &form_fixture("hint-switch-thread")["response"],
        at(3),
    );
    chat.thread_opened(Ok(opened_thread("thread-2", "")), at(4));
    chat.key(Key::char('x'), at(5));
    assert!(chat.form().is_none(), "thread-1's prompt is not asked here");
}

#[test]
fn the_end_of_a_prompt_on_another_thread_prints_nothing_here() {
    let mut chat = ready();
    let mut ended = approval_resolved("rec-2", "approved", "desktop");
    ended["thread_id"] = json!("thread-2");
    feed(&mut chat, feed_event(ended));
    assert!(notices(&chat).is_empty(), "{:?}", notices(&chat));
}

#[test]
fn lists_read_again_never_ask_a_prompt_whose_form_is_open_or_whose_end_was_said() {
    // Its form is open.
    let mut chat = signed_in();
    chat.feed(feed_event(approval("rec-1", THREAD)), at(100));
    chat.heard(Heard::Prompts(vec![listed("rec-1", THREAD, ME)]), at(200));
    assert_eq!(answers(&enter(&mut chat, at(1000))).len(), 1);
    assert!(chat.form().is_none(), "not asked a second time");

    // Its end was said (the list was read before it ended).
    let mut chat = signed_in();
    feed(
        &mut chat,
        feed_event(approval_resolved("rec-1", "denied", "desktop")),
    );
    chat.heard(Heard::Prompts(vec![listed("rec-1", THREAD, ME)]), at(10));
    assert!(chat.form().is_none());
}
