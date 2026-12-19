# D14: compaction keeps transcript

- **Area:** State
- **Status:** implemented
- **State:** Milestone 2 (live turns). `nym-core` `state/mod.rs`; tests `nym-core/tests/reducer.rs` (`compaction_inserts_a_notice_and_keeps_the_transcript`, `a_compaction_that_does_not_resume_ends_the_turn`), snapshot `transcript_snapshots__corpus_compaction-auto-resume`.

## Python client

`compacted` discards the transcript.

## Rust client

`compacted` adds a compaction notice and removes nothing: the entries above it stay in the session, so a resize or `/redraw` replay still prints them. Output after the notice opens a new reply below it. The session records where the model's working set starts, which is what the corpus projection compares with the Python client.

## Why

Replay needs the model.
