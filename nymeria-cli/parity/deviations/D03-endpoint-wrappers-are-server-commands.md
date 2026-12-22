# D03: endpoint wrappers are server commands

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3. The wrapper spellings are forwarded as any server command is (`nym-core` `command/route.rs`; fixture `conformance/cli/commands/exchanges.json` `endpoint-wrapper`; tests `nym-core/tests/command_route.rs` `every_recorded_exchange_routes_as_its_fixture_says`, `server_commands_and_unknown_words_are_forwarded`), and the slash panel lists no wrapper the catalog does not list (`nym-core/tests/command_panel.rs`). The session forwards every server command since milestone 3 (`nym-cli` `chat/model/commands.rs`). Server side: six of the Python client's wrappers became server commands in `6b5fc20b` (`/thread history` and its alias `/history`, `/model show`, `/tools search`, `/triggers create|edit|test`); four more in `691362d3` (`/tools test`, the `/tools defaults` family, and `/model available` as an alias of `/model list [provider]`). Two are left: matrix rows SC22 (`/model set`, backlog #590) and SC29 (`/mcp add`, #745).

## Python client

Three commands still call REST endpoints from the client instead of the server's command path: `/model set` (`PATCH /threads/{id}/config`), `/model available [provider]` (`GET /models/available`) and `/mcp add`, whose install the route now refuses (`commands/model.py`, `mcp.py`). Its `/tools defaults` and `/tools test` wrappers are still in `commands/tools.py`, but since `691362d3` the server lists those commands, so the typed line goes to the server and the wrappers are reached only against an older backend.

## Rust client

No command is carried out in the client by calling an endpoint: every spelling the client does not own goes to `POST /commands/execute` as typed, and what it does is the server's. Where the server has no such command yet, its answer says so.

## Why

One implementation for all surfaces: a command the server owns behaves the same in every client, and a fix lands once.
