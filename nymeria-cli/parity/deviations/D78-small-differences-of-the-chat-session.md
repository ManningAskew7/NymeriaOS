# D78: small differences of the chat session

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2; the interim lines about turns started elsewhere and queued messages went with milestones 5 (D06) and 4 (D122). `nym-cli` `chat/model/commands.rs` (`verbose`), `chat/model/feed.rs` (`feed_event`), `chat/escape.rs` (`with_alt`). Tests: `chat/model/tests.rs` (`the_clients_own_commands`, `stop_at_rest_asks_the_backend_about_the_open_thread`, `an_error_on_the_feed_about_no_thread_is_said_once`, `alt_enter_that_arrives_in_two_pieces_is_a_new_line_not_a_submit`), `chat/escape.rs` tests.

## Python client

`/verbose` reports with "Transcript verbosity is on."; a feed error about no thread is a five second notice.

## Rust client

- `/verbose` and `/verbose status` report the state in this client's words (`Verbose is on: thinking is shown in full.`), as an answer under the typed line; `on` and `off` set it and answer the same.
- A key that follows an Escape within its 50 ms wait is that key with Alt (Escape then Enter is a new line), since that is what a terminal sending Alt as an Escape prefix means.
- A feed error about no thread is one transcript line, said once.

## Why

Each says the state in this client's own words or reads the keys as a terminal means them; none hides something Python shows.
