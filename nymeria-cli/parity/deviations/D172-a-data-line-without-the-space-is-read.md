# D172: a `data:` line without the space is read

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 1. `nym-protocol` `sse.rs` (the line decoder). Tests: `sse.rs` (`carriage_returns_and_a_missing_space_are_tolerated`, `only_one_leading_space_is_removed`).

## Python client

`parse_sse_data_line` (`Nymeria/nymeria/triggers/sse_consumer.py` lines 61 to 83) takes a payload only from a line that starts with exactly `data: `; `data:{...}` is skipped.

## Rust client

A line that starts with `data:` is a payload, with one following space removed if there is one, as the event-stream format defines it. Carriage returns before the line feed are tolerated too.

## Why

That is the SSE grammar a stream reader is expected to follow. The backend always writes the space, so no stream it sends reads differently in the two clients.
