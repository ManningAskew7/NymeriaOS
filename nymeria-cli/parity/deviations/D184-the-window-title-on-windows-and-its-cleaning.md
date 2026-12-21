# D184: the window title is left alone on Windows, and a title's escape sequences are removed whole

- **Area:** Terminal
- **Status:** implemented
- **State:** Milestone 7. `nym-term` `caps.rs` (`TerminalInfo::title`), `modes.rs` (`set_title`, `restore`, `for_platform`), `io.rs` (`Terminal::set_title`, `activate`), `nym-cli` `chat/screen.rs` (`window_title`), `chat/mod.rs` (the loop). Tests: `caps.rs` (`the_title_is_set_where_the_terminal_takes_it`), `modes.rs` (`the_title_is_pushed_cleared_and_popped_only_where_it_is_taken`, `a_title_is_one_clean_line_of_at_most_120_characters`), `chat/screen.rs` (`the_window_title_is_the_threads_own_title_else_the_clients_name`), `tests/session_pty.rs` (`the_window_is_named_after_the_thread_and_the_shells_title_comes_back`, `a_terminal_that_prints_title_sequences_is_never_sent_one`), `tests/chat_pty.rs` (`the_editor_gets_the_terminal_and_its_text_becomes_the_draft`), and every pseudo-terminal test that calls `support::assert_restored`, which checks the shell's title is back.

## Python client

`terminal_title.py`: the window is named after the open thread (`Nymeria` while it has no title of its own), pushed on the terminal's title stack, then cleared and popped on the way out; nothing is written on `linux` or `eterm`. On Windows it goes through the console API (`GetConsoleTitleW`, `SetConsoleTitleW`), which reads the old title back. `clean_title` turns each control character into a space and drops format characters, so the text of an escape sequence inside a title (`]0;owned`) stays in it.

## Rust client

- Elsewhere than Windows, the same: named after the thread or `Nymeria`, pushed, then cleared and popped on every way out (quit, a signal, a panic on any thread), put back while the editor or pager has the terminal and named again after; never on `linux`, `eterm` or `dumb`, where neither the push nor the pop is written.
- On Windows the title is not set at all (D140: written blind). Reading the console's title back needs the console API, which no dependency of this client offers.
- A title is cleaned as all server text is (`nym_core::text::one_line`): an escape sequence is removed whole, its text with it, white space runs become one space, and the join, direction marks and emoji selectors are kept. It is cut at 120 characters with `...`, as in Python.

## Why

Without a way to read the Windows console's title, setting it would leave the window named after a thread, or blank, once the client ends. Removing a sequence whole is the rule for every server text this client shows (D54); a title is no exception.
