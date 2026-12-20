# D03: endpoint wrappers are server commands

- **Area:** Commands
- **Status:** planned
- **State:** Routing built (milestone 3): `/model set` and the other wrapper spellings are forwarded (`nym-core` `command/route.rs`; fixture `conformance/cli/commands/exchanges.json` `endpoint-wrapper`), and the slash panel does not list the wrappers (`nym-core/tests/command_panel.rs`). The server commands themselves come with backend slice P5. Today `nym list` is the one command the session forwards (D63).

## Python client

11 endpoint wrappers implemented client-side.

## Rust client

Server commands.

## Why

One implementation for all surfaces.
