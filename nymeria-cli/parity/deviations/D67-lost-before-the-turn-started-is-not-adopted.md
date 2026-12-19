# D67: a stream lost before its turn was named is not rejoined

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `turn.rs` (`Rejoin::begin` with no turn id, `TURN_UNCONFIRMED_MESSAGE`); `nym-cli` `turn_io.rs`, used by the chat session and the one-shot. Tests: `nym-core/tests/turn_protocol.rs` (`a_stream_lost_before_the_turn_was_named_is_never_rejoined`), `turn_io.rs` (`a_stream_lost_before_its_turn_was_named_is_never_rejoined`), `nym-cli/tests/modes.rs` (`a_stream_lost_before_the_turn_was_named_says_where_the_reply_will_be`).

## Python client

When the `POST /chat` connection drops before the `turn_started` frame arrived, the client does not know which turn its message started, and its recovery loop then treats any turn the thread's status shows as its own (`transport/api.py`, `turn_matches` with no turn id). It attaches to that turn from the start and prints it as the reply.

## Rust client

No rejoin is attempted. The turn ends with one `turn_lost` error saying the connection dropped before the backend named the turn, that the backend took the message (it starts the turn before it answers the request), and to check the thread's history for the reply before sending it again. No status check, no attach.

A message the server only queued behind another turn (`prompt_queued`, no turn of its own) is a different case: the server keeps it whatever becomes of the connection, so a dropped stream just ends the request, with the session's usual line that the message is queued (`turn_protocol.rs` `a_queued_request_whose_stream_drops_is_over_and_is_not_called_lost`).

## Why

Without the turn id the client cannot tell its own turn from someone else's: another client's turn, or a scheduled task, may hold the thread. Adopting it prints another turn as the reply to this message, which a terminal cannot take back. The request carries no correlation id today; PLAN 4.8 names the backend slice (an echoed `client_request_id`) that would let the client adopt safely.
