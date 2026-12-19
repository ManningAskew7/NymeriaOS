# D57: notices carry no clock time

- **Area:** Rendering
- **Status:** implemented
- **State:** `nym-render` `transcript/mod.rs` (`notice_rows`); snapshots `transcript_snapshots__notices_*`.

## Python client

A `System` rule and an autonomous turn's header end in the local time of the message (`System  14:05`, `Nymeria · autonomous · todo  14:05`) when it has a real timestamp: the client clock when the event arrived live, the stored time when it comes from history.

## Rust client

No time: `──── System ────` and `❖ Nymeria · autonomous · todo`.

## Why

The rows a resumed history renders must equal the rows the live session printed (EB19), and the two clocks differ. The reducer's notices carry no timestamp, so rendering stays a pure function of the transcript.
