# D02: no json token stripping

- **Area:** Commands
- **Status:** planned

## Python client

`--json` token stripped anywhere.

## Rust client

No token scanning; `--command --json` runner.

## Why

Correctness.
