# D76: leaving says what is left behind

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 2; the resume hint for a thread a command changed, milestone 3. `nym-cli` `chat/mod.rs` (`run`), `chat/model.rs` (`resume_thread`), `chat/screen.rs` (`leave`). Tests: `tests/chat_pty.rs` (`leaving_during_a_turn_restores_the_terminal_and_says_the_turn_goes_on`, `leaving_with_messages_still_waiting_says_they_were_not_sent`), `tests/commands_pty.rs` (`a_command_that_changed_the_new_thread_leaves_a_resume_line_for_it`), `chat/model/tests/crossings.rs` (`a_command_that_changed_the_new_thread_makes_it_the_one_to_resume`), `chat/screen.rs` (`leaving_prints_what_was_still_live_and_erases_the_footer`, `leaving_while_the_reply_is_open_prints_a_held_result_whole`).

## Python client

Leaving prints "Goodbye!" for the exit words and the resume hint (`repl_runtime.py:2320`, `2381-2388`), for the thread id it picked at launch whether or not anything was sent. A turn still running is not mentioned.

## Rust client

No farewell line. The part of a reply that was still streaming stays in scrollback where it stood, with a command result held under it printed whole (D89); only the footer is erased. When a turn of the session is still running, one line says it goes on at the server and its reply will be in the thread. When messages typed during the turn were never sent, one line says how many and that Up recalls them next time. The resume hint is last. It names the thread on screen, or, before the first message, the new thread when a command's result said it changed it (a state hint: a model, a label, a setting); with neither, the server holds no such thread and there is no hint. Asking before leaving a running turn is D16 (milestone 4).

## Why

Text the user was reading should not vanish because they left, and a message that never left the client must not look delivered.
