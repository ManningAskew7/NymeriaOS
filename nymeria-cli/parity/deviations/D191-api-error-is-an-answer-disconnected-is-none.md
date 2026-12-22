# D191: the connection segment reads `api error` when something answered, `disconnected` when nothing did

- **Area:** Status bar
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `connect.rs` (`Backend`, `Problem::backend`), `chat/model.rs` (`failing`), `chat/model/bar.rs` (`connection`), `chat/loader.rs` (`Update::Waiting`, `Update::Stuck`), `chat/feed.rs` (`attempt`). Tests: `connect.rs` (`a_problem_says_whether_the_backend_answered`), `chat/model/tests/offline.rs` (`a_launch_reads_api_error_when_the_backend_answers_and_disconnected_when_nothing_does`, `a_health_check_answered_with_a_failure_reads_api_error_until_something_answers_well`, `a_lost_feed_reads_as_what_its_reconnect_finds`), `chat/feed.rs` (`a_reconnect_answered_with_a_failure_is_said_until_it_works`, `a_refused_token_is_no_failure_of_the_backends`), `tests/offline_pty.rs` (`an_address_that_answers_and_is_no_backend_reads_api_error`, `doctor_api_says_what_the_connection_goes_by_after_a_reconnect_too`, `a_backend_that_answers_with_a_failure_reads_api_error_until_it_is_up`, `a_session_whose_backend_goes_behind_a_failing_proxy_reads_api_error`).

## Python client

`header.py` (lines 324 to 365): a session that never connected reads `disconnected`, whatever the reason; one that did reads `api error` whenever its health check fails in any way, a refused connection included.

## Rust client

- `api error`: something answered at the address, with a failure (a 502 from a proxy in front of a stopped backend, a page that is not a backend's). It reads so while the launch waits for the backend and tries again, and after a health check of a running session, or an attempt of the event feed to connect again, that was answered that way, until something answers well: a health check, a command, a sent message, the event feed.
- `disconnected`: nothing answers, TLS with the address fails, there is no sign-in, or the token was refused (the notice says which). Something did answer a failed TLS handshake, but nothing that can be talked to: the address or the certificate is what to look at, as when nothing is there. A lost event feed reads so at once and until an attempt to connect again says more; one refused for the token (401 or 403) stays `disconnected`, since a new token is what helps.

## Why

The two words are for two different repairs. With `disconnected` the backend, the address or the network is what to look at; with `api error` the address is right and what stands there is broken or still starting. Which of them applies does not depend on whether the session got through once.
