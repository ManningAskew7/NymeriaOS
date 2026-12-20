# D106: a thread switch lets messages sent into the turn left go

- **Area:** Queue
- **Status:** implemented
- **State:** Milestone 4. The session (lane B) tells the machine at the switch's open and lets the streams go: `nym-cli` `chat/model/commands.rs` (`thread_opened`), `chat/model/steer.rs` (`steer_thread`, `let_go`, `steered_update`); tests `chat/model/tests/steering.rs` (`a_switch_lets_messages_sent_into_the_turn_go_once_they_reached_the_server`, `what_waited_for_the_thread_left_comes_back_and_never_starts_on_the_way`, `a_message_refused_before_a_switch_lands_comes_back_once`). The machine: `nym-core` `steering/mod.rs` (`thread_switched`, `withdrawn_after_switch`, `stop_answered` for stale stops). Tests: `steering/tests.rs` (`a_thread_switch_returns_what_waited_and_lets_sent_messages_go`, `a_withdrawal_answered_after_a_switch_still_returns_its_text`, `a_stop_answered_after_a_switch_still_returns_what_it_took`, `a_switch_during_a_recall_returns_what_the_recall_had_gathered`, `a_message_back_in_the_composer_is_not_let_go_by_a_switch`); queue script `thread-switch-with-messages-outstanding` (`rust` values).

## Python client

A switch changes the session's thread and stops following a background turn; the steering queue is not told (`app.py` `_dispatch_repl_action`). Messages sent into the turn left stay in the queued panel of the new thread, and what waits locally is later sent to the new thread, although it was typed for the old one.

## Rust client

- Messages waiting in this client come back to the composer, as D95 already does for the interim queue.
- Messages already sent into the turn left stay queued with that turn on the server: the client stops following their streams (a request still on its way first reaches the server, as D95's turn left does; one that never left comes back to the composer with a line naming its thread), takes them off the panel, and says so ("1 queued message stays with the turn on the thread left; its reply will be in that thread."). One that already came back to the composer is not let go with them, so it never comes back a second time.
- What a stop or a withdrawal asked before the switch takes out of a queue still comes back to the composer when its answer arrives, with a warning. This refines D95's "a stop asked for the thread left changes nothing": it still stops nothing on the new thread, but it does not drop text the server took out of a queue for this user.
- What Down had already gathered comes back at the switch.

## Why

A message sent into the running turn is the server's now: withdrawing it on a switch could race the turn's pickup, and showing it on the new thread's panel is false. Text the server hands back belongs in the composer whatever thread is open; dropping it would lose what the user typed.
