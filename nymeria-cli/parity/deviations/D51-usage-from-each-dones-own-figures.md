# D51: session usage counts each done's own figures

- **Area:** State
- **Status:** planned
- **State:** Built and tested in `nym-core` `state/mod.rs` (`accumulate_usage`; tests `nym-core/tests/reducer.rs` `a_done_without_figures_adds_no_usage`, `usage_accumulates_from_done_only`). Nothing shows session usage yet: it reaches the user through the `script:` status segments of milestone 5.

## Python client

A `done` without context figures (a command answered without a turn, such as `/status`) falls back to the previous figures, and session usage adds the previous turn's tokens a second time.

## Rust client

Only figures the `done` carries are added. A `done` without them leaves usage as it was.

## Why

Bug: the fallback is meant for the context bar, not for the running total.
