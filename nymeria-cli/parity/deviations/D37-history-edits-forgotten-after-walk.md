# D37: edits to recalled entries end with the walk

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

An edit made to a recalled history entry is kept until the buffer is reset at submit.

## Rust client

The edit is kept while the walk lasts (stepping away and back shows it) and forgotten when the walk ends: moving past the newest entry, submitting, or Ctrl+C.

## Why

History entries are a record of what was sent. A leftover edit on an old entry is a surprise the next time it is recalled.
