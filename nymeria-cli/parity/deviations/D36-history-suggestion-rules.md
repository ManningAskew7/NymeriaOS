# D36: history suggestion rules

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/history.rs` (`suggest`), `composer/mod.rs` (`suggestion`); tests `history.rs` (`suggestion_is_the_rest_of_the_newest_entry_with_the_prefix`, `suggestion_stops_at_a_line_feed_or_tab_and_respects_clusters`), `composer/tests.rs` (`right_accepts_the_suggestion_only_at_the_end_of_the_buffer`, `end_accepts_the_suggestion_at_the_end_and_moves_otherwise`). The secret-field rule waits for the forms of milestone 3.

## Python client

The suggestion matches the draft's last line against any line of a history entry. Right or Ctrl+F accepts it.

## Rust client

The suggestion is offered only for a single-line draft with the caret at its end, and is the rest of the newest entry that starts with the whole draft, cut at the entry's first line break or tab. Right, Ctrl+F, End or Ctrl+E accepts it. Never offered in a secret field.

## Why

Matching a middle line of an old multi-line prompt produces suggestions that make no sense in context. End is where the hand already goes.
