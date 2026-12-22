//! Behavior tests through [`Composer::handle`]: every binding of the
//! inventory's key table (section 4.3) that the composer owns, the inherited
//! emacs set, and expected behaviors 23 and 25. Each asserts the text, the
//! caret and the outcome.

use super::*;

fn idle() -> Context {
    Context::default()
}

fn busy() -> Context {
    Context {
        busy: true,
        ..Context::default()
    }
}

/// A composer holding `text` with the caret at byte `caret`.
fn at(text: &str, caret: usize) -> Composer {
    let mut buffer = Buffer::from_text(text);
    buffer.set_caret(caret);
    Composer {
        buffer,
        ..Composer::default()
    }
}

fn with_history(lines: &[&str]) -> Composer {
    Composer::new(History::new(lines))
}

fn key(code: KeyCode) -> Key {
    Key::plain(code)
}

fn press(composer: &mut Composer, key: Key) -> Outcome {
    composer.handle(key, &idle())
}

fn type_str(composer: &mut Composer, text: &str) {
    for c in text.chars() {
        assert_eq!(press(composer, Key::char(c)), Outcome::None);
    }
}

fn state(composer: &Composer) -> (&str, usize) {
    (composer.text(), composer.caret())
}

// Row 1: Enter.

#[test]
fn enter_submits_and_the_text_stays_until_the_app_finishes_the_submit() {
    let mut c = at("hello", 2);
    assert_eq!(
        press(&mut c, key(KeyCode::Enter)),
        Outcome::Submit("hello".into())
    );
    assert_eq!(state(&c), ("hello", 2), "a rejected submit keeps the draft");
    assert!(c.finish_submit("hello", true));
    assert_eq!(state(&c), ("", 0));
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "hello", "the line was recorded");
}

#[test]
fn finish_submit_records_only_when_the_app_allows_it() {
    let mut c = at("/auth set key sk-123", 0);
    press(&mut c, key(KeyCode::Enter));
    assert!(!c.finish_submit("/auth set key sk-123", false));
    assert_eq!(c.text(), "");
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "", "a secret line never enters history");
}

#[test]
fn enter_on_blank_text_submits_nothing_and_clears_it() {
    let mut c = at(" \n ", 3);
    assert_eq!(press(&mut c, key(KeyCode::Enter)), Outcome::None);
    assert_eq!(state(&c), ("", 0));
}

#[test]
fn enter_after_an_unescaped_backslash_inserts_a_newline_instead() {
    let mut c = at("line one\\", 9);
    assert_eq!(press(&mut c, key(KeyCode::Enter)), Outcome::None);
    assert_eq!(state(&c), ("line one\n", 9));

    let mut c = at("a\\  b", 4);
    press(&mut c, key(KeyCode::Enter));
    assert_eq!(
        state(&c),
        ("a\nb", 2),
        "spaces between the backslash and the caret go too"
    );

    let mut c = at("a\\\\", 3);
    assert_eq!(
        press(&mut c, key(KeyCode::Enter)),
        Outcome::Submit("a\\\\".into()),
        "an escaped backslash submits"
    );
}

// Rows 2 and 3, and the kitty Shift+Enter mapping.

#[test]
fn ctrl_j_inserts_a_newline() {
    let mut c = at("ab", 1);
    assert_eq!(press(&mut c, Key::ctrl('j')), Outcome::None);
    assert_eq!(state(&c), ("a\nb", 2));
}

#[test]
fn alt_enter_inserts_a_newline() {
    let mut c = at("ab", 2);
    assert_eq!(
        press(&mut c, Key::new(KeyCode::Enter, Modifiers::ALT)),
        Outcome::None
    );
    assert_eq!(state(&c), ("ab\n", 3));
}

#[test]
fn shift_enter_inserts_a_newline() {
    let mut c = at("ab", 0);
    assert_eq!(
        press(&mut c, Key::new(KeyCode::Enter, Modifiers::SHIFT)),
        Outcome::None
    );
    assert_eq!(state(&c), ("\nab", 1));
}

// Rows 9, 10 and 11, and the inherited Up and Down history walk.

#[test]
fn up_and_down_in_a_form_text_step_move_the_caret_and_never_touch_history() {
    let form = Context {
        history: false,
        ..Context::default()
    };
    let mut c = with_history(&["old prompt"]);
    c.set_text("pasted\nvalue");
    assert_eq!(c.handle(key(KeyCode::Up), &form), Outcome::None);
    assert_eq!(state(&c), ("pasted\nvalue", 5));
    assert_eq!(c.handle(key(KeyCode::Up), &form), Outcome::None);
    assert_eq!(state(&c), ("pasted\nvalue", 5), "the first row stops here");
    assert_eq!(c.handle(key(KeyCode::Down), &form), Outcome::None);
    assert_eq!(c.handle(key(KeyCode::Down), &form), Outcome::None);
    assert_eq!(
        state(&c),
        ("pasted\nvalue", 12),
        "no queued recall in a form either"
    );
    assert_eq!(c.handle(Key::ctrl('r'), &form), Outcome::None);
    assert_eq!(c.search_status(), None, "no history search in a form");
}

#[test]
fn down_on_the_last_row_with_no_newer_history_recalls_queued_messages() {
    let mut c = at("a\nb", 0);
    assert_eq!(press(&mut c, key(KeyCode::Down)), Outcome::None);
    assert_eq!(state(&c), ("a\nb", 2));
    assert_eq!(press(&mut c, key(KeyCode::Down)), Outcome::RecallQueued);
    assert_eq!(state(&c), ("a\nb", 2));
}

#[test]
fn remember_keeps_a_line_for_up_and_leaves_the_draft() {
    let mut c = with_history(&["old"]);
    type_str(&mut c, "draft");
    assert!(c.remember("came\u{0}back"));
    assert!(
        !c.remember("cameback"),
        "equal to the newest entry once cleaned"
    );
    assert!(!c.remember("  "), "blank");
    assert!(!c.remember("old"), "an entry already, if not the newest");
    assert_eq!(c.text(), "draft");
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "cameback", "cleaned as a paste is");
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "old");
}

#[test]
fn up_walks_history_from_the_first_row_and_down_brings_the_draft_back() {
    let mut c = with_history(&["older", "newer"]);
    type_str(&mut c, "dra");
    press(&mut c, key(KeyCode::Left));
    assert_eq!(press(&mut c, key(KeyCode::Up)), Outcome::None);
    assert_eq!(state(&c), ("newer", 5));
    assert!(c.browsing_history());
    press(&mut c, Key::ctrl('p'));
    assert_eq!(state(&c), ("older", 5), "Ctrl+P is Up");
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "older", "nothing older");
    press(&mut c, Key::ctrl('n'));
    assert_eq!(c.text(), "newer", "Ctrl+N is Down");
    assert_eq!(press(&mut c, key(KeyCode::Down)), Outcome::None);
    assert_eq!(state(&c), ("dra", 2), "the draft and its caret are back");
    assert!(!c.browsing_history());
    assert_eq!(press(&mut c, key(KeyCode::Down)), Outcome::RecallQueued);
}

#[test]
fn page_up_and_page_down_walk_history_from_any_row_and_keep_the_draft() {
    let mut c = with_history(&["older", "newer\nof two rows"]);
    c.set_text("one\ntwo");
    press(&mut c, key(KeyCode::Left));
    // Up would first cross the draft's own rows.
    assert_eq!(press(&mut c, key(KeyCode::PageUp)), Outcome::None);
    assert_eq!(c.text(), "newer\nof two rows");
    assert!(c.browsing_history());
    press(&mut c, key(KeyCode::PageUp));
    assert_eq!(c.text(), "older");
    press(&mut c, key(KeyCode::PageUp));
    assert_eq!(c.text(), "older", "nothing older");
    press(&mut c, key(KeyCode::PageDown));
    assert_eq!(c.text(), "newer\nof two rows");
    // From its first row: Down would go to the second.
    assert_eq!(press(&mut c, key(KeyCode::PageDown)), Outcome::None);
    assert_eq!(state(&c), ("one\ntwo", 6), "the draft and its caret");
    assert!(!c.browsing_history());
    assert_eq!(
        press(&mut c, key(KeyCode::PageDown)),
        Outcome::None,
        "only Down takes back what is queued"
    );
    assert_eq!(state(&c), ("one\ntwo", 6));
}

#[test]
fn alt_less_shows_the_oldest_entry_and_alt_greater_the_draft() {
    let mut c = with_history(&["oldest", "middle", "newest"]);
    type_str(&mut c, "dra");
    press(&mut c, key(KeyCode::Left));
    assert_eq!(press(&mut c, Key::alt('>')), Outcome::None);
    assert_eq!(state(&c), ("dra", 2), "the draft is shown already");
    assert_eq!(press(&mut c, Key::alt('<')), Outcome::None);
    assert_eq!(c.text(), "oldest");
    press(&mut c, key(KeyCode::PageDown));
    assert_eq!(c.text(), "middle", "the walk goes on from there");
    press(&mut c, Key::char('!'));
    press(&mut c, Key::alt('<'));
    assert_eq!(c.text(), "oldest");
    press(&mut c, Key::char('!'));
    press(&mut c, Key::alt('<'));
    assert_eq!(c.text(), "oldest!", "shown already: the change to it stays");
    press(&mut c, Key::alt('>'));
    assert_eq!(state(&c), ("dra", 2), "the draft and its caret");
    assert!(!c.browsing_history());

    let mut empty = at("draft", 1);
    press(&mut empty, Key::alt('<'));
    assert_eq!(state(&empty), ("draft", 1), "no history to show");
}

