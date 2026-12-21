# D173: an autolink shows its address once, and an image reads like a link

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-render` `markdown/parse.rs` (the `Tag::Link` and `Tag::Image` arms; `Inline::LinkEnd` with `text_is_dest`). Tests: `nym-render/tests/snapshots.rs` (`fixtures_render_as_reviewed`, snapshots `snapshots__links_40` and `snapshots__links_80` of `tests/fixtures/links.md`, which holds an autolink, an email autolink and an image).

## Python client

With `hyperlinks=False` (`rendering/rich_markdown.py` line 183), Rich's `Markdown` writes every link as its text then ` (href)`, so an autolink `<https://example.com/raw>` reads `https://example.com/raw (https://example.com/raw)` and `<ops@example.com>` reads `ops@example.com (mailto:ops@example.com)`. An image is Rich's `ImageItem`: `🌆 ` and its alt text (or the last segment of its address), with no address.

## Rust client

- A link whose text is its address (every autolink and email autolink, or `[x](x)`) shows the address once, with no suffix. Any other link shows `text (address)` as in Python.
- An image shows like a link: `alt (address)`. No emoji.

## Why

The same address twice on a row is noise and wraps long addresses for nothing. An image cannot be drawn in the terminal; its address is the one thing the reader can use, and the emoji is not on every terminal's font.
