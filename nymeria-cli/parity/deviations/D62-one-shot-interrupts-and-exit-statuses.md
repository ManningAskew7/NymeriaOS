# D62: one-shot interrupts and exit statuses

- **Area:** One-shot
- **Status:** implemented
- **State:** Built and tested in milestone 1 (`nym-cli` `oneshot.rs`, `tests/modes.rs`); since milestone 2 the one-shot runs through the shared turn driver (`turn_io.rs`) and rejoins a lost stream. The withdrawal of a queued message since the milestone 5 review fixes (lane P): tests `ctrl_c_while_the_message_is_only_queued_takes_it_back_and_leaves_the_turn_ahead`, `a_withdrawal_that_failed_warns_that_the_message_may_still_run`, and `oneshot.rs` unit test `a_stop_whose_request_died_in_this_client_says_so_rather_than_blaming_the_backend`.

## Python client

`-m` has no interrupt handling: Ctrl+C ends the client with Python's own interrupt while the turn keeps running on the server, and the JSON output just stops. A reader that closes the pipe ends it with an unhandled broken-pipe error.

## Rust client

- Ctrl+C asks the backend to stop the turn, then waits up to 5 seconds for the stream to end so the output closes properly. If the server sends no ending, a `cancelled` error and a `done` are written. A second Ctrl+C leaves at once. Exit status 130.
- Any other ending signal leaves the turn running and writes a `client_terminated` error and a `done`. Exit status 128 plus the signal number.
- A stream lost mid-turn is rejoined from the last event shown, and the output is the same as an uninterrupted run. `turn_lost` is reported only when the turn cannot be rejoined (D67, D68). A refused request is `api_auth_error` (401, 403, 404) or `api_transport_error`.
- Ctrl+C before the stream has opened takes the same path as after: the stop is sent, and when the backend does not confirm it in time a warning says the turn may still be running.
- Ctrl+C while the message is only queued behind another turn (its stream said `prompt_queued`, and it has not taken the thread) takes it back out of the queue rather than stopping that turn (D107): `Taken back out of the queue before it ran; the turn ahead of it keeps running.` as a `cancelled` error, exit status 130. One that could not be taken back ends the run at once with a warning that it may still run.
- The warnings name what went wrong: the backend refused or could not be reached (its reason), did not confirm in time, or the stop request failed inside this client before any answer.
- A closed output pipe ends the run quietly with status 141, as a shell tool does. `nym list` does the same (`nym list | head` ends quietly with 141; `tests/modes.rs` `a_reader_that_went_away_ends_list_quietly_with_the_shell_status_for_it`), where Python's `list` ends with an unhandled broken-pipe error too.
- A reader that has stopped reading but is still there (`nym list | less`, never scrolled) does not hold up a signal to `nym list`: the command ends with 128 plus the signal (`tests/modes.rs` `a_signal_ends_list_while_its_reader_has_stopped_reading`). `-m` is still held up by one: a signal, the first Ctrl+C included, is acted on once that reader reads on or goes.
- Exit status 1 when the turn failed, 0 otherwise.

## Why

A script that interrupts a one-shot expects the work to stop, and a JSON consumer needs a last line it can rely on. The statuses follow shell convention so callers can tell an interrupt from a failure.