#[test]
fn the_history_keys_leave_a_form_step_and_a_secret_alone() {
    let form = Context {
        history: false,
        ..Context::default()
    };
    for ctx in [form, secret()] {
        let mut c = with_history(&["old prompt"]);
        c.set_text("value");
        for key in [
            key(KeyCode::PageUp),
            Key::alt('<'),
            key(KeyCode::PageDown),
            Key::alt('>'),
        ] {
            assert_eq!(c.handle(key.clone(), &ctx), Outcome::None);
            assert_eq!(state(&c), ("value", 5), "after {key:?}");
        }
    }
}

#[test]
fn the_draft_keeps_its_undo_history_across_a_walk() {
    for (there, back) in [
        (key(KeyCode::Up), key(KeyCode::Down)),
        (key(KeyCode::PageUp), key(KeyCode::PageDown)),
        (Key::alt('<'), Key::alt('>')),
    ] {
        let mut c = with_history(&["entry"]);
        type_str(&mut c, "one two");
        press(&mut c, there);
        assert_eq!(c.text(), "entry");
        press(&mut c, back);
        press(&mut c, Key::ctrl('z'));
        assert_eq!(c.text(), "one ");
    }
}

#[test]
fn up_and_down_move_through_wrapped_rows_before_history() {
    let narrow = Context {
        width: 5,
        ..Context::default()
    };
    let mut c = with_history(&["old"]);
    c.set_text("abcdefgh");
    c.buffer.set_caret(6);
    assert_eq!(c.handle(key(KeyCode::Up), &narrow), Outcome::None);
    assert_eq!(state(&c), ("abcdefgh", 2), "same column, row above");
    assert_eq!(c.handle(key(KeyCode::Up), &narrow), Outcome::None);
    assert_eq!(c.text(), "old", "the first row walks history");

    let mut c = at("abcdefgh", 2);
    assert_eq!(c.handle(key(KeyCode::Down), &narrow), Outcome::None);
    assert_eq!(state(&c), ("abcdefgh", 6));
    assert_eq!(
        c.handle(key(KeyCode::Down), &idle()),
        Outcome::RecallQueued,
        "without a width the line is one row"
    );
}

#[test]
fn the_goal_column_survives_a_short_row() {
    let mut c = at("abcdef\nx\nabcdef", 5);
    press(&mut c, key(KeyCode::Down));
    assert_eq!(c.caret(), 8, "clamped to the short row's end");
    press(&mut c, key(KeyCode::Down));
    assert_eq!(c.caret(), 14, "back at column five");
}

// Rows 17 to 19: Escape and Ctrl+G.

#[test]
fn escape_is_handed_to_the_app() {
    let mut c = at("text", 4);
    assert_eq!(press(&mut c, key(KeyCode::Escape)), Outcome::Escape);
    assert_eq!(state(&c), ("text", 4));
}

#[test]
fn ctrl_g_is_handed_to_the_app_as_abort() {
    let mut c = at("text", 1);
    assert_eq!(press(&mut c, Key::ctrl('g')), Outcome::Abort);
    assert_eq!(state(&c), ("text", 1));
}

// Row 20 and expected behavior 23: Ctrl+C.

#[test]
fn ctrl_c_on_an_idle_buffer_clears_it_and_never_exits() {
    let mut c = at("half typed", 4);
    assert_eq!(press(&mut c, Key::ctrl('c')), Outcome::None);
    assert_eq!(state(&c), ("", 0));
    assert_eq!(
        press(&mut c, Key::ctrl('c')),
        Outcome::Interrupt,
        "an empty idle buffer only reports the press"
    );
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "half typed", "the clear is undoable");
}

#[test]
fn ctrl_c_during_a_turn_interrupts_and_keeps_the_text() {
    let mut c = at("next question", 4);
    assert_eq!(c.handle(Key::ctrl('c'), &busy()), Outcome::Interrupt);
    assert_eq!(state(&c), ("next question", 4));
}

#[test]
fn ctrl_c_while_browsing_history_clears_and_ends_the_walk() {
    let mut c = with_history(&["old"]);
    type_str(&mut c, "draft");
    press(&mut c, key(KeyCode::Up));
    press(&mut c, Key::ctrl('c'));
    assert_eq!(c.text(), "");
    assert!(!c.browsing_history());
    assert_eq!(press(&mut c, key(KeyCode::Down)), Outcome::RecallQueued);
}

// Row 21: Ctrl+R.

#[test]
fn ctrl_r_finds_older_matches_on_each_press_and_cancel_restores_the_draft() {
    let mut c = with_history(&["deploy prod", "ls", "deploy staging", "echo"]);
    type_str(&mut c, "draft");
    press(&mut c, key(KeyCode::Left));
    assert_eq!(press(&mut c, Key::ctrl('r')), Outcome::None);
    assert_eq!(
        c.search_status(),
        Some(SearchStatus {
            query: "",
            failing: false
        })
    );
    type_str(&mut c, "dep");
    assert_eq!(state(&c), ("deploy staging", 0));
    press(&mut c, Key::ctrl('r'));
    assert_eq!(state(&c), ("deploy prod", 0));
    press(&mut c, Key::ctrl('r'));
    assert_eq!(
        c.search_status(),
        Some(SearchStatus {
            query: "dep",
            failing: true
        })
    );
    assert_eq!(press(&mut c, key(KeyCode::Escape)), Outcome::None);
    assert_eq!(state(&c), ("draft", 4));
    assert_eq!(c.search_status(), None);
}

#[test]
fn ctrl_g_also_cancels_a_search() {
    let mut c = with_history(&["deploy"]);
    type_str(&mut c, "draft");
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "de");
    assert_eq!(press(&mut c, Key::ctrl('g')), Outcome::None);
    assert_eq!(state(&c), ("draft", 5));
}

#[test]
fn enter_keeps_the_match_without_submitting_and_undo_returns_the_draft() {
    let mut c = with_history(&["deploy prod"]);
    type_str(&mut c, "draft");
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "prod");
    assert_eq!(press(&mut c, key(KeyCode::Enter)), Outcome::None);
    assert_eq!(state(&c), ("deploy prod", 7));
    assert_eq!(c.search_status(), None);
    assert_eq!(
        press(&mut c, key(KeyCode::Enter)),
        Outcome::Submit("deploy prod".into())
    );
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "draft");
}

#[test]
fn another_key_keeps_the_match_and_then_acts() {
    let mut c = with_history(&["deploy prod"]);
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "prod");
    press(&mut c, Key::ctrl('e'));
    assert_eq!(state(&c), ("deploy prod", 11));
    assert_eq!(c.search_status(), None);
}

#[test]
fn ctrl_c_in_a_search_restores_the_draft_then_clears_it() {
    let mut c = with_history(&["deploy prod"]);
    type_str(&mut c, "draft");
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "prod");
    assert_eq!(press(&mut c, Key::ctrl('c')), Outcome::None);
    assert_eq!(c.text(), "");
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "draft", "the draft, not the match, was cleared");

    let mut c = with_history(&["deploy prod"]);
    type_str(&mut c, "draft");
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "prod");
    assert_eq!(c.handle(Key::ctrl('c'), &busy()), Outcome::Interrupt);
    assert_eq!(c.text(), "draft");
}

// Row 22: Ctrl+X Ctrl+E.

#[test]
fn ctrl_x_ctrl_e_asks_for_the_editor_and_its_result_is_one_undo_step() {
    let mut c = at("draft", 5);
    assert_eq!(press(&mut c, Key::ctrl('x')), Outcome::None);
    assert_eq!(press(&mut c, Key::ctrl('e')), Outcome::OpenEditor);
    assert_eq!(state(&c), ("draft", 5));
    c.set_text("edited\r\nin vim");
    assert_eq!(state(&c), ("edited\nin vim", 13));
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "draft");
}

// Row 23: Ctrl+D.

#[test]
fn ctrl_d_exits_only_on_an_empty_buffer() {
    let mut c = at("abc", 1);
    assert_eq!(press(&mut c, Key::ctrl('d')), Outcome::None);
    assert_eq!(state(&c), ("ac", 1), "it deletes forward instead");
    let mut c = at(" ", 0);
    assert_eq!(press(&mut c, Key::ctrl('d')), Outcome::None);
    assert_eq!(press(&mut c, Key::ctrl('d')), Outcome::Exit);
}

