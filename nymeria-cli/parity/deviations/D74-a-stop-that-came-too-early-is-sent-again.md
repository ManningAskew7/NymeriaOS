# D74: a stop that came too early is sent again

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 2; since milestone 4 lane B the stop is the steering machine's and the re-send the session's: `nym-cli` `chat/model/steer.rs` (`stopped`: `late_stop`, `saw_event`), `oneshot.rs` (`Stopping::early`). Tests: `chat/model/tests.rs` (`a_stop_that_came_before_the_turn_began_is_sent_again_when_it_begins`, `a_stop_answered_idle_after_the_turn_showed_itself_is_not_repeated`), `tests/modes.rs` (`a_stop_that_came_before_the_turn_began_is_asked_again_once_the_turn_shows`, `a_stop_that_found_nothing_to_stop_is_not_taken_for_a_stopped_turn`).

## Python client

A stop the backend answers with "nothing is running" is final, also when this client's message was sent a moment earlier and its turn has not begun (`repl_runtime.py:2468-2476`). The turn then runs to its end.

## Rust client

When the answer is "nothing is running" (or the request failed) and the client's own turn has not shown an event yet, the stop is sent once more at the turn's first event. In the one-shot, a turn that never shows within the wait ends with the warning that it may still be running, not with a plain "Interrupted".

## Why

The user pressed stop on a message they had just sent. The server starts a turn a moment after it accepts the message, so an early stop finds nothing; honoring it late is what was asked for.
