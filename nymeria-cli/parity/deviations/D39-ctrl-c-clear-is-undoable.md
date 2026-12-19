# D39: Ctrl+C clear can be undone

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

Ctrl+C on an idle, non-empty composer resets the buffer; the text is gone.

## Rust client

The same Ctrl+C clears the composer as one undoable edit, so undo brings the draft back.

## Why

Ctrl+C is pressed by reflex. Losing a long draft to it should be recoverable.
