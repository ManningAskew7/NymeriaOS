# D58: a stream error is one block in its reply

- **Area:** Rendering
- **Status:** implemented
- **State:** `nym-render` `transcript/assistant.rs` (`render_block`, the error step); snapshot `transcript_snapshots__corpus_error-mid-turn`.

## Python client

An `error` event appends `\n\n---\nError: <text>` to the reply's markdown, so the reply shows a horizontal rule and then the message as prose. Live, the client also prints `Error: <text>` to standard error, outside the transcript.

## Rust client

The reducer keeps the error as its own step, and it renders as one block in the reply: `Error: <text>`, indented two columns like the reply's prose, word-wrapped as plain text (never read as markdown), in the theme's error color. No rule, and no second copy on standard error.

## Why

The message is server text: read as markdown, an error carrying `*`, `#` or backticks (a provider's JSON body, a path) rendered as formatting. One copy, in place, reads the same live and from history (EB19); a line on standard error lands wherever the terminal happens to be, outside the frame the client draws.
