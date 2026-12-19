# D07: no row padding

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-render` (no row ends in a space) and `nym-term` `engine.rs`; tests `nym-render/tests/properties.rs` (`rows_are_clean_and_fit`), `nym-term/tests/engine.rs` (`committed_output_has_no_trailing_spaces_in_bytes_or_in_the_copy`).

## Python client

Rows padded to full width.

## Rust client

A row that reaches scrollback ends at its last character: no padding is written after it, so text copied from the transcript carries no trailing spaces. Only rows of the live region (the composer and the bars, which are erased on exit) may end in a space.

## Why

Copy.
