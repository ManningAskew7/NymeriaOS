# D12: code streams line by line

- **Area:** Streaming
- **Status:** implemented
- **State:** Milestone 2 (live replies). `nym-render` `markdown/`; tests `nym-render/tests/behaviors.rs` (`eb16_code_lines_commit_before_the_fence_closes`, `eb16_code_waits_for_the_highlighter_then_commits_highlighted`, `eb16_unhighlighted_code_does_not_wait`); the loading: `nym-cli` `chat/loader.rs` (`settle`), `tests/link_pty.rs` (`a_thread_prints_past_a_code_block_however_the_session_first_connected`).

## Python client

Code held until fence closes.

## Rust client

Each line of a code block is printed to scrollback as soon as its line feed arrives, before the closing fence; only the line still arriving waits in the live region. A block that names a language waits while the highlighter is still loading and is then printed highlighted; the chat session loads it before it counts as connected, however it first connects (the launch, a local sign-in, `/login`, `/reconnect`), so a live reply does not wait in practice. A block without a language never waits.

## Why

Latency.
