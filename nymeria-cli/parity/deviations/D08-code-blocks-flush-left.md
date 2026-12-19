# D08: code blocks flush left

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-render` `markdown/`; tests `nym-render/tests/behaviors.rs` (`code_lines_copy_back_exactly_except_tabs_and_trailing_blanks`), snapshots `snapshots__fences_*`.

## Python client

Code blocks indented, hard-wrapped.

## Rust client

A code block opens with one label row naming its language (`code` when it has none), and its lines start in the first column, without the reply's two-column indent. A line wider than the terminal is soft-wrapped, so copying it gives back the line whole. Tabs become spaces to the next multiple of four columns and trailing blanks are dropped.

## Why

Copy.
