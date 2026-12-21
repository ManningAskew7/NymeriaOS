# D25: background turns update usage

- **Area:** State
- **Status:** implemented
- **State:** Milestone 5, lane B, with D06: an attached turn's events are reduced as an own turn's (`nym-cli` `chat/model/watching.rs` `watched_event`). Tests: `chat/model/tests/watching.rs` (`w1_a_scheduled_task_is_drawn_once_from_its_stream_behind_its_marker`: context, usage and the turn's time; `w13_a_turn_found_when_the_feed_came_back_is_drawn_after_reading_the_thread_again`: the time of a turn drawn with no stand-in).

## Python client

The context bar moves with a background turn's `context_usage` on the feed; session usage never changes for it (the feed carries no `done` for a background turn).

## Rust client

A turn this client did not start ends with its stream's `done`, which updates the context bar, the session's usage and the turn's time, as an own turn's does. A turn drawn from the feed (D06's fallback) ends with `task_completed` and adds no usage.

## Why

Follows from D06: the attached stream carries the turn's `done`.
