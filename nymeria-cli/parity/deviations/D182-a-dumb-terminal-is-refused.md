# D182: a dumb or unset `TERM` is refused before anything is drawn

- **Area:** Modes
- **Status:** implemented
- **State:** Milestone 7. `nym-term` `caps.rs` (`unusable`), `nym-cli` `app.rs` (`check_terminal`, called by the session and by the hidden `nym demo`). Tests: `caps.rs` (`a_dumb_or_unset_term_cannot_draw_the_session`), `tests/session_pty.rs` (`a_dumb_or_unset_terminal_is_refused_before_anything_is_drawn`, `a_launch_without_a_terminal_says_that_whatever_term_is`), `tests/demo_pty.rs` (`the_demo_checks_the_terminal_as_the_session_does`).

## Python client

`capabilities.py` (`_term_is_usable`, `resolve_renderer_mode`, lines 268 to 300): with `TERM` set to `dumb`, or empty off Windows, `--renderer auto` picks the plain renderer, a line-by-line REPL with no footer, and the session goes on there. `--renderer rich` is taken at its word and draws the full session on such a terminal too.

## Rust client

The interactive session is not started. One line on standard error names why and what works, and the launch ends with exit 2, a usage error:

- ``Error: TERM is dumb, so the interactive session cannot be drawn here. `nym -m TEXT` sends one message and `nym list` lists the threads.``
- ``Error: TERM is not set, so the interactive session cannot be drawn here. Try `TERM=xterm-256color nym`, or `nym -m TEXT` to send one message.`` An unset variable says nothing against the terminal, so this one names the way in.

Nothing is written to the terminal before it: no mode is switched and no request is made. On Windows an empty `TERM` is normal and is not refused. `nym -m` and `nym list` run as usual. The standard streams are looked at first: without a terminal there the launch says that, and exits 1 (MD02).

## Why

This client has one engine and no plain renderer (MD02 drops the plain REPL with `--renderer`). On a terminal that takes no escape sequences every frame would show as text, so the honest answer is to say so at once and point at the two modes that print plain text. There is no flag to insist with; setting `TERM` for the launch does that.
