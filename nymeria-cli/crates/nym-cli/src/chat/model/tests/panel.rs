//! The slash panel's row of keys: the word beside Enter is what Enter then
//! does to the selected row.

use super::commands::{admin, escape, key, lines_run, typed};
use super::*;

/// The panel's selected command, its tag, and the word its keys give Enter.
fn selected(chat: &mut Chat) -> (String, String, String) {
    let view = chat.slash_panel().expect("the panel");
    let row = &view.rows[view.selected];
    (row.command.clone(), row.marker.clone(), enter(&view.keys))
}

/// `show` of `Enter show · …`.
fn enter(keys: &str) -> String {
    let after = keys.split("Enter ").nth(1).expect("Enter among the keys");
    after.split(" · ").next().expect("a word").to_owned()
}

/// The panel's keys for a draft typed into a fresh session.
fn keys_for(draft: &str) -> String {
    let mut chat = admin();
    typed(&mut chat, draft, at(1));
    chat.slash_panel().expect("the panel").keys
}

#[test]
fn the_word_beside_enter_follows_the_selected_rows_tag() {
    for (draft, tag, word) in [
        ("/model", "form", "open"),
        ("/hooks", "form", "open"),
        ("/done", "args", "fill in"),
        ("/clear", "asks", "ask first"),
        ("/status", "shows", "show"),
        ("/cls", "runs", "run"),
    ] {
        let mut chat = admin();
        typed(&mut chat, draft, at(1));
        assert_eq!(
            selected(&mut chat),
            (draft.to_owned(), tag.to_owned(), word.to_owned())
        );
        assert_eq!(
            chat.slash_panel().expect("the panel").keys,
            format!("Enter {word} · Tab complete · ↑↓ move · Esc close")
        );
    }
}

/// The words given on the rows of `/` in a session from `start`, each
/// checked against what Enter then does there.
fn words_on_every_row(start: fn() -> Chat) -> Vec<String> {
    let mut chat = start();
    typed(&mut chat, "/", at(1));
    let rows = chat.slash_panel().expect("the panel").rows.len();
    let mut words = std::collections::BTreeSet::new();
    for index in 0..rows {
        let (command, tag, word) = selected(&mut chat);
        let mut there = start();
        typed(&mut there, "/", at(1));
        for _ in 0..index {
            key(&mut there, KeyCode::Down, at(2));
        }
        assert_eq!(selected(&mut there).0, command);
        let effects = key(&mut there, KeyCode::Enter, at(3));
        let written = there.composer.text().trim_end() == command;
        assert_eq!(written, word == "fill in", "{command} ({tag}): {word}");
        assert_eq!(effects.is_empty(), written, "{command}: {effects:?}");
        words.insert(word);
        key(&mut chat, KeyCode::Down, at(2));
    }
    words.into_iter().collect()
}

#[test]
fn on_every_row_enter_does_what_the_keys_say() {
    // With the server's catalog; without one the rows are this client's own
    // commands.
    for start in [admin as fn() -> Chat, ready] {
        assert_eq!(
            words_on_every_row(start),
            ["ask first", "fill in", "open", "run", "show"],
            "each kind was tried"
        );
    }
}

