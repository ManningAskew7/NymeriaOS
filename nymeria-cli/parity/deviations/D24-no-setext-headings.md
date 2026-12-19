# D24: no setext headings

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-render` `markdown/`; tests `nym-render/tests/behaviors.rs` (`a_dash_line_after_a_paragraph_is_a_rule_and_changes_nothing_above_it`), snapshots `snapshots__mixed_*`.

## Python client

Setext headings (`===` or `---` under a paragraph).

## Rust client

Not recognized. A `---` line under a paragraph ends the paragraph and draws a rule, and a `===` line is more paragraph text.

## Why

Lets paragraph rows commit early.
