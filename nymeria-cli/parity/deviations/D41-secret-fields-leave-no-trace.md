# D41: secret fields leave no trace in the editor

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `composer/` (`Context::secret`, `Composer::load`); the session sets `secret` for a secret form step (`nym-cli` `chat/model.rs` `context`). Tests: `nym-core/src/composer/tests.rs` (`a_kill_in_a_secret_field_stays_out_of_the_kill_ring`, `a_secret_step_leaves_nothing_to_undo_once_the_next_draft_loads`, `a_secret_field_neither_walks_searches_nor_suggests`), `nym-cli` `chat/model/tests/commands.rs` (`a_secret_step_is_masked_and_reaches_no_history_echo_or_bar`), `tests/commands_pty.rs` (`secrets_typed_in_a_form_step_or_a_command_line_are_nowhere_on_screen_or_on_disk`).

## Python client

A secret form step shares the editor's clipboard and undo stack, so killed text from it can be yanked later.

## Rust client

Text killed in a secret field never enters the kill ring, the field's undo history is dropped when the step ends, and no history suggestion is drawn in it.

## Why

A secret should not be recoverable with a keystroke after the form has closed.
