# D166: a backend that is not there yet is tried again every 2 seconds

- **Area:** Connection
- **Status:** implemented
- **State:** Milestone 1. `nym-cli` `chat/loader.rs` (`RETRY_EVERY`, the `Waiting` branch of the loader). Tests: `tests/session_pty.rs` (`a_saved_login_whose_backend_is_down_waits_and_connects_when_it_appears`), `tests/chat_pty.rs` (`a_session_waiting_for_its_backend_writes_nothing_between_retries`). The interval was first recorded in `m1-results.md` section 3 ("Retry interval is 2 s (the plan said 3 s)").

## Python client

A saved or default backend that does not answer at startup leaves the REPL disconnected, and a watcher probes it again every 3 seconds (`_RECONNECT_POLL_INTERVAL_SECONDS`, `repl_runtime.py` line 166, slept at line 1559) until it answers.

## Rust client

The same silent wait, tried again every 2 seconds. Nothing is written to the terminal between tries.

## Why

The usual case is a backend started a moment after the client; a shorter wait connects sooner, and a try costs one local request.