// Row 24: Ctrl+L.

#[test]
fn ctrl_l_asks_for_a_redraw() {
    let mut c = at("x", 1);
    assert_eq!(press(&mut c, Key::ctrl('l')), Outcome::Redraw);
    assert_eq!(state(&c), ("x", 1));
}

// Inherited: the history ghost.

#[test]
fn right_accepts_the_suggestion_only_at_the_end_of_the_buffer() {
    let mut c = with_history(&["git status --short"]);
    type_str(&mut c, "git st");
    assert_eq!(c.suggestion(), Some("atus --short"));
    press(&mut c, key(KeyCode::Left));
    assert_eq!(
        c.suggestion(),
        None,
        "no ghost unless the caret is at the end"
    );
    press(&mut c, key(KeyCode::Right));
    assert_eq!(state(&c), ("git st", 6), "Right in the middle only moves");
    press(&mut c, key(KeyCode::Right));
    assert_eq!(state(&c), ("git status --short", 18));
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "git st", "accepting is one undo step");
}

#[test]
fn end_accepts_the_suggestion_at_the_end_and_moves_otherwise() {
    let mut c = with_history(&["deploy prod"]);
    type_str(&mut c, "dep");
    press(&mut c, key(KeyCode::Home));
    press(&mut c, key(KeyCode::End));
    assert_eq!(state(&c), ("dep", 3), "End from the start only moves");
    press(&mut c, key(KeyCode::End));
    assert_eq!(state(&c), ("deploy prod", 11));
}

#[test]
fn a_context_without_suggestions_neither_shows_nor_accepts_one() {
    let secret = Context {
        suggest: false,
        ..Context::default()
    };
    let mut c = with_history(&["sk-live-123456"]);
    for ch in "sk".chars() {
        c.handle(Key::char(ch), &secret);
    }
    assert_eq!(c.layout_request(&secret).ghost, None);
    assert_eq!(c.layout_request(&idle()).ghost, Some("-live-123456"));
    c.handle(key(KeyCode::Right), &secret);
    c.handle(key(KeyCode::End), &secret);
    assert_eq!(state(&c), ("sk", 2));
}

// Inherited: Tab completes `@path`, now with a menu (D28).

#[test]
fn tab_asks_for_candidates_and_one_candidate_is_taken_at_once() {
    let mut c = at("read @sr please", 8);
    assert_eq!(
        press(&mut c, key(KeyCode::Tab)),
        Outcome::Complete(CompletionRequest {
            prefix: "sr".into()
        })
    );
    assert!(c.show_completions("sr", vec!["src/main.rs".into()]));
    assert_eq!(state(&c), ("read @src/main.rs please", 17));
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "read @sr please");
}

#[test]
fn several_candidates_open_a_menu_that_tab_moves_and_enter_accepts() {
    let mut c = at("see @s", 6);
    press(&mut c, key(KeyCode::Tab));
    assert!(c.show_completions(
        "s",
        vec!["src/".into(), "setup.py".into(), "my file".into()]
    ));
    let menu = c.completion_menu().unwrap();
    assert_eq!(
        menu.candidates(),
        ["src/", "setup.py", r#""my file""#],
        "white space is written quoted"
    );
    assert_eq!(press(&mut c, key(KeyCode::Tab)), Outcome::None);
    assert_eq!(c.completion_menu().unwrap().selected(), 1);
    press(&mut c, key(KeyCode::Down));
    press(&mut c, key(KeyCode::BackTab));
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.completion_menu().unwrap().selected(), 0);
    press(&mut c, key(KeyCode::Down));
    assert_eq!(
        press(&mut c, key(KeyCode::Enter)),
        Outcome::None,
        "Enter accepts, not submits"
    );
    assert_eq!(state(&c), ("see @setup.py", 13));
    assert_eq!(c.completion_menu(), None);
}

#[test]
fn the_same_listing_again_keeps_the_menu_where_it_was_moved() {
    // Tab twice before the first answer: two answers for one token.
    let mut c = at("see @s", 6);
    press(&mut c, key(KeyCode::Tab));
    let listing = || vec!["src/".into(), "setup.py".into(), "scripts/".into()];
    assert!(c.show_completions("s", listing()));
    press(&mut c, key(KeyCode::Tab));
    assert!(!c.show_completions("s", listing()), "nothing changed");
    assert_eq!(c.completion_menu().unwrap().selected(), 1);
    // A listing that changed opens afresh.
    assert!(c.show_completions("s", vec!["src/".into(), "sbin/".into()]));
    assert_eq!(c.completion_menu().unwrap().selected(), 0);
}

