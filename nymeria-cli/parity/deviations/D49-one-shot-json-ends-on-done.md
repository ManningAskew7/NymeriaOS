# D49: one-shot JSON always ends on a done object

- **Area:** One-shot
- **Status:** implemented
- **State:** Milestone 1. `nym-core` `oneshot.rs`, used by `nym-cli` `oneshot.rs`; tests `nym-core/tests/oneshot.rs` (`every_fixture_prints_what_the_python_client_prints_then_a_done`, `a_stop_without_a_done_ends_on_a_cancelled_done`, `a_wire_done_is_not_repeated`), `nym-cli/tests/modes.rs` (`a_refused_message_is_an_error_in_both_formats`).

## Python client

`--format json` prints one object per event and nothing more. A stream that ends without a `done` event (a turn that crashed on an error, a `turn_replay_gap`, a lost connection that ends in `turn_lost`, a stop the server closed without a `done`) leaves an `error` object last, or no object at all.

## Rust client

The same objects, then a `done` object whenever the last object printed was not one: `{"type": "done", "model": "", "status": "error", "dispatched_to": {}}` after an error, `"status": "cancelled"` after a stop, `"complete"` otherwise. A `done` from the wire is never repeated.

## Why

A script reading the output can wait for one terminal line instead of also handling end of file as an ending (plan behavior M2).
