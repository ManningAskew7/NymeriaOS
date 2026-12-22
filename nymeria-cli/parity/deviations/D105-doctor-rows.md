# D105: `/doctor terminal` and `/doctor api` show this client's rows

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane B. `nym-cli` `chat/model/doctor.rs`, `chat/mod.rs` (`Effect::Health`, the timing); `nym-term` `caps.rs` (`program_name`). Tests: `chat/model/tests/link_and_files.rs` (`doctor_terminal_says_what_was_detected_and_asks_nothing`, `doctor_api_times_health_and_never_shows_the_token`), `caps.rs` (`the_program_is_named_from_the_environment`), `tests/link_pty.rs`.

## Python client

- `/doctor terminal` lists its capability object: renderer and reason, TTY flags, `TERM`, scroll region, CI, color, Unicode, animation, size (`commands/doctor.py`).
- `/doctor api` calls `health` and shows the connection label and `ok` or `failed`.

## Rust client

- `/doctor terminal` lists what `nym-term` detected from the environment (nothing is asked of the terminal): `TERM`, the program, colors, Unicode, hyperlinks, synchronized output, how `/copy` reaches the clipboard, whether narrowed rows re-wrap or are cut, whether the terminal clears scrollback, multiplexer, SSH, animation, and the window size.
- `/doctor api` times one `GET /health` and shows the address (without a user, a password, a query or a fragment), where the address and the token came from (D190), status, version, the call's milliseconds, whose token it is (id, name, role), who the session acts as, and whether the event feed is connected. Offline it answers at once with the address, where it and the token came from, and `not connected`. The token itself is never shown.

## Why

The rows are the questions this client's own design raises (scrollback-native drawing, OSC 52 copy, reflow); Python's renderer rows have no counterpart here.
