# D136: Ctrl+C stops a turn this client did not start, and typing steers it

- **Area:** Background turns
- **Status:** implemented
- **State:** Milestone 5, lane B. `nym-core` `steering/mod.rs` (`Steering::watched`, `watched_ended`: a screen that holds the thread with no message of this client's), `nym-cli` `chat/model/watching.rs` (`attach`, `steer_watched`, `watched_over`, `forget_watched`). Tests: `steering/tests.rs` (`w11_a_plain_message_typed_during_a_watched_turn_is_sent_into_it_and_listed`, `w11_a_message_with_files_waits_for_the_watched_turn_to_end_then_starts_its_own`, `w11_ctrl_c_during_a_watched_turn_asks_one_stop_for_its_thread`, `a_watched_turn_under_an_own_turn_changes_nothing_and_its_end_leaves_the_own_turn_running`), `chat/model/tests/watching.rs` (`w11_a_plain_message_typed_during_a_watched_turn_is_sent_into_it_and_listed`, `w11_a_message_with_a_leading_at_waits_until_the_watched_turn_ends`, `w11_ctrl_c_during_a_watched_turn_asks_one_stop_and_leaving_never_asks`, `w11_retry_undo_and_login_wait_for_a_watched_turn_as_for_an_own_one`, `w3_a_turn_whose_message_the_first_read_missed_is_drawn_after_reading_once_more`, `w13_a_turn_found_when_the_feed_came_back_is_drawn_after_reading_the_thread_again`), `tests/watch_pty.rs` (`w11_a_message_typed_during_a_watched_turn_goes_into_it_and_ctrl_c_asks_one_stop`).

## Python client

A message typed during a background turn is sent into it (`note_turn_started` tells the steering queue), but Ctrl+C has no turn to stop: only `/stop` stops a turn the client did not start (#654 gap 2).

## Rust client

- While a turn this client did not start is drawn, Ctrl+C asks the backend to stop it, once, as for an own turn, and what the stop hands back returns to the composer. The bar shows a turn running.
- A plain message is sent into it and listed in the queued panel; one with files or a leading `@` waits for it to end and then starts a turn of its own. A message typed while the thread was still loading waits, and goes into the turn found.
- `/retry`, `/undo` and `/login` wait for it, as for an own turn.
- A turn that is only said, not drawn (D06), is not on screen: a message typed then starts a turn of its own, queued behind it (D107), and Ctrl+C there is the queued request's.

## Why

On screen, a turn started elsewhere looks and behaves like any other: the key that stops a turn stops the one the user is watching.
