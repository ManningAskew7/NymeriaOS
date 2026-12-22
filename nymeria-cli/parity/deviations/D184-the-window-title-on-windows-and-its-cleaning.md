# D184: the window title is left alone on Windows, given back for the editor and the pager, and cleaned as all server text is

- **Area:** Terminal
- **Status:** implemented
- **State:** Milestone 7. `nym-term` `caps.rs` (`TerminalInfo::title`), `modes.rs` (`set_title`, `restore`, `Modes::for_terminal`), `io.rs` (`Terminal::set_title`, `activate`), `nym-cli` `chat/screen.rs` (`window_title`, `thread_title`), `chat/mod.rs` (the loop). Tests: `caps.rs` (`the_title_is_set_where_the_terminal_takes_it`), `modes.rs` (`the_title_is_pushed_cleared_and_popped_only_where_it_is_taken`, `a_title_is_one_clean_line_of_at_most_120_characters`, `a_title_of_exactly_120_characters_is_kept_whole_in_any_script`, `a_cut_title_ends_neither_in_a_space_nor_in_half_a_character`), `nym-term/tests/handoff.rs` (`a_handoff_the_stuck_terminal_never_got_is_undone_once_the_terminal_is_taken_back`), `chat/screen.rs` (`the_window_title_is_the_threads_own_title_else_the_clients_name`, `the_short_id_stands_in_only_where_no_title_is_known`), `tests/session_pty.rs` (`the_window_is_named_after_the_thread_and_the_shells_title_comes_back`, `a_terminal_that_prints_title_sequences_is_never_sent_one`, `a_thread_the_overview_has_no_title_for_keeps_the_listed_one`), `tests/chat_pty.rs` (`the_editor_gets_the_terminal_and_its_text_becomes_the_draft`), and every pseudo-terminal test that calls `support::assert_restored`, which checks the shell's title is back.

## Python client

`terminal_title.py`: the window is named after the open thread (`Nymeria` while it has no title of its own), pushed on the terminal's title stack, then cleared and popped when the REPL ends (`app.py` line 492); nothing is written on `linux` or `eterm`. While the external editor has the terminal the window keeps the thread's title (`input.py` line 508 does nothing about it), and there is no pager. On Windows it goes through the console API (`GetConsoleTitleW`, `SetConsoleTitleW`), which reads the old title back. `clean_title` turns each control character into a space and drops format characters, so the text of an escape sequence inside a title (`]0;owned`) stays in it, and cuts at 120 code points, which can split an emoji or part a letter from its accent.

## Rust client

- Elsewhere than Windows it is named after the thread or `Nymeria`, pushed, then cleared and popped on every way out (quit, a signal, a panic on any thread), as in Python; never on `linux` or `eterm` (nor on a `dumb-*` name), where neither the push nor the pop is written.
- While the editor or the pager has the terminal the shell's own title is back, and the window is named again when the session returns. Every push has its pop, also when a terminal that took nothing for a while never got the one before the editor: it is written when the session takes the terminal back.
- The thread's title is the last one this session heard, else the overview's, else the thread list's, each cleaned first: one of which nothing shows does not count.
- On Windows the title is not set at all (D140: written blind). Reading the console's title back needs the console API, which no dependency of this client offers.
- A title is cleaned as all server text is (`nym_core::text::one_line`): an escape sequence is removed whole, its text with it, white space runs become one space, and the join, direction marks and emoji selectors are kept. It is cut at 120 characters with `...`, as in Python, but between two characters as a reader sees them: an emoji or an accented letter is kept whole or left out.

## Why

While another program has the terminal, the thread's title says nothing about what is on screen; the shell's is the one the user gave the window. Without a way to read the Windows console's title, setting it would leave the window named after a thread, or blank, once the client ends. Removing a sequence whole is the rule for every server text this client shows (D54); a title is no exception.
