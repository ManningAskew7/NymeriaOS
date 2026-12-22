# D37: edits to recalled entries end with the walk

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/history.rs` (edits live in the `Walk` and end with it); tests there (`walking_restores_the_draft_and_keeps_edits_to_entries`) and `composer/tests.rs` (`ctrl_c_while_browsing_history_clears_and_ends_the_walk`, `finish_submit_ends_the_walk_that_recalled_the_submitted_entry`, `a_draft_put_aside_is_what_was_typed_under_a_walk_and_a_search`, `restore_keeps_a_history_entry_the_user_changed`).

## Python client

An edit made to a recalled history entry is kept until the buffer is reset at submit. A form that opens while an entry is shown puts the entry aside as the draft (`repl_runtime.py` `open_form`), and the text typed before the walk is gone.

## Rust client

The edit is kept while the walk lasts (stepping away and back shows it) and forgotten when the walk ends: moving past the newest entry, submitting, or Ctrl+C.

When something else ends the walk (a form or a prompt takes the composer, or messages come back), the draft typed before the walk is the draft, and an entry the user changed is kept too: below the draft after a `---` line, or in its place when the draft is blank. An entry left as it was is not kept in the draft; Up finds it.

## Why

History entries are a record of what was sent. A leftover edit on an old entry is a surprise the next time it is recalled.
