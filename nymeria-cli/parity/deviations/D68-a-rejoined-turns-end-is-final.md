# D68: rejoining a lost turn ends with the turn's end

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `turn.rs` (`Rejoin`); `nym-cli` `turn_io.rs`. Tests: `nym-core/tests/turn_protocol.rs` (`the_turns_end_finishes_the_rejoin_however_its_stream_then_ends`, `twenty_status_checks_without_the_turn_give_it_up_with_no_wait_after_the_last`, `events_after_the_cursor_are_shown_once_and_advance_it`), `turn_io.rs` (`the_turns_end_is_final_however_its_rejoin_stream_then_ends`).

## Python client

The recovery loop (`transport/api.py::_recover_interrupted_turn`) marks a rejoin "finished" when the turn's `done` or `error` arrives, but a connection failure after that resets the outcome and the loop rejoins again. The turn's buffer has nothing after its end, so the next attach ends without one and the finished turn is reported lost: `turn_lost` printed under a complete reply. After its twentieth failed status check it also waits up to 15 seconds more before giving up. Replayed payloads are trusted to come after the cursor.

## Rust client

- Once a rejoin stream has delivered the turn's `done` or `error`, the turn is over, however that stream then ends.
- `turn_lost` comes right after the twentieth failed status check, without a last wait (about 236 seconds in all, not 251).
- A replayed payload whose `seq` is at or before the last one shown is dropped, should a server ever send one.

## Why

A terminal cannot unprint, so a spurious "lost" under a finished reply, or a payload shown twice, stays in the scrollback. The wait after the last attempt changes nothing but how long the user waits for the verdict.
