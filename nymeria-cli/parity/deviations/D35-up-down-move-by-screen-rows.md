# D35: Up and Down move by screen rows

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

Up and Down move by logical lines; a long wrapped line is one step, and history is walked from the first or last logical line.

## Rust client

Up and Down move through the rows as wrapped on screen and keep the goal column. History is walked only from the first or last screen row.

## Why

In a long wrapped draft the caret should go where the eye expects. Moving by logical line jumps over visible rows.
