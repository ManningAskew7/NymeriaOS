# D81: the command catalog is kept on disk

- **Area:** Catalog
- **Status:** implemented
- **State:** Milestone 3. `nym-cli` `catalog_cache.rs` (`CatalogCache`, `Key`), `chat/mod.rs` (read before the first frame, `Effect::SaveCatalog` after a fetch), `chat/model/commands.rs` (`use_cached_catalog`, `catalog_connected`, `catalog_fetched`). Tests: its unit tests (round trip, key mismatch, pairs kept, damaged and oversized files, owner-only mode, `saving_what_the_file_already_holds_writes_nothing`), `chat/model/tests/crossings.rs` (`a_cached_catalog_over_the_cap_is_left_unread`), `chat/model/tests/commands.rs` (`a_cached_catalog_works_before_the_connection_and_the_fetched_one_replaces_it`, `a_cached_catalog_of_another_user_or_backend_version_is_dropped`), `tests/commands_pty.rs` (`a_cached_catalog_opens_the_panel_before_the_backend_answers`), `tests/startup.rs` (a home with four kept catalogs). `/help` with no connection, milestone 7: `chat/help.rs` (`from_catalog`), its tests (`the_kept_catalog_makes_the_servers_listings`, `the_kept_catalog_makes_a_card_for_a_command_and_for_a_family`), `chat/model/tests/offline.rs` (`help_without_a_connection_lists_the_commands_of_the_catalog_at_hand`, `help_without_a_connection_or_a_catalog_shows_the_keys`), `tests/offline_pty.rs` (`help_without_a_connection_comes_from_the_catalog_kept_on_disk`).

## Python client

Reads the catalog at every launch, before the prompt opens (in process, or one request), and keeps nothing on disk. `/help` with no connection lists every command: the installed package holds the catalog.

## Rust client

Fetches the catalog in the background and keeps the last one for each backend address (its two spellings on this machine are one: D101) and acting user (`--user-id`, `default` when acting as nobody else), with the identity the backend named and its version, in `nym_catalog.json` beside `cli.json`, owner-only (up to four pairs, newest first). A launch reads the pair's catalog before the backend answers (only that pair's commands are parsed, for the first frame waits for it), so the slash panel works at once; once connected it is dropped if the backend names another identity or version, and the fetched catalog replaces it in any case. A fetched catalog is not written again when the file already begins with it, its address spelled the same way. `/help` with no connection (still connecting, stuck or signed out) is made from the kept catalog: the list, `all`, a category, or one command's card, with the line `Not connected: this is the list kept from the last connection, so it may be out of date.` `/help all <category>` knows the categories `/help all` lists, one that only this client's own commands are in included. After `/logout` it is still the catalog of the login that ended (its aliases included), for the same address and user: it is this user's own file, and the line says it is from the last connection. With no catalog kept it shows the keys. An idle session repaints nothing for a fetch. A damaged or unexpected file is a miss, and so is a cached catalog of more entries than this client reads (D05).

## Why

PLAN 4.12: the panel is instant on launch and the launch never waits for the catalog. The file is private because it names the user's own aliases.
