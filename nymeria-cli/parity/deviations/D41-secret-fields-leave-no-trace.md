# D41: secret fields leave no trace in the editor

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

A secret form step shares the editor's clipboard and undo stack, so killed text from it can be yanked later.

## Rust client

Text killed in a secret field never enters the kill ring, the field's undo history is dropped when the step ends, and no history suggestion is drawn in it.

## Why

A secret should not be recoverable with a keystroke after the form has closed.
