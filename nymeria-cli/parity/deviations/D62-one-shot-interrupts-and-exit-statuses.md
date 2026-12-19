# D62: one-shot interrupts and exit statuses

- **Area:** One-shot
- **Status:** implemented
- **State:** Built and tested in milestone 1 (`nym-cli` `oneshot.rs`, `tests/modes.rs`); since milestone 2 the one-shot runs through the shared turn driver (`turn_io.rs`) and rejoins a lost stream.

## Python client

`-m` has no interrupt handling: Ctrl+C ends the client with Python's own interrupt while the turn keeps running on the server, and the JSON output just stops. A reader that closes the pipe ends it with an unhandled broken-pipe error.

## Rust client

- Ctrl+C asks the backend to stop the turn, then waits up to 5 seconds for the stream to end so the output closes properly. If the server sends no ending, a `cancelled` error and a `done` are written. A second Ctrl+C leaves at once. Exit status 130.
- Any other ending signal leaves the turn running and writes a `client_terminated` error and a `done`. Exit status 128 plus the signal number.
- A stream lost mid-turn is rejoined from the last event shown, and the output is the same as an uninterrupted run. `turn_lost` is reported only when the turn cannot be rejoined (D67, D68). A refused request is `api_auth_error` (401, 403, 404) or `api_transport_error`.
- Ctrl+C before the stream has opened takes the same path as after: the stop is sent, and when the backend does not confirm it in time a warning says the turn may still be running.
- A closed output pipe ends the run quietly with status 141, as a shell tool does.
- Exit status 1 when the turn failed, 0 otherwise.

## Why

A script that interrupts a one-shot expects the work to stop, and a JSON consumer needs a last line it can rely on. The statuses follow shell convention so callers can tell an interrupt from a failure.
