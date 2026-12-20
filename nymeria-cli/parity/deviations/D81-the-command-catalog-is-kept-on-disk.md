# D81: the command catalog is kept on disk

- **Area:** Catalog
- **Status:** planned
- **State:** Cache built, session wiring not (milestone 3, session lane). `nym-cli` `catalog_cache.rs` (`CatalogCache`, `Key`). Tests: its unit tests (round trip, key mismatch, pairs kept, damaged and oversized files, owner-only mode).

## Python client

Reads the catalog at every launch, before the prompt opens (in process, or one request), and keeps nothing on disk.

## Rust client

Fetches the catalog in the background and keeps the last one for each backend address, acting user and backend version in `nym_catalog.json` beside `cli.json`, owner-only (up to four pairs, newest first). A launch with a cached catalog for the same three has a working slash panel before the backend answers; the fetched catalog replaces it. A damaged or unexpected file is a miss.

## Why

PLAN 4.12: the panel is instant on launch and the launch never waits for the catalog. The file is private because it names the user's own aliases.
