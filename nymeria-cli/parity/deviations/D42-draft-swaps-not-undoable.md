# D42: draft swaps are not undo steps

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

Replacing the buffer programmatically (a form step, a recalled queued prompt) keeps the previous undo stack.

## Rust client

When the client swaps the draft, the undo history starts fresh; undo never crosses into the text that was there before the swap.

## Why

Undo that jumps into an unrelated earlier buffer is confusing, and across a secret step it would expose the secret.
