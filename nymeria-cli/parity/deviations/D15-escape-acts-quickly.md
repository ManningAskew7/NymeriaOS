# D15: escape acts quickly

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `chat/escape.rs` (`EscapeFilter`, `ESCAPE_WAIT`); tests there (`a_lone_escape_is_released_after_the_wait_and_not_before`, `an_arrow_key_that_arrived_in_pieces_is_dropped_whole`) and `nym-cli/tests/chat_pty.rs` (`escape_stops_a_turn_and_an_arrow_key_that_arrived_in_pieces_does_not`).

## Python client

Escape stop delayed about 1 s.

## Rust client

A lone Escape is held for one fixed 50 ms wait, on every terminal, and then acts: it stops a running turn. If `[` or `O` follows inside the wait, the Escape was the start of a key whose bytes arrived in pieces (an arrow over a slow link): the whole sequence is dropped, so nothing is stopped and nothing is typed. Any other key inside the wait is handled and the Escape forgotten. Still to come: the wait is not configurable yet, and there is no instant path for terminals with unambiguous key reporting. The client pushes the kitty keyboard flags but never asks whether the terminal took them, so Escape waits the same 50 ms there too.

## Why

No cursor reports mid-turn; shorter chord wait.
