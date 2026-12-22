# D13: resize policy

- **Area:** Resize
- **Status:** implemented
- **State:** Milestone 2. `nym-term` `engine.rs` (`resize_action`, `Engine::replay`); `nym-cli` `pump.rs` (`resize_policy`). Tests: `pump.rs` (`the_resize_policy_is_named_in_any_case_and_anything_else_is_smart`), `engine.rs` unit tests (`smart_policy_replays_only_when_narrowing_or_too_short`, `smart_policy_never_replays_where_scrollback_cannot_be_cleared`), `nym-cli/tests/chat_pty.rs` (`a_resize_during_a_stream_prints_nothing_twice`), `session_pty.rs` (`a_resize_keeps_the_history_and_a_bar_that_fits`).

## Python client

Always clear and replay, lossy.

## Rust client

The policy is read from `NYM_RESIZE` (`keep`, `replay` or `smart`, in any case; anything else is `smart`), and acts once the window has held still for 120 ms. `smart` repaints only the live region when the window widens or changes height, and reprints the whole transcript from the session at the new width, after clearing the screen and scrollback, when it narrows (a drag narrower and back counts) or becomes too short for the live region. On a terminal that cannot clear its scrollback, `smart` never reprints, since the transcript would then show twice. `keep` never reprints; `replay` reprints on every width change and whenever the window is too short for the live region.

## Why

Section 4.3.
