# D16: quit mid turn asks

- **Area:** Lifecycle
- **Status:** planned
- **State:** Not built; the question arrives with milestone 4. Today leaving during a turn (Ctrl+D, `/exit`, a signal) exits at once, leaves the turn running on the server, and prints a line saying so before the resume hint (`nym-cli` `chat/mod.rs` `run`; test `chat_pty.rs` `leaving_during_a_turn_restores_the_terminal_and_says_the_turn_goes_on`).

## Python client

Quit mid-turn leaves the turn running silently.

## Rust client

Ask once.

## Why

Surprise.