#[test]
fn a_line_that_is_one_token_so_far_asks_for_its_paths() {
    // D123: Tab on `@no` at the start of a line completes it; with text
    // after it, a leading token is a mention and Tab asks nothing.
    for (text, prefix) in [("@no", "no"), (r#"@"my no"#, "my no")] {
        let mut c = at(text, text.len());
        assert_eq!(
            press(&mut c, key(KeyCode::Tab)),
            Outcome::Complete(CompletionRequest {
                prefix: prefix.into()
            }),
            "{text:?}"
        );
    }
    let mut c = at("@no hi", 3);
    assert_eq!(press(&mut c, key(KeyCode::Tab)), Outcome::None);
}

#[test]
fn a_quoted_token_takes_a_quoted_candidate_and_a_directory_keeps_it_open() {
    let mut c = at(r#"see @"my d"#, 10);
    assert_eq!(
        press(&mut c, key(KeyCode::Tab)),
        Outcome::Complete(CompletionRequest {
            prefix: "my d".into()
        })
    );
    assert!(c.show_completions("my d", vec!["my dir/".into()]));
    assert_eq!(state(&c), (r#"see @"my dir/"#, 13));
    assert_eq!(
        press(&mut c, key(KeyCode::Tab)),
        Outcome::Complete(CompletionRequest {
            prefix: "my dir/".into()
        })
    );
    assert!(c.show_completions("my dir/", vec!["my dir/a b.pdf".into()]));
    assert_eq!(state(&c), (r#"see @"my dir/a b.pdf""#, 21));
}

#[test]
fn escape_closes_the_menu_and_typing_closes_it_and_types() {
    let mut c = at("see @s", 6);
    c.show_completions("s", vec!["a".into(), "b".into()]);
    assert_eq!(press(&mut c, key(KeyCode::Escape)), Outcome::None);
    assert_eq!(c.completion_menu(), None);
    assert_eq!(state(&c), ("see @s", 6));

    c.show_completions("s", vec!["a".into(), "b".into()]);
    press(&mut c, Key::char('x'));
    assert_eq!(c.completion_menu(), None);
    assert_eq!(state(&c), ("see @sx", 7));
}

#[test]
fn stale_candidates_are_ignored_and_tab_off_a_token_does_nothing() {
    let mut c = at("see @s", 6);
    press(&mut c, Key::char('r'));
    assert!(!c.show_completions("s", vec!["src".into(), "sbin".into()]));
    assert_eq!(c.completion_menu(), None);
    let mut c = at("plain words", 11);
    assert_eq!(press(&mut c, key(KeyCode::Tab)), Outcome::None);
    assert_eq!(state(&c), ("plain words", 11));
}

// Inherited emacs editing.

#[test]
fn home_and_ctrl_a_go_to_the_start_of_the_current_line() {
    let mut c = at("one\ntwo", 6);
    press(&mut c, key(KeyCode::Home));
    assert_eq!(c.caret(), 4);
    let mut c = at("one\ntwo", 6);
    press(&mut c, Key::ctrl('a'));
    assert_eq!(c.caret(), 4);
}

#[test]
fn end_and_ctrl_e_go_to_the_end_of_the_current_line() {
    let mut c = at("one\ntwo", 1);
    press(&mut c, key(KeyCode::End));
    assert_eq!(c.caret(), 3);
    let mut c = at("one\ntwo", 1);
    press(&mut c, Key::ctrl('e'));
    assert_eq!(c.caret(), 3);
}

#[test]
fn ctrl_home_and_ctrl_end_go_to_the_ends_of_the_buffer() {
    let mut c = at("one\ntwo", 5);
    press(&mut c, Key::new(KeyCode::Home, Modifiers::CTRL));
    assert_eq!(c.caret(), 0);
    press(&mut c, Key::new(KeyCode::End, Modifiers::CTRL));
    assert_eq!(c.caret(), 7);
}

#[test]
fn left_right_and_ctrl_b_ctrl_f_move_one_grapheme() {
    let text = "a日e\u{301}";
    let mut c = at(text, 0);
    press(&mut c, key(KeyCode::Right));
    press(&mut c, Key::ctrl('f'));
    assert_eq!(c.caret(), 4);
    press(&mut c, key(KeyCode::Right));
    assert_eq!(c.caret(), 7, "the accent goes with its letter");
    press(&mut c, Key::ctrl('b'));
    press(&mut c, key(KeyCode::Left));
    assert_eq!(c.caret(), 1);
}

#[test]
fn alt_b_alt_f_and_ctrl_arrows_move_by_word() {
    let mut c = at("say foo.bar now", 15);
    press(&mut c, Key::alt('b'));
    assert_eq!(c.caret(), 12);
    press(&mut c, Key::new(KeyCode::Left, Modifiers::CTRL));
    assert_eq!(c.caret(), 8);
    press(&mut c, Key::alt('f'));
    assert_eq!(c.caret(), 11);
    press(&mut c, Key::new(KeyCode::Right, Modifiers::CTRL));
    assert_eq!(c.caret(), 15);
}

#[test]
fn backspace_delete_and_ctrl_h_remove_whole_graphemes() {
    let family = "👨\u{200D}👩\u{200D}👧";
    let mut c = at(&format!("a{family}b"), 1 + family.len());
    press(&mut c, key(KeyCode::Backspace));
    assert_eq!(state(&c), ("ab", 1));
    press(&mut c, key(KeyCode::Delete));
    assert_eq!(state(&c), ("a", 1));
    press(&mut c, Key::ctrl('h'));
    assert_eq!(state(&c), ("", 0));
}

#[test]
fn ctrl_k_kills_to_the_line_end_and_joins_lines_at_the_end() {
    let mut c = at("one two\nthree", 3);
    press(&mut c, Key::ctrl('k'));
    assert_eq!(state(&c), ("one\nthree", 3));
    press(&mut c, Key::ctrl('k'));
    assert_eq!(state(&c), ("onethree", 3));
    press(&mut c, Key::ctrl('y'));
    assert_eq!(
        state(&c),
        ("one two\nthree", 8),
        "consecutive kills yank back as one"
    );
}

#[test]
fn ctrl_u_kills_to_the_line_start_and_joins_lines_at_the_start() {
    let mut c = at("one\ntwo three", 8);
    press(&mut c, Key::ctrl('u'));
    assert_eq!(state(&c), ("one\nthree", 4));
    press(&mut c, Key::ctrl('u'));
    assert_eq!(state(&c), ("onethree", 3));
    press(&mut c, Key::ctrl('y'));
    assert_eq!(state(&c), ("one\ntwo three", 8));
}

#[test]
fn ctrl_w_kills_a_whitespace_delimited_word() {
    let mut c = at("open foo.bar ", 13);
    press(&mut c, Key::ctrl('w'));
    assert_eq!(state(&c), ("open ", 5));
}

#[test]
fn alt_backspace_kills_a_small_word() {
    let mut c = at("open foo.bar", 12);
    press(&mut c, Key::new(KeyCode::Backspace, Modifiers::ALT));
    assert_eq!(state(&c), ("open foo.", 9));
}

#[test]
fn alt_d_kills_the_next_word() {
    let mut c = at("open foo.bar", 4);
    press(&mut c, Key::alt('d'));
    assert_eq!(state(&c), ("open.bar", 4));
    press(&mut c, key(KeyCode::End));
    press(&mut c, Key::ctrl('y'));
    assert_eq!(c.text(), "open.bar foo");
}

#[test]
fn ctrl_y_yanks_and_alt_y_cycles_older_kills_in_one_undo_step() {
    let mut c = at("alpha beta", 10);
    press(&mut c, Key::ctrl('w'));
    press(&mut c, key(KeyCode::Left));
    press(&mut c, Key::ctrl('w'));
    assert_eq!(c.text(), " ");
    press(&mut c, Key::ctrl('y'));
    assert_eq!(c.text(), "alpha ");
    press(&mut c, Key::alt('y'));
    assert_eq!(state(&c), ("beta ", 4));
    press(&mut c, Key::alt('y'));
    assert_eq!(c.text(), "alpha ", "the ring wraps");
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), " ", "one undo removes the yank");
    press(&mut c, Key::alt('y'));
    assert_eq!(c.text(), " ", "yank-pop needs a yank right before it");
}

/// Presses `key` with the caret at the `|` of `before` and expects `after`,
/// its `|` the caret; then that one undo takes the change back.
fn edits(key: &Key, before: &str, after: &str) {
    let marked = |text: &str| (text.replacen('|', "", 1), text.find('|').unwrap());
    let (from, caret) = marked(before);
    let (to, end) = marked(after);
    let mut c = at(&from, caret);
    assert_eq!(press(&mut c, key.clone()), Outcome::None);
    assert_eq!(state(&c), (to.as_str(), end), "{key:?} on {before:?}");
    // Where the caret is with every step undone: a change that changed
    // nothing left no step to undo.
    let undone = if to == from { end } else { caret };
    for _ in 0..2 {
        press(&mut c, Key::ctrl('z'));
        assert_eq!(state(&c), (from.as_str(), undone), "undo of {before:?}");
    }
}

#[test]
fn ctrl_t_swaps_the_graphemes_around_the_caret() {
    let key = Key::ctrl('t');
    edits(&key, "te|h", "the|");
    edits(&key, "a|bc", "ba|c");
    // At the end of a line, the last two of it.
    edits(&key, "teh|", "the|");
    edits(&key, "teh|\nnext", "the|\nnext");
    // Nothing to swap at the start, or in one character.
    edits(&key, "|abc", "|abc");
    edits(&key, "|", "|");
    edits(&key, "a|", "a|");
    // Whole clusters: e with its accent, a family of three.
    edits(
        &key,
        "e\u{301}|👨\u{200D}👩\u{200D}👧!",
        "👨\u{200D}👩\u{200D}👧e\u{301}|!",
    );
    // Two alike: only the caret moves.
    edits(&key, "o|o", "oo|");
}

#[test]
fn alt_u_l_and_c_change_the_case_to_the_end_of_the_word() {
    let (upper, lower, capital) = (Key::alt('u'), Key::alt('l'), Key::alt('c'));
    edits(&upper, "run |make all", "run MAKE| all");
    edits(&lower, "|HELLO World", "hello| World");
    edits(&capital, "|hELLO world", "Hello| world");
    // From the caret on, not from the start of the word.
    edits(&upper, "ma|ke all", "maKE| all");
    edits(&capital, "ma|ke all", "maKe| all");
    // The spaces before the word are passed over, line feeds too.
    edits(&upper, "a|  \n b c", "a  \n B| c");
    // Punctuation is a word of its own, as for Alt+F.
    edits(&upper, "foo|.bar", "foo.|bar");
    edits(&capital, "|3RD FOO", "3rd| FOO");
    edits(&capital, "|foo_BAR", "Foo_Bar|");
    // Letters whose other case is longer, and ones that have none.
    edits(
        &upper,
        "|straße e\u{301}te\u{301}",
        "STRASSE| e\u{301}te\u{301}",
    );
    // One letter whose upper case is two: only the first is a capital.
    edits(&capital, "|ßABC", "Ssabc|");
    edits(&upper, "|日本 x", "日本| x");
    edits(&lower, "same|", "same|");
}

#[test]
fn the_kill_ring_survives_a_submit() {
    let mut c = at("keep this", 9);
    press(&mut c, Key::ctrl('u'));
    type_str(&mut c, "go");
    press(&mut c, key(KeyCode::Enter));
    c.finish_submit("go", true);
    press(&mut c, Key::ctrl('y'));
    assert_eq!(c.text(), "keep this");
}

#[test]
fn ctrl_z_undoes_a_word_at_a_time_and_ctrl_shift_z_redoes() {
    let mut c = Composer::default();
    type_str(&mut c, "hello world");
    press(&mut c, Key::ctrl('z'));
    assert_eq!(state(&c), ("hello ", 6));
    press(&mut c, Key::ctrl('Z'));
    assert_eq!(state(&c), ("hello world", 11));
    press(&mut c, Key::ctrl('_'));
    press(&mut c, Key::ctrl('_'));
    assert_eq!(c.text(), "");
    press(&mut c, Key::alt('z'));
    assert_eq!(c.text(), "hello ");
}

#[test]
fn control_and_bidi_characters_typed_as_keys_are_dropped() {
    let mut c = Composer::default();
    for ch in ['a', '\u{1b}', '\u{202E}', '\u{7}', 'b'] {
        assert_eq!(press(&mut c, Key::char(ch)), Outcome::None);
    }
    assert_eq!(state(&c), ("ab", 2));
}

#[test]
fn the_function_keys_leave_the_composer_alone() {
    let mut c = with_history(&["entry"]);
    c.load("abc");
    for n in 1..=12 {
        assert_eq!(press(&mut c, key(KeyCode::Function(n))), Outcome::None);
    }
    assert_eq!(state(&c), ("abc", 3));
}

// Expected behavior 25: bracketed paste.

#[test]
fn a_multi_line_paste_is_one_edit_and_never_submits() {
    let mut c = at("before ", 7);
    let outcome = press(&mut c, Key::Paste("line one\r\nline two\rthree\n".into()));
    assert_eq!(
        outcome,
        Outcome::None,
        "a trailing line feed does not submit"
    );
    assert_eq!(state(&c), ("before line one\nline two\nthree\n", 31));
    press(&mut c, Key::ctrl('z'));
    assert_eq!(
        state(&c),
        ("before ", 7),
        "one undo restores the pre-paste buffer"
    );
}

#[test]
fn a_paste_loses_whole_escape_sequences_and_keeps_its_tabs() {
    let mut c = Composer::default();
    press(
        &mut c,
        Key::Paste("a\tb\u{1b}[31mred\u{1b}[201~\u{0}\u{202E}x".into()),
    );
    assert_eq!(c.text(), "a\tbredx");
}

#[test]
fn a_paste_during_a_search_extends_the_query() {
    let mut c = with_history(&["deploy prod", "deploy staging"]);
    type_str(&mut c, "draft");
    press(&mut c, Key::ctrl('r'));
    assert_eq!(press(&mut c, Key::Paste("y pr\nx".into())), Outcome::None);
    assert_eq!(
        c.search_status(),
        Some(SearchStatus {
            query: "y prx",
            failing: true
        }),
        "the line feed is dropped from the query"
    );
    press(&mut c, key(KeyCode::Backspace));
    assert_eq!(state(&c), ("deploy prod", 5));
    press(&mut c, key(KeyCode::Escape));
    assert_eq!(c.text(), "draft");
}

// The layout request ties composer state to the layout.

#[test]
fn the_layout_request_carries_the_text_caret_width_and_ghost() {
    let mut c = with_history(&["hello world"]);
    type_str(&mut c, "hel");
    let ctx = Context {
        width: 20,
        ..Context::default()
    };
    let lay = layout(&c.layout_request(&ctx));
    assert_eq!(lay.rows[0].text(), "hello world");
    assert_eq!(lay.caret, (0, 3));
}

// The submit lifecycle: what happens between Submit and finish_submit.

#[test]
fn finish_submit_records_what_was_submitted_and_keeps_later_typing() {
    let mut c = Composer::default();
    type_str(&mut c, "hello");
    let Outcome::Submit(sent) = press(&mut c, key(KeyCode::Enter)) else {
        panic!("Enter did not submit");
    };
    // The app is still routing `sent` (reading an @file, posting).
    type_str(&mut c, " next");
    assert!(c.finish_submit(&sent, true));
    assert_eq!(
        state(&c),
        ("hello next", 10),
        "a buffer that moved on is left alone"
    );
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "hello", "history holds what was sent");
}

#[test]
fn finish_submit_during_a_search_records_the_submitted_text() {
    let mut c = with_history(&["deploy prod --token=abc"]);
    type_str(&mut c, "hello");
    press(&mut c, key(KeyCode::Enter));
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "dep");
    assert!(c.finish_submit("hello", true));
    assert_eq!(
        c.text(),
        "deploy prod --token=abc",
        "the search is left alone"
    );
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "hello", "the newest entry is the submitted text");
}

#[test]
fn finish_submit_ends_the_walk_that_recalled_the_submitted_entry() {
    let mut c = with_history(&["old"]);
    type_str(&mut c, "draft");
    press(&mut c, key(KeyCode::Up));
    assert_eq!(
        press(&mut c, key(KeyCode::Enter)),
        Outcome::Submit("old".into())
    );
    assert!(!c.finish_submit("old", true), "equal to the newest entry");
    assert!(!c.browsing_history());
    assert_eq!(
        press(&mut c, key(KeyCode::Down)),
        Outcome::RecallQueued,
        "Down does not bring the old draft back"
    );
    assert_eq!(c.text(), "");
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "", "the submitted text cannot be undone back");
}

