# D02: no json token stripping

- **Area:** Commands
- **Status:** planned
- **State:** The forwarding half built, session wiring not (milestone 3, session lane): no token is scanned on the way out (`nym-protocol` `execute_command`; fixture `conformance/cli/commands/exchanges.json` `json-token`, tests `nym-protocol/tests/commands.rs`, `Nymeria/tests/test_cli_command_corpus.py`). There is no `--command` runner yet.

## Python client

`--json` token stripped anywhere.

## Rust client

No token scanning; `--command --json` runner.

## Why

Correctness.
