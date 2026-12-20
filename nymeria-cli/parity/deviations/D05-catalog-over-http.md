# D05: catalog over http

- **Area:** Catalog
- **Status:** planned
- **State:** Request and reader built, session wiring not (milestone 3, session lane): `nym-protocol` `client.rs` (`Client::commands`, acting user as every call), `nym-core` `command/catalog.rs` (`Catalog::new`). Fixtures `conformance/cli/commands/catalog-admin.json` and `catalog-user.json`; tests `nym-protocol/tests/commands.rs`, `nym-core/tests/command_catalog.rs` (`a_non_admin_catalog_holds_only_what_it_may_run`).

## Python client

In-process read, admin forced.

## Rust client

HTTP, role-aware.

## Why

Correctness, no Python dependency.
