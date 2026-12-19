# D73: clear and /redraw reprint the transcript

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `chat/screen.rs` (`replay`, `clear`, `REPLAY_CUT_MARK`), `nym-term` `engine.rs` (`replay`). Tests: `chat/screen.rs` (`a_replay_longer_than_its_cap_keeps_the_newest_rows_and_says_where_the_rest_is`), `tests/chat_pty.rs` (`a_reply_is_printed_once_and_a_replay_prints_the_same_rows`, `clear_starts_again_from_the_welcome_and_what_was_cleared_stays_gone`).

## Python client

`clear`, `/redraw` and Ctrl+L erase the visible screen and repaint it; the terminal's scrollback is kept (`rendering/follow_footer.py:964-1036`).

## Rust client

All three clear the screen and, where the terminal allows it, the scrollback (including what was there before the session), then print the transcript again from its data at the current width. `clear` additionally hides everything settled so far, so the reprint starts at the welcome panel. A reprint keeps the newest 3,000 rows; when it leaves older ones out, its first row says they are in the thread's history.

## Why

Rows in scrollback cannot be repaired in place, so the one honest repair is a full reprint (PLAN 4.3). A partial repaint would leave stale rows above the fresh ones, which is the duplication this client exists to avoid.
