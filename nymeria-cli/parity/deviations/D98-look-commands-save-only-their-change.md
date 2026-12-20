# D98: look commands save only their change, and refuse a script segment

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane A. `nym-cli` `chat/model/appearance.rs` (`/theme`, `/toolicon`, `/statusbar`), `look.rs` (`Appearance`, `AppearanceEdit`), `config.rs` (`load_appearance`, `save_appearance`), `nym-render` `theme.rs` (slots, checks), `status.rs` (`describe`). Tests: `chat/model/tests/own.rs` (`a_theme_change_is_saved_first_and_then_drawn`, `a_change_that_could_not_be_saved_changes_nothing`, `with_nowhere_to_save_a_change_lasts_for_the_session_and_says_so`, `a_script_segment_is_refused_and_nothing_else_of_the_line_is_kept`, `the_status_bar_listing_says_what_script_segments_do_here`), `config.rs` (`a_look_change_rewrites_its_own_section_and_keeps_the_rest`, `a_look_change_starts_from_the_file_as_it_is_now`, `a_look_change_refuses_a_file_it_does_not_understand`, `a_look_change_racing_a_logout_never_undoes_it_or_misreports`), `chat/mod.rs` (`a_look_change_with_nowhere_to_keep_it_lasts_for_the_session`), `tests/own_pty.rs` (`a_look_change_is_saved_for_both_clients_and_drawn_at_once`).

## Python client

- `/theme` and `/toolicon` write the session's whole theme, or its icon, into `cli.json`; a file that cannot be read is treated as empty and overwritten (`theme.py` `save_cli_theme`, `save_tool_icon`), in place and with the default file mode.
- `/statusbar set` takes `script:<command>` segments and runs them.
- `/theme show`, `/toolicon` and `/statusbar show` read the file each time they are asked.
- A saved change prints the path; there is no case without a path.

## Rust client

- A change is one edit (`AppearanceEdit`) applied to the section as the file holds it now, read again just before an atomic, owner-only write (as D75 does for a layout). A change made by the other client meanwhile is kept. A file that is not JSON, not an object, or of another `version` is left alone: the change is refused (`Nothing changed: ...`) and the session keeps its look.
- The change applies to the session only once it is saved, so the screen never shows a change the file does not hold.
- `/theme show`, `/toolicon` and `/statusbar show` list the session's look: the launch's, plus the changes this session saved. A change the other client makes meanwhile shows at the next launch, so the listing is always what the screen draws.
- A `script:` segment is refused with a line saying this client does not run status scripts yet; nothing of that line is applied. Script segments already in the file are kept when another bar is saved. `/statusbar show` says so in its custom refs lines.
- With no home directory there is no `cli.json`: a change applies for the session and the answer says it was not saved; `Config:` says the same.

## Why

Both clients share `cli.json`; writing a whole section from memory, or over a file this client cannot read, would lose the other client's settings. Status scripts are a later milestone (open gap): a segment that silently shows nothing would read as a bug.
