# D31: reference definitions shown as text

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-render` `markdown/`; snapshots `snapshots__links_*`, test `nym-render/tests/regressions.rs` (`definitions_in_different_containers_get_no_hard_break`).

## Python client

Rich resolves reference links: `[x]` with a later `[x]: url` becomes a link and the definition line disappears.

## Rust client

A definition line is shown as plain text, one per row, and `[x]` stays literal text. Inline links `[text](url)` are unaffected.

## Why

A definition that arrives later would turn text already printed to scrollback into a link, which a print-once transcript cannot do. Model output uses inline links almost exclusively.
