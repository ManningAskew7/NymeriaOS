# D06: background turns attach

- **Area:** Background turns
- **Status:** planned
- **State:** Not built; milestone 5. Today the feed is listened to for signals only (`nym-cli` `chat/feed.rs`): a turn this client did not start is not drawn, and a turn already running when a thread is opened is not attached.

## Python client

Rendered from the account feed.

## Rust client

Attach to the turn stream; feed rendering only as a scoped fallback.

## Why

Shrinks the de-duplication logic.
