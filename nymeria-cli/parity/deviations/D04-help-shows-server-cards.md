# D04: help shows server cards

- **Area:** Commands
- **Status:** planned
- **State:** Partly built (milestone 3): `/help` and `/h` route to the client (`nym-core` `command/route.rs`, `Owned::Help`), and the client's own commands carry the server's `/help` category each is listed under (`command/owned.rs` `OWNED`). Showing the server's cards with those entries added is the session lane's. Today `/help` prints only the client's own short help (`nym-cli` `chat/model.rs` `HELP`).

## Python client

Local `/help` shadows server help.

## Rust client

Server cards plus local entries.

## Why

Reachability.
