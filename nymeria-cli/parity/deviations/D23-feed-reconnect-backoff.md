# D23: feed reconnect backoff

- **Area:** Feed
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `chat/feed.rs` (`listen`, `next_delay`); tests there (`the_delay_doubles_up_to_its_cap`, `a_lost_feed_is_said_once_and_reconnected_with_a_growing_wait`).

## Python client

Reconnect delay never grows: `autonomous.py` `run_forever` doubles it only when a subscription raises, but the API transport turns every failure into an `error` event with no thread (`transport/api.py` `stream_autonomous`), so the subscription returns, the delay starts over, and the feed is tried again about every second while the backend is down (#737 defect 6). Each of those failures also shows a five second warning notice, the transport error's first line (`decide_autonomous_event`).

## Rust client

The chat session's feed listener connects again whenever its stream ends or fails, waiting 1 s, then twice as long after each further failure, up to 30 s. A stream that stayed up for 10 s counts as a working connection, and the next wait starts over at 1 s. The status bar's connection segment says disconnected while the feed is down; no notice is set at each attempt.

## Why

Bug.
