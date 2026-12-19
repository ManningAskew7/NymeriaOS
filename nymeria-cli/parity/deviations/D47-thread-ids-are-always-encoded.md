# D47: thread ids are always encoded in paths

- **Area:** Transport
- **Status:** planned
- **State:** Built and tested in `nym-protocol`; user-facing with milestone 1.

## Python client

Percent-encodes thread ids in some request paths and not in others, so an id with a space, `?` or `#` works for some calls and breaks others.

## Rust client

A thread id is always sent as one percent-encoded path segment. The ids `.`, `..` and the empty id are refused before anything is sent: URL parsing resolves them as path steps even when encoded, so the request would reach a different route. An id that contains `/` is sent correctly but the server cannot route it (it matches on the decoded path), so such a thread answers not found.

## Why

One rule for every call. The refused ids could otherwise turn a thread request into a request for another resource.
