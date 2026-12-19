# D48: the backend version is checked

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 1. `nym-protocol` `version.rs`, `client.rs`; tests `nym-protocol/tests/client.rs` (`health_returns_the_version_and_an_older_backend_gives_one_warning`, `a_success_that_is_not_an_event_stream_is_a_protocol_error`), `nym-cli/tests/session_pty.rs` (`an_old_backend_is_shown_with_one_warning_above_the_thread`).

## Python client

Checks only that `/health` says `ok`. Against an older backend it fails later, in whatever feature first needs something missing.

## Rust client

Reads the version from `/health` and warns once when it is older than the minimum the client was built for (0.2.0-beta.8 today), or when it cannot be read. It then carries on: unknown fields and event types are tolerated either way. A successful chat response that is not an event stream is reported as an error, not read as an empty reply.

## Why

A plain sentence at startup is cheaper to act on than a confusing failure mid-session. The client relies on backend behavior that older versions lack (the stamped client id, for one).
