# D171: the secret mask counts grapheme clusters

- **Area:** Forms
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `composer/layout.rs` (`reveal_from`, `MASK_TAIL` 4, `MASK_MIN` 9). Tests: `composer/layout.rs` (`masking_shows_only_the_last_four_graphemes`, `a_short_secret_is_masked_completely`, `a_multi_line_secret_reveals_only_the_tail_of_its_last_line`). The tests use ASCII values, where the two counts agree; counting by cluster is read in code.

## Python client

The mask processor (`input.py` lines 225 to 250) counts Python characters, that is code points: the last 4 code points of the last line are shown, and a value under 9 code points is all bullets, one bullet per code point.

## Rust client

The same rule counted in grapheme clusters, the unit the composer moves and deletes by (D38): the last 4 clusters of the last line are shown, a value under 9 clusters is all bullets, and each hidden cluster is one bullet.

## Why

A character with a combining mark, or an emoji built of several code points, is one thing to the user. Counting code points could show half of such a cluster beside its bullets, and would make the bullet count disagree with what the caret steps over.