// Three ways in: set_text (the editor), load (draft swaps), restore.

#[test]
fn the_editor_result_ends_a_walk_and_becomes_the_draft() {
    let mut c = with_history(&["old prompt"]);
    type_str(&mut c, "draft");
    press(&mut c, key(KeyCode::Up));
    press(&mut c, Key::ctrl('x'));
    assert_eq!(press(&mut c, Key::ctrl('e')), Outcome::OpenEditor);
    c.set_text("long text written in vim");
    assert!(!c.browsing_history());
    assert_eq!(press(&mut c, key(KeyCode::Down)), Outcome::RecallQueued);
    assert_eq!(c.text(), "long text written in vim");
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "old prompt");
    press(&mut c, key(KeyCode::Down));
    assert_eq!(
        c.text(),
        "long text written in vim",
        "walking back returns to it"
    );
}

#[test]
fn the_editor_result_over_a_history_entry_is_undone_back_to_the_draft() {
    let mut c = with_history(&["old prompt"]);
    type_str(&mut c, "draft");
    press(&mut c, key(KeyCode::Up));
    type_str(&mut c, "!");
    c.set_text("written in vim");
    let mut back = Vec::new();
    for _ in 0..3 {
        press(&mut c, Key::ctrl('z'));
        back.push(c.text().to_owned());
    }
    assert_eq!(
        back[..2],
        ["old prompt!", "draft"],
        "the entry as changed, then what was typed before the walk"
    );
}

#[test]
fn the_editor_result_ends_a_search() {
    let mut c = with_history(&["deploy"]);
    type_str(&mut c, "draft");
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "dep");
    c.set_text("edited");
    assert_eq!(c.search_status(), None);
    assert_eq!(press(&mut c, key(KeyCode::Escape)), Outcome::Escape);
    assert_eq!(c.text(), "edited");
    press(&mut c, Key::ctrl('z'));
    assert_eq!(
        c.text(),
        "draft",
        "undo returns to the draft, not the match"
    );
}

#[test]
fn load_swaps_the_draft_with_nothing_to_undo_and_ends_every_mode() {
    let mut c = with_history(&["see @src"]);
    type_str(&mut c, "chat draft");
    press(&mut c, key(KeyCode::Up));
    c.load("step value\r\n");
    assert_eq!(state(&c), ("step value\n", 11), "cleaned, caret at the end");
    assert!(!c.browsing_history());
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "step value\n", "nothing to undo");
    assert_eq!(press(&mut c, key(KeyCode::Down)), Outcome::RecallQueued);

    c.load("x @s");
    press(&mut c, key(KeyCode::Tab));
    c.show_completions("s", vec!["src/".into(), "scripts/".into()]);
    press(&mut c, Key::ctrl('r'));
    assert!(
        c.completion_menu().is_none(),
        "Ctrl+R closed the menu first"
    );
    c.load("");
    assert_eq!(c.search_status(), None);
    assert_eq!(state(&c), ("", 0));
}

#[test]
fn a_draft_put_aside_comes_back_with_its_caret_and_nothing_to_undo() {
    let mut c = with_history(&["entry"]);
    type_str(&mut c, "chat draft");
    for _ in 0..3 {
        press(&mut c, key(KeyCode::Left));
    }
    let draft = c.draft();
    c.load("step value");
    press(&mut c, key(KeyCode::Up));
    assert!(c.browsing_history());
    c.take_back(&draft);
    assert_eq!(state(&c), ("chat draft", 7));
    assert!(!c.browsing_history());
    press(&mut c, Key::ctrl('z'));
    assert_eq!(state(&c), ("chat draft", 7), "nothing to undo");
}

#[test]
fn a_draft_put_aside_is_what_was_typed_under_a_walk_and_a_search() {
    let walk = |keys: &[Key]| {
        let mut c = with_history(&["deploy prod", "old prompt"]);
        type_str(&mut c, "draft");
        press(&mut c, key(KeyCode::Left));
        for key in keys {
            press(&mut c, key.clone());
        }
        let draft = c.draft();
        c.load("step");
        c.take_back(&draft);
        (c.text().to_owned(), c.caret())
    };
    let up = key(KeyCode::Up);
    let typed = ("draft".to_owned(), 4);
    let search = [Key::ctrl('r'), Key::char('d'), Key::char('e')];
    assert_eq!(walk(std::slice::from_ref(&up)), typed);
    assert_eq!(walk(&search), typed);
    // A search begun on a history entry: both are over the draft.
    assert_eq!(
        walk(&[std::slice::from_ref(&up), &search[..]].concat()),
        typed
    );
    // An entry cleared or left as it was is nothing of the user's.
    assert_eq!(walk(&[up.clone(), Key::ctrl('u')]), typed);
    // One the user changed is: below the draft, or in its place when there
    // is none.
    assert_eq!(
        walk(&[up.clone(), Key::char('!')]).0,
        "draft\n---\nold prompt!"
    );
    let mut c = with_history(&["old prompt"]);
    press(&mut c, up);
    type_str(&mut c, "!");
    press(&mut c, key(KeyCode::Left));
    let draft = c.draft();
    c.load("step");
    c.take_back(&draft);
    assert_eq!(state(&c), ("old prompt!", 10));
}

#[test]
fn a_draft_made_of_text_is_cleaned_as_a_paste_is() {
    // The editor's result while a form has the composer goes this way.
    let mut c = Composer::default();
    c.take_back(&Draft::new("a\r\nb\u{1b}[31mc\u{7}"));
    assert_eq!(state(&c), ("a\nbc", 4));
}

