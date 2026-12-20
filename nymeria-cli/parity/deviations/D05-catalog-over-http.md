# D05: catalog over http

- **Area:** Catalog
- **Status:** implemented
- **State:** Milestone 3. `nym-protocol` `client.rs` (`Client::commands`, acting user as every call), `nym-core` `command/catalog.rs` (`Catalog::new`), `nym-cli` `chat/model/commands.rs` (`fetch_catalog`: once connected, and again after a forwarded command whose result's `command` starts with `alias`; a failed fetch keeps the catalog held). Fixtures `conformance/cli/commands/catalog-admin.json` and `catalog-user.json`; tests `nym-protocol/tests/commands.rs`, `nym-core/tests/command_catalog.rs` (`a_non_admin_catalog_holds_only_what_it_may_run`), `nym-cli` `chat/model/tests/commands.rs` (`a_non_admin_catalog_lists_only_what_that_account_may_run`, `an_alias_command_fetches_the_catalog_again_and_its_alias_routes_at_once`), `tests/commands_pty.rs` (`an_alias_made_in_the_session_is_offered_and_runs_at_once`).

## Python client

In-process read, admin forced.

## Rust client

HTTP, role-aware.

## Why

Correctness, no Python dependency.
