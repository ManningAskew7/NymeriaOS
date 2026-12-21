# D51: session usage counts each done's own figures

- **Area:** State
- **Status:** implemented
- **State:** Milestone 1 (the reducer), milestone 5 (where the user sees it). `nym-core` `state/mod.rs` (`accumulate_usage`); session usage reaches the user as the `session_usage` of a `script:` segment's snapshot (`nym-core` `script.rs` `Snapshot`, filled from the session in `nym-cli` `chat/screen.rs`). Tests: `nym-core/tests/reducer.rs` (`a_done_without_figures_adds_no_usage`, `usage_accumulates_from_done_only`), `nym-core/src/script.rs` (`s6_the_snapshot_carries_the_python_clients_keys_in_its_order`).

## Python client

A `done` without context figures (a command answered without a turn, such as `/status`) falls back to the previous figures, and session usage adds the previous turn's tokens a second time.

## Rust client

Only figures the `done` carries are added. A `done` without them leaves usage as it was.

## Why

Bug: the fallback is meant for the context bar, not for the running total.
