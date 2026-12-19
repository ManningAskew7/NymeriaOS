# D32: raw HTML shown as text

- **Area:** Rendering
- **Status:** planned
- **State:** Built and tested in `nym-render`; not user-facing until milestone 1.

## Python client

Rich drops raw HTML: an HTML block renders as nothing and inline tags vanish, leaving their inner text.

## Rust client

HTML blocks and inline tags are shown as the source text. Inline `<br>` is a hard line break.

## Why

Dropping text the model wrote hides content (a `<details>` block disappears whole). Showing the source loses nothing.