#[test]
fn a_draft_put_aside_takes_typed_text_at_its_caret_and_messages_below() {
    let mut draft = at("ab", 1).draft();
    draft.insert("x\u{7}\r\n");
    let mut c = Composer::default();
    c.take_back(&draft);
    assert_eq!(state(&c), ("ax\nb", 3), "cleaned, the caret after it");

    assert_eq!(draft.restore(&["  ".to_owned()]), 0);
    assert_eq!(draft, c.draft(), "nothing to hand back changes nothing");
    assert_eq!(draft.restore(&[" one ".to_owned(), "two".to_owned()]), 2);
    c.take_back(&draft);
    assert_eq!(state(&c), ("ax\nb\n---\none\n---\ntwo", 20));

    let mut blank = Draft::new(" \n");
    assert!(blank.is_blank());
    blank.restore(&["one".to_owned()]);
    assert_eq!(blank, Draft::new("one"), "it replaces a blank draft");
    assert!(!blank.is_blank());
}

#[test]
fn restore_appends_to_the_draft_with_separators_and_is_one_undo_step() {
    let mut c = Composer::default();
    type_str(&mut c, "draft");
    let texts = [
        "  first \n".to_owned(),
        String::new(),
        " \n ".into(),
        "second".into(),
    ];
    assert_eq!(c.restore(&texts), 2, "blank texts are skipped");
    assert_eq!(
        state(&c),
        ("draft\n---\nfirst\n---\nsecond", 26),
        "trimmed, joined by --- lines, caret at the end"
    );
    press(&mut c, Key::ctrl('z'));
    assert_eq!(state(&c), ("draft", 5));
}

#[test]
fn restore_onto_a_blank_draft_replaces_it_and_nothing_to_restore_changes_nothing() {
    let mut c = at(" \n ", 1);
    assert_eq!(c.restore(&[" ".into()]), 0);
    assert_eq!(state(&c), (" \n ", 1));
    assert_eq!(c.restore(&["queued".into()]), 1);
    assert_eq!(state(&c), ("queued", 6));
}

#[test]
fn restore_mid_walk_joins_the_real_draft_and_ends_the_walk() {
    let mut c = with_history(&["old prompt"]);
    type_str(&mut c, "draft");
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.restore(&["queued message".into()]), 1);
    assert!(!c.browsing_history());
    assert_eq!(c.text(), "draft\n---\nqueued message");
    assert_eq!(press(&mut c, key(KeyCode::Down)), Outcome::RecallQueued);
    assert_eq!(c.text(), "draft\n---\nqueued message");
}

#[test]
fn restore_keeps_a_history_entry_the_user_changed() {
    let mut c = with_history(&["old prompt"]);
    type_str(&mut c, "draft");
    press(&mut c, key(KeyCode::Up));
    type_str(&mut c, "!");
    c.restore(&["queued".into()]);
    assert_eq!(c.text(), "draft\n---\nold prompt!\n---\nqueued");
}

#[test]
fn restore_during_a_search_joins_the_draft_the_search_set_aside() {
    let mut c = with_history(&["deploy prod"]);
    type_str(&mut c, "draft");
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "dep");
    assert_eq!(c.restore(&["queued".into()]), 1);
    assert_eq!(c.search_status(), None);
    assert_eq!(c.text(), "draft\n---\nqueued");
}

// Secret fields: Context::secret.

fn secret() -> Context {
    Context {
        secret: true,
        ..Context::default()
    }
}

#[test]
fn a_secret_step_leaves_nothing_to_undo_once_the_next_draft_loads() {
    let mut c = Composer::default();
    type_str(&mut c, "chat draft");
    c.load("");
    c.handle(Key::Paste("sk-ant-api03-REALKEY".into()), &secret());
    c.load("next step");
    press(&mut c, Key::ctrl('z'));
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "next step");
}

#[test]
fn a_kill_in_a_secret_field_stays_out_of_the_kill_ring() {
    let mut c = at("public words", 12);
    press(&mut c, Key::ctrl('u'));
    c.load("");
    let ctx = secret();
    c.handle(Key::Paste("sk-ant-api03-REALKEY".into()), &ctx);
    c.handle(Key::ctrl('u'), &ctx);
    assert_eq!(c.text(), "", "the kill still removes the text");
    c.handle(Key::Paste("sk-other".into()), &ctx);
    c.handle(Key::ctrl('w'), &ctx);
    c.handle(Key::ctrl('y'), &ctx);
    assert_eq!(
        c.text(),
        "public words",
        "the ring holds only the older kill"
    );
    c.handle(Key::alt('y'), &ctx);
    assert_eq!(c.text(), "public words");
    c.load("");
    press(&mut c, Key::ctrl('y'));
    assert_eq!(c.text(), "public words");
}

#[test]
fn a_secret_field_neither_walks_searches_nor_suggests() {
    let mut c = with_history(&["sk-live-OLDKEY"]);
    let ctx = secret();
    c.handle(Key::Paste("sk".into()), &ctx);
    assert_eq!(c.layout_request(&ctx).ghost, None);
    assert!(c.layout_request(&ctx).mask);
    assert_eq!(c.handle(key(KeyCode::Right), &ctx), Outcome::None);
    assert_eq!(c.handle(key(KeyCode::End), &ctx), Outcome::None);
    assert_eq!(state(&c), ("sk", 2), "the ghost is not accepted either");
    assert_eq!(c.handle(key(KeyCode::Up), &ctx), Outcome::None);
    assert!(!c.browsing_history());
    assert_eq!(c.handle(key(KeyCode::Down), &ctx), Outcome::None);
    c.handle(Key::ctrl('r'), &ctx);
    assert_eq!(c.search_status(), None);
    c.handle(Key::char('o'), &ctx);
    assert_eq!(c.text(), "sko");
}

#[test]
fn up_in_a_secret_field_moves_one_row_of_the_masked_screen() {
    // Nine tabs and four letters: masked, 9 bullets then `abcd`, two rows
    // at width 8. Unmasked, the tabs alone would fill five rows.
    let ctx = Context {
        width: 8,
        ..secret()
    };
    let mut c = with_history(&["old"]);
    c.load("\t\t\t\t\t\t\t\t\tabcd");
    let before = layout(&LayoutRequest {
        max_rows: 99,
        ..c.layout_request(&ctx)
    });
    assert_eq!(before.total_rows, 2);
    assert_eq!(before.caret, (1, 6));
    c.handle(key(KeyCode::Up), &ctx);
    let after = layout(&LayoutRequest {
        max_rows: 99,
        ..c.layout_request(&ctx)
    });
    assert_eq!(after.caret, (0, 6), "one screen row up, same column");
    assert_eq!(c.caret(), 6, "six bullets: the sixth tab");
    c.handle(key(KeyCode::Down), &ctx);
    assert_eq!(c.caret(), c.text().len());
}

// Typed and pasted text keeps what writing systems need.

#[test]
fn zwnj_and_direction_marks_typed_or_pasted_are_kept() {
    let persian = "\u{645}\u{6CC}\u{200C}\u{62E}\u{648}\u{627}\u{647}\u{645}";
    let mut c = Composer::default();
    type_str(&mut c, persian);
    assert_eq!(c.text(), persian);
    c.load("");
    type_str(&mut c, "a\u{200E}b\u{200F}");
    press(&mut c, Key::Paste("\u{200C}c".into()));
    assert_eq!(c.text(), "a\u{200E}b\u{200F}\u{200C}c");
}

#[test]
fn a_typed_line_separator_is_a_newline() {
    let mut c = Composer::default();
    type_str(&mut c, "a\u{2028}b\u{2029}c");
    assert_eq!(state(&c), ("a\nb\nc", 5));
    press(&mut c, Key::Paste("\u{2028}d".into()));
    assert_eq!(c.text(), "a\nb\nc\nd");
}

// The app intercepts on actions; the chord prefix ends with any key.

#[test]
fn a_key_the_app_maps_and_intercepts_still_ends_the_chord() {
    let mut c = at("abc", 0);
    assert_eq!(press(&mut c, Key::ctrl('x')), Outcome::None);
    assert_eq!(
        c.map(key(KeyCode::Tab)),
        Action::Complete,
        "the app takes Tab"
    );
    assert_eq!(press(&mut c, Key::ctrl('e')), Outcome::None);
    assert_eq!(state(&c), ("abc", 3), "Ctrl+E is End again");
}

#[test]
fn clear_chord_forgets_a_pending_ctrl_x() {
    let mut c = at("abc", 0);
    press(&mut c, Key::ctrl('x'));
    c.clear_chord();
    assert_eq!(press(&mut c, Key::ctrl('e')), Outcome::None);
    assert_eq!(state(&c), ("abc", 3));
    press(&mut c, Key::ctrl('x'));
    assert_eq!(press(&mut c, Key::ctrl('e')), Outcome::OpenEditor);
}

