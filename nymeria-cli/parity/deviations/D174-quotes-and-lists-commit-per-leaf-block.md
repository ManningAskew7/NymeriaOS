# D174: block quotes and lists commit leaf by leaf as they stream

- **Area:** Streaming
- **Status:** implemented
- **State:** Milestone 0. `nym-render` `markdown/mod.rs` (the module comment: a leaf that something follows is final). Tests: `nym-render/tests/behaviors.rs` (`eb16_a_fence_in_a_list_item_ends_with_the_item`, where an item's text and code are on screen before the list ends); `nym-render/tests/properties.rs` (`any_chunking_commits_the_same_rows`). First recorded in `m0-results.md` section 3 ("Lists and quotes commit per leaf, not at the closing blank line").

## Python client

The streaming splitter (`split_stable_markdown_blocks`, `rendering/rich_markdown.py` lines 300 to 415) hands Rich a list or a block quote as one block: `_pop_section_block` takes every line from the first item or `>` line up to the first blank line, or the first line that is neither an item, a `>` line nor an indented continuation. Nothing of a tight list or a quote prints until that line arrives; a loose list prints a run of items at each blank line.

## Rust client

Inside a list or a quote, each leaf block (an item's paragraph, a code block, a nested item) is committed as soon as something follows it, so a long list streams item by item. The rows are the same as when the whole block arrives at once.

## Why

A long answer is often one long list; holding all of it until a blank line leaves the reply frozen for most of the turn. Committing per leaf is safe because a leaf that something follows can no longer change.
