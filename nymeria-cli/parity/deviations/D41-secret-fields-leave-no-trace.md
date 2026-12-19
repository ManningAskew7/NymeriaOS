# D41: secret fields leave no trace in the editor

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core` `composer/` (`Context::secret`, `Composer::load`; tests `composer/tests.rs` `a_kill_in_a_secret_field_stays_out_of_the_kill_ring`, `a_secret_step_leaves_nothing_to_undo_once_the_next_draft_loads`, `a_secret_field_neither_walks_searches_nor_suggests`). Secret fields are form steps, so it becomes user-facing with the forms of milestone 3.

## Python client

A secret form step shares the editor's clipboard and undo stack, so killed text from it can be yanked later.

## Rust client

Text killed in a secret field never enters the kill ring, the field's undo history is dropped when the step ends, and no history suggestion is drawn in it.

## Why

A secret should not be recoverable with a keystroke after the form has closed.
