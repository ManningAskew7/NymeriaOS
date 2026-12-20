# D102: `/logout` says what it removed and refuses a file it cannot read

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane B. `nym-cli` `config.rs` (`sign_out`), `chat/link_io.rs` (`logout`), `chat/model/link.rs` (`logout`, `signed_out`). Tests: `config.rs` (`sign_out_removes_the_active_login_and_local_sign_in_and_keeps_the_rest`), `chat/link_io/tests.rs`, `chat/model/tests/lane.rs` (`a_logout_disconnects_after_the_write_and_nothing_can_be_sent_until_a_login`, `a_logout_that_could_not_write_leaves_the_session_connected`), `tests/link_pty.rs`.

## Python client

- `/logout` removes the active profile, clears `active_profile`, sets `local_auto_login` false (two writes; a file it cannot read is taken as empty and written over) and swaps in a disconnected client (`commands/connection.py`, `credentials.py`).
- It always answers `Logged out. Not connected. Run /login to reconnect.`

## Rust client

- One write through `config::update`: the same removal and flag. A file that is not JSON, not an object, or of another `version` is left alone, the session stays connected, and the answer says `Not logged out, nothing changed: ...`.
- The answer says what went: `Logged out: the saved login for <address> as <user> was removed.`, or that no saved login was active, or that there was none to remove; then `Not connected. Run /login to reconnect.`
- The session is then signed out: a message or a server command is refused with `Not connected: /login or /reconnect first.`, and lines typed while the file was written come back to the composer.

## Why

`cli.json` is shared with the Python client and holds its look too (D75, D98): writing over a file this client cannot read would lose it. Saying what was removed tells the user which login the other client lost as well.
