# D191: the connection segment reads `api error` when something answered, `disconnected` when nothing did

- **Area:** Status bar
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `connect.rs` (`Backend`, `Problem::backend`), `chat/model.rs` (`failing`, `connection`), `chat/loader.rs` (`Update::Waiting`, `Update::Stuck`). Tests: `connect.rs` (`a_problem_says_whether_the_backend_answered`), `chat/model/tests/offline.rs` (`a_launch_reads_api_error_when_the_backend_answers_and_disconnected_when_nothing_does`, `a_health_check_answered_with_a_failure_reads_api_error_until_something_answers_well`), `tests/offline_pty.rs` (`a_backend_that_answers_with_a_failure_reads_api_error_until_it_is_up`).

## Python client

`header.py` (lines 324 to 365): a session that never connected reads `disconnected`, whatever the reason; one that did reads `api error` whenever its health check fails in any way, a refused connection included.

## Rust client

- `api error`: something answered at the address, with a failure (a 502 from a proxy in front of a stopped backend, a page that is not a backend's). It reads so while the launch waits for the backend and tries again, and after a health check of a running session that was answered that way, until something answers well: a health check, a command, a sent message, the event feed.
- `disconnected`: nothing answers, there is no sign-in, or the token was refused (the notice says which).

Not covered: when only the event feed drops, the bar reads `disconnected` even if a proxy answered its reconnect with a failure, since the feed reports only that it is down.

## Why

The two words are for two different repairs. With `disconnected` the backend, the address or the network is what to look at; with `api error` the address is right and what stands there is broken or still starting. Which of them applies does not depend on whether the session got through once.
