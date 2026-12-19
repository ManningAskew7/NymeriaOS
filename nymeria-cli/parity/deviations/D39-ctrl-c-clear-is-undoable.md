# D39: Ctrl+C clear can be undone

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/`; tests `composer/tests.rs` (`ctrl_c_on_an_idle_buffer_clears_it_and_never_exits`), `nym-cli/tests/chat_pty.rs` (`ctrl_c_at_rest_clears_the_draft_and_a_paste_is_one_draft_that_enter_sends`).

## Python client

Ctrl+C on an idle, non-empty composer resets the buffer; the text is gone.

## Rust client

The same Ctrl+C clears the composer as one undoable edit, so undo brings the draft back.

## Why

Ctrl+C is pressed by reflex. Losing a long draft to it should be recoverable.
