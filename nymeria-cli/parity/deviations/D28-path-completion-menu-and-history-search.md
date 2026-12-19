# D28: path completion menu and history search

- **Area:** Input
- **Status:** planned
- **State:** Half user-facing. The history search works in the chat session since milestone 2 (`nym-core` `composer/history.rs`, drawn by `nym-render` `composer.rs`; tests `composer/tests.rs` `ctrl_r_finds_older_matches_on_each_press_and_cancel_restores_the_draft`, `enter_keeps_the_match_without_submitting_and_undo_returns_the_draft`, `composer_rows.rs` `the_search_label_outlasts_the_scroll_mark`). The `@path` menu is built and tested in `composer/completion.rs` (`several_candidates_open_a_menu_that_tab_moves_and_enter_accepts`), but the session lists no paths yet, so Tab does nothing until the `@file` attachments of milestone 4.

## Python client

`@path` Tab cycles invisibly; Ctrl+R vestigial.

## Rust client

Ctrl+R is a reverse incremental search of the history, as in readline: typing extends the query, each further Ctrl+R finds an older match, and the query (or a failed search) is shown on the composer's rule. Enter keeps the match without sending it, Escape or Ctrl+G puts the draft back, any other key keeps the match and then acts. Tab on an `@path` token asks for the matching paths: one is taken at once, several open a menu that Tab, Down, Shift+Tab and Up move through, Enter accepts and Escape closes.

## Why

Usability.
