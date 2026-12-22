# D100: `/transcript` opens the whole transcript in a pager

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane A. `nym-cli` `chat/pager.rs` (which pager, how it runs, how it is asked to end), `chat/handoff.rs` (the private file), `chat/mod.rs` (the handoff, shared with the editor), `chat/screen.rs` (`transcript_text`), `chat/model/inspect.rs` (`transcript`, `paged`). Tests: `chat/pager.rs` (seven), `chat/handoff.rs` (three), `chat/screen.rs` (`the_transcript_for_a_pager_is_every_row_in_full_with_colors_and_no_link_escapes`), `chat/model/tests/look_and_inspect.rs` (`the_transcript_goes_to_the_pager_unless_there_is_nothing_to_page`), `tests/own_pty.rs` (`the_transcript_is_paged_and_the_pager_leaves_nothing_in_scrollback`, `a_signal_while_the_pager_runs_ends_the_pager_first_and_restores_the_terminal`, `without_a_pager_the_session_says_where_the_transcript_is`, `a_pager_killed_with_the_terminal_changed_leaves_neither_session_nor_shell_broken`, `a_pager_that_ignores_the_ask_to_end_is_ended_and_the_terminal_restored`, `a_pager_that_is_not_there_is_said_and_the_shell_says_nothing`, `a_turn_that_ends_while_the_pager_runs_keeps_its_own_length`).

## Python client

No such command. The transcript is only what the terminal kept in scrollback, and a resize or a clear loses part of it (backlog #116).

## Rust client

`/transcript` writes the whole transcript (every entry, thinking in full, the session's colors, no hyperlink escapes) to a private temporary file and hands the terminal to a pager, as the editor handoff does (PLAN 4.13):

- `$PAGER`, a command line run by `sh` with the file as one argument (`LESS=R` when `LESS` is unset); the program it plainly names is looked for first, and one not found is said by the session (no shell gets to print over it). Else `less -R` from `PATH`. `less`, either way, gets `-+X -+F`: its own screen and a short transcript shown, whatever `LESS` says (`-FRX` is common and would copy the transcript into scrollback); options written in `$PAGER` come after them and still win. Else no handoff, and the session says how to scroll the terminal's own scrollback (tmux copy mode).
- When the pager quits, the live region is drawn again under the scrollback as it was; nothing is printed; the file is removed on every way out, a panic included (a `SIGKILL` of the client leaves it, in its owner-only directory).
- Whatever a pager (or the editor) leaves, the session puts back the terminal settings it was launched with (echo, line editing), at the handoff's end and at exit. One that dies by a signal cannot switch off what it turned on either: the session then switches off its own screen, mouse reporting, application keys and a hidden cursor, and draws as before. One that ends normally is trusted with those (switching its screen off again would move the cursor on some terminals).
- While the pager runs, Ctrl+C is the pager's; a session-ending signal (TERM, HUP) asks the pager to end first (TERM, a one-second grace), ends it if it did not (KILL, another second), then restores the terminal and exits 128 plus the signal. A pager that has ended is never signalled.
- A turn that ends while the pager (or the editor) has the terminal is taken as it ends, so its time is its own; it is drawn when the session has the terminal again, and what it asks for (the next waiting message) goes out then.
- An empty transcript says so; a pager that fails says how it ended.

## Why

This client never uses the alternate screen itself; a pager is the escape hatch for reading a long session whole, including what a replay cap or a clear left out.
