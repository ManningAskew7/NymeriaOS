# D69: a rejoin is said

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `turn_io.rs` (`TurnUpdate::Rejoining`, `Rejoined`), shown by `chat/model/turn.rs` `turn`. Tests: `chat/model/tests.rs` (`a_lost_stream_shows_until_it_is_rejoined`), `tests/chat_pty.rs` (`a_dropped_stream_is_rejoined_with_nothing_lost_or_printed_twice`).

## Python client

While it recovers a lost stream the client shows nothing: the reply simply stops growing until replayed events flow again (`transport/api.py`, the recovery loop).

## Rust client

The status bar says "Connection lost, rejoining the turn..." from the moment the stream is lost until a rejoin stream opens, then "Rejoined the turn." for a few seconds. The one-shot (`-m`) stays silent, as Python's does: its output is the reply only.

## Why

A reply that stops mid-sentence with a working prompt under it reads as a hung model. The wait can last minutes; the user should know what it is.
