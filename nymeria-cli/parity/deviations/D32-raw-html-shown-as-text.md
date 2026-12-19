# D32: raw HTML shown as text

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-render` `markdown/`; snapshots `snapshots__mixed_*` (an HTML block and `<br>`), tests `nym-render/tests/regressions.rs` (`inline_html_holding_a_gt_can_still_close`, `inline_html_closing_on_a_possible_table_header_is_held`).

## Python client

Rich drops raw HTML: an HTML block renders as nothing and inline tags vanish, leaving their inner text.

## Rust client

HTML blocks and inline tags are shown as the source text. Inline `<br>` is a hard line break.

## Why

Dropping text the model wrote hides content (a `<details>` block disappears whole). Showing the source loses nothing.
