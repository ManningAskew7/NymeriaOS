# D182: a dumb or unset `TERM` is refused before anything is drawn

- **Area:** Modes
- **Status:** implemented
- **State:** Milestone 7. `nym-term` `caps.rs` (`unusable`), `nym-cli` `chat/mod.rs` (`run`), `app.rs` (`USAGE`). Tests: `caps.rs` (`a_dumb_or_unset_term_cannot_draw_the_session`), `tests/session_pty.rs` (`a_dumb_or_unset_terminal_is_refused_before_anything_is_drawn`).

## Python client

`capabilities.py` (`_term_is_usable`, `resolve_renderer_mode`, lines 268 to 300): with `TERM` set to `dumb`, or empty off Windows, `--renderer auto` picks the plain renderer, a line-by-line REPL with no footer, and the session goes on there.

## Rust client

The interactive session is not started. One line on standard error names why and what works on such a terminal: `Error: TERM is dumb, so the interactive session cannot be drawn here; nym -m TEXT sends one message and nym list lists the threads.` (`TERM is not set` for an empty one), and the launch ends with exit 2, a usage error. Nothing is written to the terminal before it: no mode is switched and no request is made. On Windows an empty `TERM` is normal and is not refused. `nym -m` and `nym list` run as usual.

## Why

This client has one engine and no plain renderer (MD02 drops the plain REPL with `--renderer`). On a terminal that takes no escape sequences every frame would show as text, so the honest answer is to say so at once and point at the two modes that print plain text.
