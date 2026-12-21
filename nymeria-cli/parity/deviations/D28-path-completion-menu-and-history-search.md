# D28: path completion menu and history search

- **Area:** Input
- **Status:** implemented
- **State:** Both halves ship. The history search works in the chat session since milestone 2 (`nym-core` `composer/history.rs`, drawn by `nym-render` `composer.rs`; tests `composer/tests.rs` `ctrl_r_finds_older_matches_on_each_press_and_cancel_restores_the_draft`, `enter_keeps_the_match_without_submitting_and_undo_returns_the_draft`, `composer_rows.rs` `the_search_label_outlasts_the_scroll_mark`). The `@path` menu since milestone 4 lane C: the composer's menu (`composer/completion.rs`, tests `several_candidates_open_a_menu_that_tab_moves_and_enter_accepts`, `a_quoted_token_is_completed_inside_its_quote`, `a_path_is_written_quoted_when_it_must_be_and_a_directory_stays_open`), the listing off the event loop (`nym-cli` `attach_io.rs` `complete`, tests `attach_io/tests.rs`), the session (`chat/model/attach.rs` `paths_listed`, `completion_panel`; tests `chat/model/tests/attach.rs`, `chat/screen.rs` `the_path_menu_is_drawn_under_the_composer`, `tests/attach_pty.rs` `tab_completes_a_path_from_the_disk`).

## Python client

`@path` Tab cycles invisibly; Ctrl+R vestigial.

## Rust client

Ctrl+R is a reverse incremental search of the history, as in readline: typing extends the query, each further Ctrl+R finds an older match, and the query (or a failed search) is shown on the composer's rule. Enter keeps the match without sending it, Escape or Ctrl+G puts the draft back, any other key keeps the match and then acts. Tab on an `@path` token (not the message's first, which is a mention) lists the matching entries off the event loop: one is taken at once, several open a menu under the composer, drawn as the slash panel's rows (`directory` or `attach file`), that Tab, Down, Shift+Tab and Up move through, Enter accepts and Escape closes. A directory ends in `/` and is completed into; `~` is the home directory and stays written as typed; hidden entries are listed only when the typed name starts with a dot; a directory is read for at most 10,000 entries and the menu offers at most 200, sorted. A path with white space is written quoted (`@"my file.pdf"`, a directory's quote left open) and a quoted token is completed inside its quote (D120). A listing that comes back after the token changed is dropped, so typing never waits on the disk.

## Why

Usability.