/// Without the server's catalog the start of a command may be one of the
/// server's, so it is sent as it stands: the keys say so, and never the
/// selected row's word.
#[test]
fn without_a_catalog_the_keys_say_when_the_line_goes_as_typed() {
    let mut chat = ready();
    typed(&mut chat, "/", at(1));
    let rows = chat.slash_panel().expect("the panel").rows;
    let mut sent_as_typed = 0;
    for command in rows.iter().map(|row| row.command.as_str()) {
        for draft in (2..=command.len()).filter_map(|end| command.get(..end)) {
            let mut chat = ready();
            typed(&mut chat, draft, at(1));
            let (row, _, word) = selected(&mut chat);
            let effects = key(&mut chat, KeyCode::Enter, at(2));
            let went = lines_run(&effects) == [draft];
            if word == "send as typed" {
                assert!(went, "{draft}: {effects:?}");
                sent_as_typed += 1;
            } else {
                assert!(
                    !went || row == draft,
                    "{draft} ({row}): {word}, {effects:?}"
                );
            }
        }
    }
    assert!(sent_as_typed > 20, "{sent_as_typed} beginnings");
    // The line as the user sees it, for the command to find first.
    let mut chat = ready();
    typed(&mut chat, "/log", at(1));
    assert_eq!(
        chat.slash_panel().expect("the panel").keys,
        "Enter send as typed · Tab complete · ↑↓ move · Esc close"
    );
    // Picked with the arrows, the row is what Enter takes.
    key(&mut chat, KeyCode::Down, at(2));
    key(&mut chat, KeyCode::Up, at(3));
    assert_eq!(
        selected(&mut chat),
        ("/login".to_owned(), "form".to_owned(), "open".to_owned())
    );
}

#[test]
fn during_a_history_search_the_panel_names_no_keys() {
    let mut chat = admin();
    chat.composer.remember("/status");
    chat.key(Key::ctrl('r'), at(1));
    typed(&mut chat, "stat", at(2));
    assert_eq!(chat.composer.text(), "/status", "the search's match");
    assert_eq!(chat.slash_panel().expect("the panel").keys, "");
    // They are the search's: Enter keeps the match and runs nothing.
    assert_eq!(acts(key(&mut chat, KeyCode::Enter, at(3))), []);
    assert_eq!(chat.composer.text(), "/status");
    assert_eq!(
        chat.slash_panel().expect("the panel").keys,
        "Enter show · Tab complete · ↑↓ move · Esc close",
        "the search is over"
    );
}

#[test]
fn once_a_commands_words_are_being_typed_enter_runs_it() {
    // Filled in, or with its words typed: nothing to pick or complete.
    assert_eq!(keys_for("/done "), "Enter run · Esc close");
    assert_eq!(keys_for("/done 12"), "Enter run · Esc close");
    // An icon is a value, not the start of `/toolicon show`.
    let mut chat = admin();
    typed(&mut chat, "/toolicon *", at(1));
    let view = chat.slash_panel().expect("the panel");
    let rows: Vec<&str> = view.rows.iter().map(|row| row.command.as_str()).collect();
    assert_eq!(rows, ["/toolicon"]);
    assert_eq!(view.keys, "Enter run · Esc close");
    // Nothing matches: no keys to name.
    assert_eq!(keys_for("/zzz"), "");
}

#[test]
fn on_a_recalled_command_the_arrows_are_the_historys() {
    let mut chat = admin();
    chat.composer.remember("/sta");
    key(&mut chat, KeyCode::Up, at(1));
    let view = chat.slash_panel().expect("the panel");
    assert!(view.rows.len() > 1, "there would be rows to move among");
    assert_eq!(view.keys, "Enter show · Tab complete · Esc close");
    // And so it is: Down leaves the entry, not the row.
    key(&mut chat, KeyCode::Down, at(2));
    assert_eq!(chat.composer.text(), "");
    typed(&mut chat, "/sta", at(3));
    assert_eq!(
        chat.slash_panel().expect("the panel").keys,
        "Enter show · Tab complete · ↑↓ move · Esc close"
    );
}

#[test]
fn a_bare_login_is_a_form_and_asks_for_the_address_first() {
    let mut chat = admin();
    typed(&mut chat, "/login", at(1));
    assert_eq!(
        selected(&mut chat),
        ("/login".to_owned(), "form".to_owned(), "open".to_owned())
    );
    assert_eq!(acts(key(&mut chat, KeyCode::Enter, at(2))), []);
    let form = chat.form_view().expect("the question");
    assert_eq!(form.title, "Login");
    escape(&mut chat, at(3));
    // With the address given there is nothing to pick.
    typed(&mut chat, "/login http://backend.test", at(4));
    assert_eq!(
        chat.slash_panel().expect("the panel").keys,
        "Enter run · Esc close"
    );
}
