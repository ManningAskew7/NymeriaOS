# D77: the composer and the reply's tail say what does not fit

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 2. `nym-render` `composer.rs` (scroll marks, the search label), `footer.rs` (`live_region`). Tests: `nym-render/tests/composer_rows.rs`, `nym-render/tests/footer.rs`.

## Python client

The composer is a scrolling text area of up to six rows with no mark for hidden rows; history search uses the toolkit's own prompt; the live part of a reply is whatever the footer leaves room for.

## Rust client

A draft taller than its share of the window scrolls, and its rules show how many rows are hidden above and below. History search labels the composer with the search text and whether it matched. When the unsettled tail of a reply is taller than the room above the footer, its first row says how many rows are above it; nothing is lost, the rows are printed for good as they settle.

## Why

The live region can never be taller than the window (PLAN 4.3), so something has to give on a small terminal; saying what is hidden is better than silently cutting it.
