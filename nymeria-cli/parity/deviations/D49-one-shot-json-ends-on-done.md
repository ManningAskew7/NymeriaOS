# D49: one-shot JSON always ends on a done object

- **Area:** One-shot
- **Status:** planned
- **State:** Built and tested in `nym-core` (`oneshot.rs`); user-facing with milestone 1.

## Python client

`--format json` prints one object per event and nothing more. A stream that ends without a `done` event (a turn that crashed on an error, a `turn_replay_gap`, a lost connection that ends in `turn_lost`, a stop the server closed without a `done`) leaves an `error` object last, or no object at all.

## Rust client

The same objects, then a `done` object whenever the last object printed was not one: `{"type": "done", "model": "", "status": "error", "dispatched_to": {}}` after an error, `"status": "cancelled"` after a stop, `"complete"` otherwise. A `done` from the wire is never repeated.

## Why

A script reading the output can wait for one terminal line instead of also handling end of file as an ending (plan behavior M2).
