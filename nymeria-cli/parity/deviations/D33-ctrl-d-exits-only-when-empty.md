# D33: Ctrl+D exits only on an empty line

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/`, wired by `nym-cli` `chat/model.rs`; tests `composer/tests.rs` (`ctrl_d_exits_only_on_an_empty_buffer`), `chat/model/tests.rs` (`leaving_words_and_keys`). Ctrl+D on an empty composer leaves even while a turn runs (D16).

## Python client

Ctrl+D always exits, whatever is in the composer.

## Rust client

Ctrl+D exits only when the composer is empty. Otherwise it deletes the character after the caret, as in a shell.

## Why

A stray Ctrl+D should not throw away a draft. This is the readline convention.
