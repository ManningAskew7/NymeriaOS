# D38: Backspace deletes a whole cluster

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/buffer.rs`; tests there (`backspace_and_delete_remove_one_whole_cluster`) and `composer/tests.rs` (`backspace_delete_and_ctrl_h_remove_whole_graphemes`).

## Python client

Backspace and Delete remove one code point, which can leave half of an emoji or a bare combining mark.

## Rust client

Backspace and Delete remove one extended grapheme cluster: a whole emoji sequence, a letter with its accents, or a conjunct such as a Devanagari one typed with three keys.

## Why

The caret already moves by cluster, and a half-deleted cluster renders as garbage in most terminals.
