# D01: commands forwarded as typed

- **Area:** Commands
- **Status:** planned
- **State:** Not built; milestone 3. Today the chat session forwards no command: a `/` line other than the client's own (`/help`, `/stop`, `/redraw`, `/verbose`, `/exit`, `/quit`) stays in the composer with a notice (`nym-cli` `chat/model.rs` `Line::of`; test `chat_pty.rs` `a_command_this_build_does_not_own_is_not_sent_and_stays_in_the_composer`).

## Python client

Line re-composed after shell-style split.

## Rust client

Forwarded as typed.

## Why

Fidelity; verbatim arguments.
