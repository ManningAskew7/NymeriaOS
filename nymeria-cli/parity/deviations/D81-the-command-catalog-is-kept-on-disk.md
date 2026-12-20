# D81: the command catalog is kept on disk

- **Area:** Catalog
- **Status:** implemented
- **State:** Milestone 3. `nym-cli` `catalog_cache.rs` (`CatalogCache`, `Key`), `chat/mod.rs` (read before the first frame, `Effect::SaveCatalog` after a fetch), `chat/model/commands.rs` (`use_cached_catalog`, `catalog_connected`, `catalog_fetched`). Tests: its unit tests (round trip, key mismatch, pairs kept, damaged and oversized files, owner-only mode, `saving_what_the_file_already_holds_writes_nothing`), `chat/model/tests/crossings.rs` (`a_cached_catalog_over_the_cap_is_left_unread`), `chat/model/tests/commands.rs` (`a_cached_catalog_works_before_the_connection_and_the_fetched_one_replaces_it`, `a_cached_catalog_of_another_user_or_backend_version_is_dropped`), `tests/commands_pty.rs` (`a_cached_catalog_opens_the_panel_before_the_backend_answers`).

## Python client

Reads the catalog at every launch, before the prompt opens (in process, or one request), and keeps nothing on disk.

## Rust client

Fetches the catalog in the background and keeps the last one for each backend address and acting user (`--user-id`, `default` when acting as nobody else), with the identity the backend named and its version, in `nym_catalog.json` beside `cli.json`, owner-only (up to four pairs, newest first). A launch reads the pair's catalog before the backend answers, so the slash panel works at once; once connected it is dropped if the backend names another identity or version, and the fetched catalog replaces it in any case. A fetched catalog the file already holds for that pair is not written again. An idle session repaints nothing for a fetch. A damaged or unexpected file is a miss, and so is a cached catalog of more entries than this client reads (D05).

## Why

PLAN 4.12: the panel is instant on launch and the launch never waits for the catalog. The file is private because it names the user's own aliases.
