# D55: malformed and out-of-range frames

- **Area:** State
- **Status:** implemented
- **State:** Milestone 1. `nym-core` `event.rs` (`parse`, `text`), `state/mod.rs` (`accumulate_usage`); tests `event.rs` (`non_json_and_null_are_dropped_and_other_values_are_malformed`, `a_payload_too_deep_to_read_leaves_a_diagnostic`), `nym-core/tests/reducer.rs` (`a_payload_that_is_not_an_object_is_one_diagnostic`, `usage_saturates_instead_of_overflowing`). Diagnostics are kept in the session; `/details`, which shows them, comes with milestone 3.

Frames no server sends today, where the Python client either fails or keeps a value the Rust client cannot hold.

## Python client

- A JSON payload that is not an object (`[1, 2]`, `"s"`, `7`): the transport calls `.get` on it, raises, and ends the stream with an `api_transport_error`.
- A payload nested deeper than 127 levels: read normally.
- A list or object where text is expected (a reply's `content`, a tool name): shown as its `str()`, the Python repr (`{'k': 'v'}`, `['a']`).
- An integer beyond 64 bits: kept exactly, also in one-shot JSON.
- Token figures beyond 64 bits: summed exactly into session usage.

## Rust client

- A non-object payload is a `malformed` diagnostic, and the stream reads on.
- A payload nested deeper than 127 levels is a `malformed` diagnostic ("nested too deeply to read"): the event is lost, but not silently. Its `seq` is not read. The parser stops at that depth before it can tell valid JSON from broken, so a deep run of brackets that is not JSON gets the same diagnostic, where Python skips it.
- A container where text is expected is shown as its JSON (`{"k": "v"}`).
- An integer beyond 64 bits reads as a float, so one-shot JSON prints the float.
- A token figure above `i64::MAX` counts as `i64::MAX`, an integral float as the nearest `i64`, and session usage sums saturate at the `i64` bounds instead of overflowing.

`turn_attach` on a chat stream is the same in both: an "Unknown stream event type" diagnostic.

## Why

None of these occurs on today's wire. Reading on after a frame it cannot use keeps a turn alive where the Python transport ends it, a diagnostic keeps an unreadable frame visible in `/details`, and saturating arithmetic means no payload can panic the reducer or wrap a total negative.