#[test]
fn map_names_panel_keys_in_every_spelling() {
    let mut c = Composer::default();
    assert_eq!(c.map(key(KeyCode::Up)), Action::Up);
    assert_eq!(c.map(Key::ctrl('p')), Action::Up);
    assert_eq!(c.map(Key::ctrl('n')), Action::Down);
    assert_eq!(c.map(Key::ctrl('m')), Action::Enter);
    assert_eq!(c.map(key(KeyCode::BackTab)), Action::CompletePrev);
    assert_eq!(c.text(), "", "mapping applies nothing");
}

// Modes that must not leak into each other.

#[test]
fn ctrl_c_with_the_menu_open_closes_it_and_clears() {
    let mut c = at("see @s", 6);
    press(&mut c, key(KeyCode::Tab));
    assert!(c.show_completions("s", vec!["src/".into(), "scripts/".into()]));
    assert_eq!(press(&mut c, Key::ctrl('c')), Outcome::None);
    assert!(c.completion_menu().is_none());
    assert_eq!(c.text(), "");
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), "see @s");
}

#[test]
fn completions_are_refused_while_a_search_runs() {
    let mut c = with_history(&["see @sr"]);
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "sr");
    let target = completion::target(c.text(), c.caret()).expect("the match is an @ token");
    assert!(!c.show_completions(&target.prefix, vec!["src/".into()]));
    assert_eq!(c.text(), "see @sr");
    assert!(c.search_status().is_some());
}

#[test]
fn no_ghost_while_walking_history() {
    let mut c = with_history(&["hello world", "hel"]);
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), "hel");
    assert_eq!(c.suggestion(), None);
    assert_eq!(press(&mut c, key(KeyCode::Right)), Outcome::None);
    assert_eq!(c.text(), "hel", "Right at the end accepts nothing");
}

#[test]
fn extending_the_query_keeps_the_current_match_when_it_still_matches() {
    let mut c = with_history(&["abc", "zz abd", "ab"]);
    press(&mut c, Key::ctrl('r'));
    type_str(&mut c, "a");
    assert_eq!(c.text(), "ab");
    press(&mut c, Key::ctrl('r'));
    assert_eq!(c.text(), "zz abd");
    type_str(&mut c, "b");
    assert_eq!(
        c.text(),
        "zz abd",
        "the search does not restart at the newest"
    );
}

#[test]
fn the_goal_column_resets_when_up_reaches_history() {
    let mut c = with_history(&["abcdefgh\nxyz"]);
    c.load("a\nb");
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.caret(), 1);
    press(&mut c, key(KeyCode::Up));
    assert_eq!(state(&c), ("abcdefgh\nxyz", 12));
    press(&mut c, key(KeyCode::Up));
    assert_eq!(
        c.caret(),
        3,
        "the column comes from the entry, not the draft"
    );
}

// Checked and correct in review; kept as regressions.

#[test]
fn a_regional_indicator_typed_inside_flags_keeps_the_caret_on_a_boundary() {
    let flags = "\u{1F1E6}\u{1F1E8}\u{1F1E6}\u{1F1E8}";
    let mut c = at(flags, 8);
    press(&mut c, Key::char('\u{1F1E6}'));
    assert!(buffer::is_boundary(c.text(), c.caret()));
    press(&mut c, Key::ctrl('z'));
    assert_eq!(state(&c), (flags, 8));
}

#[test]
fn the_backslash_rule_skips_line_feeds_after_the_backslash_as_python_does() {
    let mut c = at("a\\\n\n", 4);
    assert_eq!(press(&mut c, key(KeyCode::Enter)), Outcome::None);
    assert_eq!(state(&c), ("a\n", 2));
}

// Large pastes (D29): one element, drawn as a label, sent in full.

/// Text over the character threshold, on one line.
fn long_text(fill: char) -> String {
    std::iter::repeat_n(fill, PASTE_MAX_CHARS + 1).collect()
}

/// The label of paste `number` holding `text`.
fn label(text: &str, number: usize) -> String {
    let lines = text.lines().count();
    format!(
        "[pasted text #{number}: {} chars, {lines} line{}]",
        crate::text::grouped(i64::try_from(text.chars().count()).unwrap()),
        if lines == 1 { "" } else { "s" }
    )
}

/// What the composer draws: its text with each paste as a label.
fn shown(c: &Composer) -> String {
    c.layout_request(&idle()).text.to_owned()
}

fn paste(c: &mut Composer, text: &str) {
    assert_eq!(press(c, Key::Paste(text.to_owned())), Outcome::None);
}

#[test]
fn a_large_paste_is_drawn_as_its_label_and_submitted_in_full() {
    let pasted = long_text('x');
    let mut c = at("say ", 4);
    paste(&mut c, &pasted);
    type_str(&mut c, " ok");
    assert_eq!(shown(&c), format!("say {} ok", label(&pasted, 1)));
    assert_eq!(label(&pasted, 1), "[pasted text #1: 1,001 chars, 1 line]");
    let full = format!("say {pasted} ok");
    assert_eq!(state(&c), (full.as_str(), full.len()));
    let ctx = Context {
        width: 30,
        ..idle()
    };
    let lay = layout(&LayoutRequest {
        max_rows: 99,
        ..c.layout_request(&ctx)
    });
    let rows: Vec<String> = lay.rows.iter().map(crate::row::Row::text).collect();
    assert_eq!(
        rows.concat(),
        format!("say {} ok", label(&pasted, 1)),
        "the label wraps like text"
    );
    assert!(lay.rows.iter().all(|row| row.width() <= 30));
    assert_eq!(press(&mut c, key(KeyCode::Enter)), Outcome::Submit(full));
}

#[test]
fn a_paste_is_large_past_a_thousand_characters_or_ten_lines() {
    let mut c = Composer::default();
    let chars = "y".repeat(PASTE_MAX_CHARS);
    paste(&mut c, &chars);
    assert_eq!(shown(&c), chars, "a thousand characters stay text");
    c.load("");
    paste(&mut c, &format!("{chars}y"));
    assert_eq!(shown(&c), label(&format!("{chars}y"), 1));
    c.load("");
    let ten = "line\n".repeat(PASTE_MAX_LINES);
    paste(&mut c, &ten);
    assert_eq!(shown(&c), ten, "ten lines stay text");
    c.load("");
    let eleven = format!("{ten}more");
    paste(&mut c, &eleven);
    assert_eq!(shown(&c), label(&eleven, 1));
    assert_eq!(label(&eleven, 1), "[pasted text #1: 54 chars, 11 lines]");
    // Counted after cleaning: escape sequences do not make a paste large.
    c.load("");
    let colored = format!("\u{1b}[31m{}\u{1b}[0m", "z".repeat(990));
    paste(&mut c, &colored);
    assert_eq!(shown(&c), "z".repeat(990));
}

#[test]
fn a_paste_is_one_unit_for_the_caret_backspace_and_delete() {
    let pasted = long_text('p');
    let mut c = at("ab", 1);
    paste(&mut c, &pasted);
    let after = 1 + pasted.len();
    assert_eq!(c.caret(), after);
    press(&mut c, key(KeyCode::Left));
    assert_eq!(c.caret(), 1, "one Left crosses the whole paste");
    press(&mut c, key(KeyCode::Right));
    assert_eq!(c.caret(), after, "one Right crosses it back");
    press(&mut c, key(KeyCode::Backspace));
    assert_eq!(state(&c), ("ab", 1), "one Backspace removes it");
    press(&mut c, Key::ctrl('z'));
    assert_eq!(state(&c), (format!("a{pasted}b").as_str(), after));
    press(&mut c, key(KeyCode::Left));
    press(&mut c, key(KeyCode::Delete));
    assert_eq!(state(&c), ("ab", 1), "one Delete removes it");
}

#[test]
fn word_motions_and_kills_take_a_paste_as_a_word_of_its_own() {
    let pasted = long_text('w');
    let mut c = at("foo", 3);
    paste(&mut c, &pasted);
    type_str(&mut c, "bar");
    let full = format!("foo{pasted}bar");
    let (before, after) = (3, 3 + pasted.len());
    press(&mut c, Key::alt('b'));
    assert_eq!(c.caret(), after, "the word after it stops at it");
    press(&mut c, Key::alt('b'));
    assert_eq!(c.caret(), before);
    press(&mut c, Key::alt('b'));
    assert_eq!(c.caret(), 0);
    press(&mut c, Key::alt('f'));
    assert_eq!(c.caret(), before);
    press(&mut c, Key::alt('f'));
    assert_eq!(c.caret(), after);
    // Ctrl+W kills up to the paste, then the paste alone, into one entry
    // that a yank puts back with the paste whole.
    press(&mut c, Key::ctrl('e'));
    press(&mut c, Key::ctrl('w'));
    assert_eq!(c.text(), format!("foo{pasted}"));
    press(&mut c, Key::ctrl('w'));
    assert_eq!(state(&c), ("foo", 3));
    press(&mut c, Key::ctrl('y'));
    assert_eq!(state(&c), (full.as_str(), full.len()));
    assert_eq!(shown(&c), format!("foo{}bar", label(&pasted, 1)));
    // Ctrl+K from before it takes it and the rest of the line.
    press(&mut c, Key::ctrl('a'));
    press(&mut c, Key::alt('f'));
    press(&mut c, Key::ctrl('k'));
    assert_eq!(state(&c), ("foo", 3));
    // Two side by side are two words.
    c.load("");
    paste(&mut c, &pasted);
    paste(&mut c, &pasted);
    press(&mut c, Key::alt('b'));
    assert_eq!(c.caret(), pasted.len());
    press(&mut c, Key::ctrl('w'));
    assert_eq!(state(&c), (pasted.as_str(), 0), "the first one went");
}

