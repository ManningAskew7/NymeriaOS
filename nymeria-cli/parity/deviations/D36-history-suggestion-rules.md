# D36: history suggestion rules

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

The suggestion matches the draft's last line against any line of a history entry. Right or Ctrl+F accepts it.

## Rust client

The suggestion is offered only for a single-line draft with the caret at its end, and is the rest of the newest entry that starts with the whole draft, cut at the entry's first line break. Right, Ctrl+F, End or Ctrl+E accepts it. Never offered in a secret field.

## Why

Matching a middle line of an old multi-line prompt produces suggestions that make no sense in context. End is where the hand already goes.
