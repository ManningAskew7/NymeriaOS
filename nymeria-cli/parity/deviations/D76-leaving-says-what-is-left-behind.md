# D76: leaving says what is left behind

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `chat/mod.rs` (`run`), `chat/screen.rs` (`leave`). Tests: `tests/chat_pty.rs` (`leaving_during_a_turn_restores_the_terminal_and_says_the_turn_goes_on`, `leaving_with_messages_still_waiting_says_they_were_not_sent`), `chat/screen.rs` (`leaving_prints_what_was_still_live_and_erases_the_footer`).

## Python client

Leaving prints "Goodbye!" for the exit words and the resume hint (`repl_runtime.py:2320`, `2381-2388`). A turn still running is not mentioned.

## Rust client

No farewell line. The part of a reply that was still streaming stays in scrollback where it stood; only the footer is erased. When a turn of the session is still running, one line says it goes on at the server and its reply will be in the thread. When messages typed during the turn were never sent, one line says how many and that Up recalls them next time. The resume hint is last. Asking before leaving a running turn is D16 (milestone 4).

## Why

Text the user was reading should not vanish because they left, and a message that never left the client must not look delivered.
