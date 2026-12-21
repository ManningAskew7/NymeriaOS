# D165: a one-shot's errors go to standard error, plainly

- **Area:** One-shot
- **Status:** implemented
- **State:** `nym-cli` `oneshot.rs` (`run`, the setup block) and `app.rs` (`fail`, which writes `Error: <reason>` through `stdio::err_line`). Tests: `tests/modes.rs` (`a_thread_that_does_not_resolve_ends_the_run_before_anything_is_sent`, `an_empty_message_is_an_error_and_nothing_is_asked`).

## Python client

A `-r` or `-c` that does not resolve (`No thread matching 'zzz'.`, an ambiguity, a failed listing) is shown by `_render_startup_error` (`app.py` lines 1860 to 1869). In a one-shot no REPL capabilities exist yet, so the terminal is probed: with standard input and output both terminals the renderer is `rich`, and the error is printed in red through the Rich console, on standard output. Piped, it goes to standard error as `Error: ...`. The run exits 1 either way.

## Rust client

Every error of a one-shot is one plain line, `Error: <reason>`, on standard error, whether or not standard output is a terminal, and the run exits 1. Standard output carries only the reply.

## Why

Standard output is the reply. A script that reads it, or a terminal user who pipes it later, must never find an error in its place, and where an error goes should not depend on whether anyone is watching.
