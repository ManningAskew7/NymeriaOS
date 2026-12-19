# D78: small differences of the chat session

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `chat/model.rs` (`Line::of`, `feed_event`), `chat/escape.rs` (`with_alt`). Tests: `chat/model/tests.rs` (`the_clients_own_commands`, `stop_at_rest_asks_the_backend_about_the_open_thread`, `a_background_turn_on_the_open_thread_is_said_and_its_output_is_not_drawn`, `an_error_on_the_feed_about_no_thread_is_said_once`, `alt_enter_that_arrives_in_two_pieces_is_a_new_line_not_a_submit`), `chat/escape.rs` tests.

## Python client

`/verbose` reports with "Transcript verbosity is on."; a feed error about no thread is a five second notice; turns the client did not start are drawn live from the feed; a message queued during a turn is listed in a panel.

## Rust client

- `/verbose` and `/verbose status` report the state in this client's words ("Verbose is on: reasoning is shown in full."); `on` and `off` set it.
- A key that follows an Escape within its 50 ms wait is that key with Alt (Escape then Enter is a new line), since that is what a terminal sending Alt as an Escape prefix means.
- A turn this client did not start on the open thread is announced by two transcript lines (started, finished or failed) and not drawn until milestone 5 (D06). `/stop` at rest stops it, as in Python.
- A feed error about no thread is one transcript line, said once.
- A message queued during a turn shows as "Queued (N waiting)" in the bar and in the `queued` segment; the panel arrives with milestone 4.

## Why

Each is the smallest honest form of the behavior until the milestone that builds it fully; none hides something Python shows without saying so.
