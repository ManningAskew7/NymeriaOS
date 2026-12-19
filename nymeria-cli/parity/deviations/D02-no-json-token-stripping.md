# D02: no json token stripping

- **Area:** Commands
- **Status:** planned
- **State:** Not built; milestone 3. There is no `--command` runner yet, and the chat session forwards no command line.

## Python client

`--json` token stripped anywhere.

## Rust client

No token scanning; `--command --json` runner.

## Why

Correctness.
