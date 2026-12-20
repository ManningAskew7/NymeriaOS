# D107: Ctrl+C withdraws a request that is only queued behind another turn

- **Area:** Queue
- **Status:** implemented
- **State:** Milestone 4 (plan decision 4). The session (lane B) carries out the machine's withdrawal: `nym-cli` `chat/model/steer.rs` (`withdrawn`), `chat/mod.rs` (`Effect::Withdraw`, `Report::Withdrawn`); tests `chat/model/tests/steering.rs` (`a_stop_while_the_own_request_waits_behind_another_turn_takes_it_back`, `stop_and_leave_through_a_withdrawal_leaves_once_it_is_answered`, `stop_and_leave_sends_the_stop_a_request_that_left_the_queue_still_needs`). The machine: `nym-core` `steering/mod.rs` (`stop_asked`, `own_withdrawn`, `turn_event` for `prompt_queued`, `prompt_injected` and `turn_started`, `stop_wanted()`). Tests: `steering/tests.rs` (`a_stop_while_this_clients_request_is_only_queued_withdraws_it`, `a_queued_request_that_left_the_queue_and_took_the_thread_is_stopped`, `a_stop_after_the_turn_ahead_picked_the_request_up_stops_the_thread`, `a_wanted_stop_is_known_until_it_is_sent_or_can_no_longer_be`); queue script `queued-only-request-withdrawn` (Rust only).

## Python client

Ctrl+C, Escape or `/stop` always asks the backend to stop the thread. When this client's request is only queued behind another client's turn (its stream said `prompt_queued`, never `turn_started`), that stops the other client's turn, and the stop's answer returns every queued prompt.

## Rust client

While the turn on screen's own request is only queued, a stop withdraws that request instead, from the thread whose queue holds it (`queue_thread_id`, so a request an `@thread` mention dispatched is withdrawn where it waits). The other turn keeps running. Withdrawn: the request and what waited behind it come back to the composer ("Taken back out of the queue; 2 messages returned to the composer. The turn ahead of it keeps running."). Already left the queue: if it took the thread the stop goes out at once; otherwise it is sent the moment its turn starts, unless the turn ahead picked the request up first or the turn ended (a request an `@thread` mention dispatched starts no turn here, so nothing is left to send). "Stop it and leave" (D16) waits for that stop. Unreachable: a warning says it is still queued. Repeats while the withdrawal is out are swallowed.

## Why

The user asked to stop their own message, not someone else's turn. Withdrawing by id touches only what this client sent.
