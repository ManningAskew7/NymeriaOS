# D138: the thread's status is read at moments, never polled

- **Area:** Background turns
- **Status:** implemented
- **State:** Milestone 5, lane A (`nym-core` `watch/`: `Effect::Look`, `LOOK_DELAYS`) and lane B (`nym-cli` `chat/loader.rs`: the status beside the history; `chat/watch_io.rs` `read_status`, a lookup's delay slept off the loop). Tests: `watch/tests.rs`, `chat/model/tests/watching.rs` (`w5_a_message_whose_turn_is_not_there_yet_is_looked_for_again_and_drawn_or_let_be`, `w13_the_feed_back_looks_once_at_rest_and_not_with_an_own_turn_on_screen`), `tests/watch_pty.rs` (`w2_another_devices_message_is_shown_then_its_turn_is_drawn_live_once`: two status reads, the open's and the message's, and none at rest).

## Python client

The thread's status is read only while rejoining a lost stream (`transport/api.py`); a turn this client did not start is known from the feed alone. (The desktop app reads it every five seconds.)

## Rust client

The status is read when a thread is opened (beside its history), when the feed comes back after a loss with nothing on screen, and on the feed's `task_started`, `message_added` (another device's message, looked for again after 0.4, 1 and 2 seconds until its turn shows) and turn output with nothing on screen. Never on a timer: an idle session makes no request. What a lost feed hid is found when it comes back.

## Why

The status names the turn to attach (D06) and the message it answers, which the feed does not. A terminal at rest stays silent on the wire.
