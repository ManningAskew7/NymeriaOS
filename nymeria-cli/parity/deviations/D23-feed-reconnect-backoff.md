# D23: feed reconnect backoff

- **Area:** Feed
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `chat/feed.rs` (`listen`, `next_delay`); test there (`the_delay_doubles_up_to_its_cap`).

## Python client

Reconnect delay never grows.

## Rust client

The chat session's feed listener connects again whenever its stream ends or fails, waiting 1 s, then twice as long after each further failure, up to 30 s. A stream that stayed up for 10 s counts as a working connection, and the next wait starts over at 1 s. The status bar's connection segment says disconnected while the feed is down.

## Why

Bug.
