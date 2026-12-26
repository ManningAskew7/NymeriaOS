# D138: the thread's status is read at moments, never polled

- **Area:** Background turns
- **Status:** implemented
- **State:** Milestone 5, lane A (`nym-core` `watch/`: `Effect::Look`, `LOOK_DELAYS`) and lane B (`nym-cli` `chat/loader.rs`: the status beside the history; `chat/watch_io.rs` `read_status`, a lookup's delay slept off the loop). Tests: `watch/tests.rs` (`the_first_feed_up_after_the_launch_read_looks_once`, `a_history_ending_unanswered_at_open_is_looked_at_again_until_its_turn_appears`, `a_history_ending_at_a_message_the_status_says_was_answered_is_not_looked_at_again`), `chat/model/tests/watching.rs` (`w5_a_message_whose_turn_is_not_there_yet_is_looked_for_again_and_drawn_or_let_be`, `w13_the_feed_back_looks_once_at_rest_and_not_with_an_own_turn_on_screen`), `tests/watch_pty.rs` (`w2_another_devices_message_is_shown_then_its_turn_is_drawn_live_once`: three status reads, the open's, the feed's first connection's and the message's, and none at rest).

## Python client

The thread's status is read only while rejoining a lost stream (`transport/api.py`); a turn this client did not start is known from the feed alone. (The desktop app reads it every five seconds.)

## Rust client

The status is read when a thread is opened (beside its history), once when the feed first connects (for what started between that read and the feed listening), when the feed comes back after a loss with nothing on screen, and on the feed's `task_started`, `message_added` (another device's message, looked for again after 0.4, 1 and 2 seconds until its turn shows) and turn output with nothing on screen. A thread opened on a message with no answer and no turn named in its status is read again after 0.4, 1 and 2 seconds, until its turn shows. Never on a timer (what the bar shows is, once a minute: D199). What a lost feed hid is found when it comes back.

## Why

The status names the turn to attach (D06) and the message it answers, which the feed does not. A terminal at rest does not ask for it.
