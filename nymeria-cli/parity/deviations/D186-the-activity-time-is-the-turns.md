# D186: the time beside the activity is the turn's, in every phase

- **Area:** Status bar
- **Status:** implemented
- **State:** Milestone 2; recorded in milestone 7. `nym-cli` `chat/model.rs` (`activity`), `nym-render` `status.rs` (`Activity::Working`). Tests: `chat/model/tests.rs` (`a_message_left_queued_behind_another_turn_says_where_its_reply_will_be`, `a_turn_waiting_for_a_lock_nobody_is_named_for_says_only_that_it_waits`).

## Python client

`rendering/indicator.py` (`activity_state_from_ui_state`) counts from where the state shown began: waiting for the thread's lock from the `queued` event, a compaction from its `compacting` event, and a reply's phases from the start of the reply. A turn that compacts midway opens a new reply, so its time starts again at zero.

## Rust client

The time counts from when the message was sent, whatever the turn is doing: waiting, compacting or replying. The summary line under the turn shows the same count at its end.

## Why

One number that only grows answers the question a waiting user has (how long has this been going), and it is the number the summary line ends on. A count that falls back to zero reads as if the turn had started again.
