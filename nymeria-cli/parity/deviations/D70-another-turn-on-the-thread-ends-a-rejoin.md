# D70: another turn on the thread ends a rejoin at once

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `turn.rs` (`Rejoin::status`). Tests: `nym-core/tests/turn_protocol.rs` (`another_turn_holding_the_thread_ends_the_rejoin_at_once`, `a_busy_thread_that_names_no_turn_is_waited_on`), `turn_io.rs` (`another_turn_holding_the_thread_ends_the_rejoin_after_one_check`).

## Python client

When the thread's status names a turn other than the one being recovered, the loop waits and asks again, up to twenty checks (about four minutes), then reports the turn lost (`transport/api.py:497-554`).

## Rust client

The turn is reported lost at that first status. A busy thread whose status names no turn is still waited on, as before.

## Why

The server keeps one turn's events per thread and replaces them when the next turn begins, and it refuses a rejoin for any other turn id. Once another turn is named, waiting can only end the same way, with the prompt blocked meanwhile.
