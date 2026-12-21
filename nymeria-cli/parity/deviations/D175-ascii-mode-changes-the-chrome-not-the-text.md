# D175: ASCII mode changes the chrome, not the text

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-render` (`RenderCaps::unicode` chooses glyphs for bullets, rules, quote bars, markers and status chrome; the markdown renderer is the same in both modes). Tests: `nym-render/tests/snapshots.rs` (`ascii_glyphs_and_terminal_hyperlinks`), `nym-render/tests/transcript_snapshots.rs` (the `*_ascii` snapshots of all four snapshot tests), `nym-render/tests/composer_rows.rs` (`ascii_terminals_get_ascii_rules_and_glyph`).

## Python client

With `--ascii` (or a terminal that is not UTF-8), the reply is drawn by a separate line renderer, not Rich: `render_markdown_lines` (`rendering/markdown.py` line 88, used by `rendering/rich_repl.py` `flush_response`). It wraps plain lines and passes each through `_ascii_line` (line 240), which replaces bullets, en and em dashes, curly quotes and non-breaking spaces inside the text itself.

## Rust client

One renderer for both modes. ASCII mode swaps only what the client draws (`-` bullets, `-` rules, `|` quote bars, ASCII markers and arrows); the reply's own characters are written as the server sent them (cleaned of control sequences, D54), so tables, code highlighting and wrapping look the same in both modes.

## Why

One renderer means ASCII mode gets every fix and every feature, not a second, plainer layout. Rewriting the reply's punctuation changes what the user copies out of it; the chrome is what a terminal without the glyphs cannot draw.
