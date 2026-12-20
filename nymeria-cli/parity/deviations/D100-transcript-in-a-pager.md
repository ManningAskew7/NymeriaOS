# D100: `/transcript` opens the whole transcript in a pager

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane A. `nym-cli` `chat/pager.rs` (which pager, how it runs, how it is asked to end), `chat/handoff.rs` (the private file), `chat/mod.rs` (the handoff, shared with the editor), `chat/screen.rs` (`transcript_text`), `chat/model/inspect.rs` (`transcript`, `paged`). Tests: `chat/pager.rs` (four), `chat/screen.rs` (`the_transcript_for_a_pager_is_every_row_in_full_with_colors_and_no_link_escapes`), `chat/model/tests/own.rs` (`the_transcript_goes_to_the_pager_unless_there_is_nothing_to_page`), `tests/own_pty.rs` (`the_transcript_is_paged_and_the_pager_leaves_nothing_in_scrollback`, `a_signal_while_the_pager_runs_ends_the_pager_first_and_restores_the_terminal`, `without_a_pager_the_session_says_where_the_transcript_is`).

## Python client

No such command. The transcript is only what the terminal kept in scrollback, and a resize or a clear loses part of it (backlog #116).

## Rust client

`/transcript` writes the whole transcript (every entry, thinking in full, the session's colors, no hyperlink escapes) to a private temporary file and hands the terminal to a pager, as the editor handoff does (PLAN 4.13):

- `$PAGER`, a command line run by `sh` with the file as one argument (`LESS=R` when `LESS` is unset); else `less -R -+X -+F` from `PATH`, on its own screen whatever `LESS` says; else no handoff, and the session says how to scroll the terminal's own scrollback (tmux copy mode).
- When the pager quits, the live region is drawn again under the scrollback as it was; nothing is printed; the file is removed on every way out.
- While the pager runs, Ctrl+C is the pager's; a session-ending signal (TERM, HUP) asks the pager to end first (TERM, a one-second grace), then restores the terminal and exits 128 plus the signal.
- An empty transcript says so; a pager that fails says how it ended.

## Why

This client never uses the alternate screen itself; a pager is the escape hatch for reading a long session whole, including what a replay cap or a clear left out.
