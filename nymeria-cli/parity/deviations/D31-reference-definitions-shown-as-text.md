# D31: reference definitions shown as text

- **Area:** Rendering
- **Status:** planned
- **State:** Built and tested in `nym-render`; not user-facing until milestone 1.

## Python client

Rich resolves reference links: `[x]` with a later `[x]: url` becomes a link and the definition line disappears.

## Rust client

A definition line is shown as plain text, one per row, and `[x]` stays literal text. Inline links `[text](url)` are unaffected.

## Why

A definition that arrives later would turn text already printed to scrollback into a link, which a print-once transcript cannot do. Model output uses inline links almost exclusively.
