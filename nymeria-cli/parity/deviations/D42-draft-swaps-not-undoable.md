# D42: draft swaps are not undo steps

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `composer/` (`Composer::load`); the session swaps the draft with it when a form opens, steps between tabs and closes (`nym-cli` `chat/model/panels.rs` `form_key`, `close_form`). Tests: `nym-core/src/composer/tests.rs` (`load_swaps_the_draft_with_nothing_to_undo_and_ends_every_mode`, `a_secret_step_leaves_nothing_to_undo_once_the_next_draft_loads`, `the_editor_result_over_a_history_entry_is_undone_back_to_the_draft`).

## Python client

Replacing the buffer programmatically (a form step, a recalled queued prompt) keeps the previous undo stack.

## Rust client

When the client swaps the draft, the undo history starts fresh; undo never crosses into the text that was there before the swap. Messages handed back to the composer (by a stop, a failed turn, or Down on the composer's last row) are not a swap: they are added after the draft, joined by `---` lines, as one undoable edit. The external editor's result likewise replaces the draft as one undoable edit; opened on a history entry, a second undo leads back to the draft typed before the walk. What came back while the editor had the terminal is added below its text (D196).

## Why

Undo that jumps into an unrelated earlier buffer is confusing, and across a secret step it would expose the secret.
