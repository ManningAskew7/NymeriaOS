# D37: edits to recalled entries end with the walk

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/history.rs` (edits live in the `Walk` and end with it); tests there (`walking_restores_the_draft_and_keeps_edits_to_entries`) and `composer/tests.rs` (`ctrl_c_while_browsing_history_clears_and_ends_the_walk`, `finish_submit_ends_the_walk_that_recalled_the_submitted_entry`).

## Python client

An edit made to a recalled history entry is kept until the buffer is reset at submit.

## Rust client

The edit is kept while the walk lasts (stepping away and back shows it) and forgotten when the walk ends: moving past the newest entry, submitting, or Ctrl+C.

## Why

History entries are a record of what was sent. A leftover edit on an old entry is a surprise the next time it is recalled.