#[test]
fn swapping_moves_a_paste_whole_and_changing_case_leaves_it_as_it_is() {
    let pasted = long_text('w');
    let second = long_text('v');
    let mut c = at("a", 1);
    paste(&mut c, &pasted);
    press(&mut c, Key::ctrl('t'));
    assert_eq!(c.text(), format!("{pasted}a"));
    assert_eq!(shown(&c), format!("{}a", label(&pasted, 1)));
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), format!("a{pasted}"));
    assert_eq!(shown(&c), format!("a{}", label(&pasted, 1)));

    // Two side by side change places, each with its own label.
    press(&mut c, key(KeyCode::End));
    paste(&mut c, &second);
    press(&mut c, Key::ctrl('t'));
    assert_eq!(c.text(), format!("a{second}{pasted}"));
    assert_eq!(
        shown(&c),
        format!("a{}{}", label(&second, 2), label(&pasted, 1))
    );

    press(&mut c, Key::ctrl('a'));
    for case in ['u', 'u', 'c'] {
        press(&mut c, Key::alt(case));
    }
    let full = format!("A{second}{pasted}");
    assert_eq!(state(&c), (full.as_str(), full.len()));
}

#[test]
fn undo_and_redo_take_a_paste_out_and_back_in_one_step() {
    let pasted = format!("{}\nend", "line\n".repeat(20));
    let mut c = Composer::default();
    type_str(&mut c, "hi ");
    paste(&mut c, &pasted);
    type_str(&mut c, "bye");
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), format!("hi {pasted}"));
    press(&mut c, Key::ctrl('z'));
    assert_eq!(state(&c), ("hi ", 3), "one undo removes the paste");
    press(&mut c, Key::alt('z'));
    let full = format!("hi {pasted}");
    assert_eq!(
        state(&c),
        (full.as_str(), full.len()),
        "one redo puts it back"
    );
    assert_eq!(shown(&c), format!("hi {}", label(&pasted, 1)));
}

#[test]
fn several_pastes_keep_their_own_numbers_and_text() {
    let (one, two, three) = (long_text('1'), long_text('2'), long_text('3'));
    let mut c = Composer::default();
    paste(&mut c, &one);
    type_str(&mut c, " and ");
    paste(&mut c, &two);
    assert_eq!(
        shown(&c),
        format!("{} and {}", label(&one, 1), label(&two, 2))
    );
    assert_eq!(c.text(), format!("{one} and {two}"));
    // Removing the first does not renumber the second, and a new paste
    // never takes a number still shown.
    press(&mut c, Key::ctrl('a'));
    press(&mut c, key(KeyCode::Delete));
    paste(&mut c, &three);
    assert_eq!(
        shown(&c),
        format!("{} and {}", label(&three, 3), label(&two, 2))
    );
    assert_eq!(c.text(), format!("{three} and {two}"));
    // An empty draft starts again at #1.
    c.load("");
    paste(&mut c, &one);
    assert_eq!(shown(&c), label(&one, 1));
}

#[test]
fn a_yanked_paste_is_numbered_for_the_draft_it_enters() {
    let pasted = long_text('k');
    let mut c = Composer::default();
    paste(&mut c, &pasted);
    press(&mut c, Key::ctrl('u'));
    assert_eq!(c.text(), "");
    press(&mut c, Key::ctrl('y'));
    press(&mut c, Key::ctrl('y'));
    assert_eq!(
        shown(&c),
        format!("{}{}", label(&pasted, 1), label(&pasted, 2))
    );
    assert_eq!(c.text(), format!("{pasted}{pasted}"));
}

#[test]
fn a_secret_field_takes_a_large_paste_as_masked_text() {
    let key_text = long_text('s');
    let mut c = Composer::default();
    c.handle(Key::Paste(key_text.clone()), &secret());
    let request = c.layout_request(&secret());
    assert_eq!(request.text, key_text, "nothing to collapse");
    assert!(request.mask);
}

#[test]
fn text_that_comes_back_is_kept_in_full_and_only_a_paste_collapses() {
    let long = long_text('r');
    let mut c = Composer::default();
    c.set_text(&long);
    assert_eq!(shown(&c), long, "the editor's result");
    c.load(&long);
    assert_eq!(shown(&c), long, "a draft put back");
    c.load("");
    assert_eq!(c.restore(std::slice::from_ref(&long)), 1);
    assert_eq!(shown(&c), long, "a message handed back");
    // History holds what was sent: the paste in full.
    let mut c = Composer::default();
    paste(&mut c, &long);
    let Outcome::Submit(sent) = press(&mut c, key(KeyCode::Enter)) else {
        panic!("Enter did not submit");
    };
    assert_eq!(sent, long);
    assert!(c.finish_submit(&sent, true));
    press(&mut c, key(KeyCode::Up));
    assert_eq!(c.text(), long);
    assert_eq!(shown(&c), long, "a history entry");
}

#[test]
fn restore_adds_below_a_draft_and_keeps_its_paste_whole() {
    let pasted = long_text('d');
    let mut c = Composer::default();
    paste(&mut c, &pasted);
    assert_eq!(c.restore(&["handed back".to_owned()]), 1);
    assert_eq!(c.text(), format!("{pasted}\n---\nhanded back"));
    assert_eq!(
        shown(&c),
        format!("{}\n---\nhanded back", label(&pasted, 1))
    );
    assert_eq!(c.caret(), c.text().len());
    press(&mut c, Key::ctrl('z'));
    assert_eq!(c.text(), pasted, "one undo takes the restore back");
}

#[test]
fn a_backslash_ending_a_paste_is_the_pastes_and_enter_submits() {
    let pasted = format!("{}\\", long_text('b'));
    let mut c = Composer::default();
    paste(&mut c, &pasted);
    assert_eq!(press(&mut c, key(KeyCode::Enter)), Outcome::Submit(pasted));
}

#[test]
fn up_and_down_through_a_wrapped_label_move_on_every_press() {
    let pasted = long_text('u');
    let mut c = at("a\n", 2);
    paste(&mut c, &pasted);
    type_str(&mut c, "\u{2028}b");
    let ctx = Context {
        width: 12,
        ..idle()
    };
    let rows = |c: &Composer| {
        layout(&LayoutRequest {
            max_rows: 99,
            ..c.layout_request(&ctx)
        })
    };
    // `a`, the label over several rows, `b`.
    assert!(rows(&c).total_rows > 4);
    let after_paste = 2 + pasted.len();
    let end = c.text().len();
    let mut seen = vec![c.caret()];
    for _ in 0..2 {
        c.handle(key(KeyCode::Up), &ctx);
        seen.push(c.caret());
    }
    assert_eq!(
        seen,
        [end, 2, 1],
        "from `b`, up into the label goes to the paste's start, then to `a`"
    );
    let mut seen = Vec::new();
    for _ in 0..2 {
        c.handle(key(KeyCode::Down), &ctx);
        seen.push(c.caret());
    }
    assert_eq!(
        seen,
        [after_paste, end],
        "down into the label goes to the paste's end, then to `b`"
    );
}

#[test]
fn tab_never_completes_a_token_that_runs_into_a_paste() {
    let pasted = long_text('t');
    let mut c = at("see @src", 8);
    assert!(matches!(
        press(&mut c, key(KeyCode::Tab)),
        Outcome::Complete(_)
    ));
    paste(&mut c, &pasted);
    assert_eq!(press(&mut c, key(KeyCode::Tab)), Outcome::None);
    press(&mut c, key(KeyCode::Left));
    assert_eq!(
        press(&mut c, key(KeyCode::Tab)),
        Outcome::None,
        "nor from before it"
    );
}

#[test]
fn up_into_a_label_joined_to_a_prepend_character_still_moves() {
    // Found by the Up and Down property: U+0600 is a Prepend character,
    // one cluster with the paste after it, so the paste's start is no
    // place for the caret. Up takes the whole cluster.
    let pasted = long_text('c');
    let mut c = Composer::default();
    paste(&mut c, &pasted);
    press(&mut c, key(KeyCode::Left));
    press(&mut c, Key::char('\u{600}'));
    let end = c.text().len();
    assert_eq!(c.caret(), end, "the caret cannot stop inside the cluster");
    let ctx = Context { width: 3, ..idle() };
    c.handle(key(KeyCode::Up), &ctx);
    assert_eq!(c.caret(), 0);
}
