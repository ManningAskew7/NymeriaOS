# D137: leaving during a turn started elsewhere never asks

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 5, lane B. `nym-cli` `chat/model/leave.rs` (`leave`, `farewell`, `WATCHED`). Tests: `chat/model/tests/watching.rs` (`w11_ctrl_c_during_a_watched_turn_asks_one_stop_and_leaving_never_asks`), `tests/watch_pty.rs` (`w11_leaving_during_a_watched_turn_never_asks_and_says_the_turn_runs_on`).

## Python client

Quitting never asks, whatever runs (D16), and prints nothing about a background turn.

## Rust client

Ctrl+D, `/exit` or a bare `exit`, `quit` or `q` while a turn this client did not start is drawn leaves at once, without the question of D16 (which is about the session's own turns), and nothing is stopped. The first line on the way out says "The turn started elsewhere is still running on the backend; its reply will be in the thread."; the lines about messages still queued on the backend follow as usual (D76).

## Why

The turn is not this session's to decide about: whoever started it may still want it. Saying that it runs on keeps the way out honest.
