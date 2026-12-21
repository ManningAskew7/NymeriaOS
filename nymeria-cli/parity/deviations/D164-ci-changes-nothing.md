# D164: `CI` changes nothing

- **Area:** Modes
- **Status:** implemented (no test)
- **State:** `CI` is read nowhere in `nymeria-cli/crates`. The mode is chosen from the standard streams alone (`nym-cli` `chat/mod.rs` `session`: a terminal on standard input and output, else the message naming `-m`). Tests of that rule: `tests/session_pty.rs` (`with_its_output_piped_or_its_input_not_a_terminal_it_says_so`); none sets `CI`.

## Python client

`capabilities.py` reads `CI` (line 146, truthy unless empty, `0`, `false`, `no` or `off`). With it set, `--renderer auto` picks the plain REPL even on a terminal (`resolve_renderer_mode`, line 270), and the session counts as not interactive, so there is no animation.

## Rust client

`CI` is not read. On a terminal the interactive session runs as anywhere else; with standard input or output not a terminal, the launch says it needs one and names `-m` (MD02).

## Why

A terminal is a terminal: a developer who exports `CI` in a shell (or a test runner that sets it for its children) gets the same client as everyone else. A CI job has no terminal, and that case is already decided by the streams.
