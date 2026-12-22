//! A form (a command's, a question of this client's own, a prompt's) and
//! the chat draft it puts aside, whose caret comes back with it; and the
//! keys a form's footer names on a terminal without Unicode.

use nym_render::footer::FooterCtx;
use nym_render::form_panel::form_panel_rows;
use nym_render::{RenderCaps, Theme};

use super::commands::{admin, answer, escape, form_fixture, key, run, typed};
use super::rewind::{answered, hello_history};
use super::*;

fn left(chat: &mut Chat, times: usize, now: Duration) {
    for _ in 0..times {
        key(chat, KeyCode::Left, now);
    }
}

fn approval() -> FeedItem {
    feed_event(
        json!({"type": "hook_approval", "thread_id": THREAD, "record_id": "rec-1",
        "tool_name": "bash_execute", "prompt": "Deploy now?", "tool_args_preview": "ls"}),
    )
}

/// What opens over the draft, on a session ready for it.
type Opens = fn(&mut Chat, Duration);

/// Each way a form takes the composer over while a draft is in it.
fn takeovers() -> [(&'static str, Chat, Opens); 3] {
    let mut picker = admin();
    run(&mut picker, "/model", at(20));
    let mut undo = answered();
    run(&mut undo, "/undo", at(20));
    [
        ("a command's form", picker, |chat, now| {
            answer(chat, &form_fixture("model-picker")["response"], now);
        }),
        ("the question of /undo", undo, |chat, now| {
            chat.history_read(Ok(hello_history()), now);
        }),
        ("a prompt", ready(), |chat, now| {
            chat.feed(approval(), now);
        }),
    ]
}

#[test]
fn a_draft_comes_back_from_every_form_with_its_caret_where_it_was() {
    for (what, mut chat, opens) in takeovers() {
        typed(&mut chat, "fix the tests", at(30));
        left(&mut chat, 5, at(31));
        opens(&mut chat, at(40));
        assert!(chat.form().is_some(), "{what} is open");
        assert_eq!(chat.composer.text(), "", "{what} has the composer");
        escape(&mut chat, at(2000));
        assert!(chat.form().is_none(), "{what} is closed");
        typed(&mut chat, "unit ", at(3000));
        assert_eq!(chat.composer.text(), "fix the unit tests", "after {what}");
    }
}

#[test]
fn a_draft_under_a_history_walk_or_a_search_comes_back_from_every_form() {
    let over: [(&str, Vec<Key>); 2] = [
        ("a walk", vec![Key::plain(KeyCode::PageUp)]),
        ("a search", vec![Key::ctrl('r'), Key::char('l')]),
    ];
    for (over, keys) in over {
        for (what, mut chat, opens) in takeovers() {
            chat.composer.remember("an older line");
            typed(&mut chat, "typed by hand", at(30));
            for key in &keys {
                chat.key(key.clone(), at(31));
            }
            assert_eq!(chat.composer.text(), "an older line", "{over}");
            opens(&mut chat, at(40));
            // A prompt waits for a search to end.
            if chat.composer.search_status().is_some() {
                escape(&mut chat, at(1000));
                chat.tick(at(1100));
            }
            assert!(chat.form().is_some(), "{what} is open over {over}");
            escape(&mut chat, at(3000));
            assert_eq!(chat.composer.text(), "typed by hand", "{what} over {over}");
        }
    }
}

#[test]
fn keys_held_as_a_form_opened_join_the_draft_where_they_were_typed() {
    let mut chat = admin();
    run(&mut chat, "/model", at(1));
    typed(&mut chat, "run tests", at(2));
    left(&mut chat, 5, at(3));
    chat.bursts = PasteBursts::new(true);
    typed(&mut chat, "the unit ", at(10));
    assert_eq!(chat.composer.text(), "run tests", "held");
    answer(&mut chat, &form_fixture("model-picker")["response"], at(11));
    chat.tick(at(1000));
    escape(&mut chat, at(2000));
    chat.tick(at(3000));
    assert_eq!(chat.composer.text(), "run the unit tests");
    assert_eq!(chat.composer.caret(), "run the unit ".len());
}

#[test]
fn what_a_stop_hands_back_goes_below_the_draft_and_the_caret_after_it() {
    let mut chat = admin();
    submit(&mut chat, "first", at(1));
    submit(&mut chat, "waiting", at(2));
    run(&mut chat, "/model", at(3));
    typed(&mut chat, "draft", at(4));
    left(&mut chat, 2, at(5));
    answer(&mut chat, &form_fixture("model-picker")["response"], at(6));
    chat.key(Key::ctrl('c'), at(7));
    answer_stop(
        &mut chat,
        Ok(StopOutcome {
            status: StopStatus::Idle,
            ..StopOutcome::default()
        }),
        at(8),
    );
    escape(&mut chat, at(9));
    assert_eq!(chat.composer.text(), "draft\n---\nwaiting");
    assert_eq!(chat.composer.caret(), "draft\n---\nwaiting".len());
}

/// The open form's last row as a terminal without Unicode draws it.
fn ascii_footer(chat: &Chat) -> String {
    let theme = Theme::default();
    let ctx = FooterCtx {
        width: 80,
        theme: &theme,
        caps: RenderCaps {
            unicode: false,
            hyperlinks: false,
            color: true,
        },
    };
    form_panel_rows(&chat.form_view().expect("a form"), 20, &ctx)
        .last()
        .expect("a row")
        .text()
}

#[test]
fn every_forms_footer_is_ascii_on_a_terminal_without_unicode() {
    let server = |id: &str| {
        let mut chat = admin();
        run(&mut chat, "/model", at(1));
        answer(&mut chat, &form_fixture(id)["response"], at(2));
        ascii_footer(&chat)
    };
    // The server's own words, and the step's default ones.
    assert_eq!(
        server("scope-picker"),
        "Left/Right tab - Enter apply - Esc cancel"
    );
    assert_eq!(
        server("checkbox-form"),
        "Up/Down move - Space toggle - Enter set - Esc close"
    );

    let mut chat = ready();
    submit(&mut chat, "long task", at(1));
    chat.turn(reply("working"), at(2));
    chat.key(Key::ctrl('d'), at(3));
    assert_eq!(
        ascii_footer(&chat),
        "Up/Down move - Enter choose - Esc stay"
    );

    let mut chat = answered();
    run(&mut chat, "/undo", at(20));
    chat.history_read(Ok(hello_history()), at(21));
    assert_eq!(ascii_footer(&chat), "Enter remove it - Esc keep it");

    let mut chat = ready();
    chat.feed(approval(), at(1));
    assert_eq!(
        ascii_footer(&chat),
        "Enter decide - Esc later (/hooks approvals) - no answer = deny"
    );
}
