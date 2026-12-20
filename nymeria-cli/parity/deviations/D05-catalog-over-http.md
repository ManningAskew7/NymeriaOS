# D05: catalog over http

- **Area:** Catalog
- **Status:** implemented
- **State:** Milestone 3. `nym-protocol` `client.rs` (`Client::commands`, acting user as every call), `nym-core` `command/catalog.rs` (`Catalog::new`), `nym-cli` `chat/model/commands.rs` (`fetch_catalog`: once connected, and again after a forwarded command whose result's `command` starts with `alias`; `catalog_fetched`: a failed fetch keeps the catalog held, a catalog over `MAX_CATALOG_ENTRIES` is refused; `retry_catalog`: a failed fetch is asked again when the slash panel shows an empty catalog, at most every five seconds). Fixtures `conformance/cli/commands/catalog-admin.json` and `catalog-user.json`; tests `nym-protocol/tests/commands.rs`, `nym-core/tests/command_catalog.rs` (`a_non_admin_catalog_holds_only_what_it_may_run`), `nym-cli` `chat/model/tests/commands.rs` (`a_non_admin_catalog_lists_only_what_that_account_may_run`, `an_alias_command_fetches_the_catalog_again_and_its_alias_routes_at_once`), `tests/commands_pty.rs` (`an_alias_made_in_the_session_is_offered_and_runs_at_once`), `chat/model/tests/crossings.rs` (`a_failed_catalog_fetch_is_tried_again_when_the_panel_opens_later`, `a_failed_catalog_fetch_is_tried_again_not_more_than_every_few_seconds`, `a_catalog_over_the_cap_is_refused_said_once_and_not_kept`), `nym-core/tests/command_catalog.rs` (`building_a_catalog_grows_in_step_with_its_size`).

## Python client

In-process read, admin forced.

## Rust client

HTTP, role-aware. A fetch that failed is tried again later, when the slash panel shows no server catalog (at most every five seconds). A catalog of more than 2,000 entries (`MAX_CATALOG_ENTRIES`) is refused: said once in a notice, not kept, not asked for again by the panel; the panel keeps what it had (the client's own rows at least). Building the catalog takes one pass over it.

## Why

Correctness, no Python dependency. The client builds the catalog on its session loop (a cached one before the first frame), so a broken or hostile backend must not be able to stall the session with an enormous one.
