# D35: Up and Down move by screen rows

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/` (`layout.rs`, `history.rs`), wired by `nym-cli` `chat/model.rs` (`composer_width`); tests `composer/tests.rs` (`up_and_down_move_through_wrapped_rows_before_history`, `the_goal_column_survives_a_short_row`, `up_walks_history_from_the_first_row_and_down_brings_the_draft_back`).

## Python client

Up and Down move by logical lines; a long wrapped line is one step, and history is walked from the first or last logical line.

## Rust client

Up and Down move through the rows as wrapped on screen and keep the goal column. History is walked only from the first or last screen row.

## Why

In a long wrapped draft the caret should go where the eye expects. Moving by logical line jumps over visible rows.
