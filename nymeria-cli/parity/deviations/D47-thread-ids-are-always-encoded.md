# D47: thread ids are always encoded in paths

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 1. `nym-protocol` `client.rs`; tests `nym-protocol/tests/client.rs` (`a_hostile_thread_id_reaches_the_server_as_one_segment_that_decodes_to_itself`, `dot_segment_and_empty_thread_ids_are_refused_before_anything_is_sent`).

## Python client

Percent-encodes thread ids in some request paths and not in others, so an id with a space, `?` or `#` works for some calls and breaks others.

## Rust client

A thread id is always sent as one percent-encoded path segment. The ids `.`, `..` and the empty id are refused before anything is sent: URL parsing resolves them as path steps even when encoded, so the request would reach a different route. An id that contains `/` is sent correctly but the server cannot route it (it matches on the decoded path), so such a thread answers not found.

## Why

One rule for every call. The refused ids could otherwise turn a thread request into a request for another resource.
