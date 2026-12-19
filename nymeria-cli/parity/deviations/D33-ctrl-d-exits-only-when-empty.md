# D33: Ctrl+D exits only on an empty line

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

Ctrl+D always exits, whatever is in the composer.

## Rust client

Ctrl+D exits only when the composer is empty. Otherwise it deletes the character after the caret, as in a shell.

## Why

A stray Ctrl+D should not throw away a draft. This is the readline convention.
