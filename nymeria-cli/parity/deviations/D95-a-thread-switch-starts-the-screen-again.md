# D95: a thread switch starts the screen again from the new thread

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3, session lane. `nym-cli` `chat/model/commands.rs` (`switch_to`, `thread_opened`), `chat/loader.rs` (`open`, the launch's loader), `chat/mod.rs` (`Effect::OpenThread`, `Effect::NewThread`, `Effect::Detach`), `chat/screen.rs` (`new_thread`). Tests: `chat/model/tests/commands.rs` (`a_switch_hint_opens_the_thread_and_the_next_message_goes_there`, `a_switch_that_cannot_load_keeps_the_thread_and_says_why`), `tests/commands_pty.rs` (`a_switch_opens_the_other_thread_and_the_next_message_goes_there`).

## Python client

A result with a `switch_thread` hint switches the session's thread, shows the result's first line as a status notice, and draws the header and the new thread's history from the top of the screen (`app.py` `_render_current_thread_history_above_prompt`). It stops following a background turn.

## Rust client

- The new thread is read through the launch's own loader (history and overview together), then the screen is replayed from its welcome panel: its history, and under it the command's result. The bar names it (the overview's title, else the label the hint gave).
- Messages that were waiting for the old thread go back to the composer, with a notice: they were typed for that thread. Messages typed while the new one loads go to the new one once it is open. Commands wait for the load.
- A turn this session was running on the thread it left keeps running on the server; the client stops listening to it and one line in the new transcript says so.
- When the thread cannot be read, the session stays on the old thread, shows the result and an error naming the reason, and hands back what was typed meanwhile.

## Why

The replay is the engine's one way to start the screen over (the plan names thread switching as its use), and drawing from data keeps live and replayed rows the same (D61). Sending queued messages to a thread the user has left would put them where the user no longer looks.
