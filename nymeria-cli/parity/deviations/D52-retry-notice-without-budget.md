# D52: a retry notice without a retry budget

- **Area:** State
- **Status:** implemented
- **State:** Milestone 2 (live turns). `nym-core` `state/copy.rs`; test there (`retry_line_never_prints_a_missing_budget`).

## Python client

A `provider_retry` event with an attempt and no `max_retries` reads `Retrying <model> (2/None): <reason>.`

## Rust client

`Retrying <model> (2): <reason>.` The two clients read the same when the budget is sent, as the backend does today.

## Why

Bug: Python's `None` leaks into the text.
