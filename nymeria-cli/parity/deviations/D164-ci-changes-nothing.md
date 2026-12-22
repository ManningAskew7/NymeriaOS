# D164: `CI` changes nothing

- **Area:** Modes
- **Status:** implemented (no test)
- **State:** `CI` is read nowhere in `nymeria-cli/crates`. Whether a session can be drawn is decided from the standard streams and then `TERM` (`nym-cli` `app.rs` `check_terminal`). Tests of that rule: `tests/session_pty.rs` (`with_its_output_piped_or_its_input_not_a_terminal_it_says_so`, `a_launch_without_a_terminal_says_that_whatever_term_is`); none sets `CI`.

## Python client

`capabilities.py` reads `CI` (line 146, truthy unless empty, `0`, `false`, `no` or `off`). With it set, `--renderer auto` picks the plain REPL even on a terminal (`resolve_renderer_mode`, line 270), and the session counts as not interactive, so there is no animation.

## Rust client

`CI` is not read. On a terminal the interactive session runs as anywhere else. With standard input or output not a terminal, the launch says it needs one, names `-m` and exits 1 (MD02), whatever `TERM` is; only on a terminal does a `dumb` or unset `TERM` matter (D182).

## Why

A terminal is a terminal: a developer who exports `CI` in a shell (or a test runner that sets it for its children) gets the same client as everyone else. A CI job has no terminal, and that case is already decided by the streams, before anything else is looked at.
