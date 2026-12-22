# D188: which editor opens when none is set, and what is said when there is none

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `chat/editor.rs` (`choose`), `chat/mod.rs` (the handoff). Tests: `chat/editor.rs` (`with_neither_set_the_first_usual_editor_there_is_opens`, `a_path_that_is_not_there_or_not_text_is_searched_as_the_shell_searches_it`, `visual_wins_over_editor_and_blank_settings_do_not_count`, `a_failing_or_missing_editor_is_reported_and_leaves_nothing_behind`), `chat/model/tests.rs` (`the_editor_key_asks_for_the_editor_and_its_text_becomes_the_draft`), `tests/chat_pty.rs` (`with_no_editor_set_the_first_usual_one_on_the_path_opens`, `with_no_editor_to_be_found_the_draft_stays_and_the_bar_says_so`).

## Python client

prompt_toolkit (`buffer.py` `_open_file_in_editor`) tries `$VISUAL`, `$EDITOR`, `/usr/bin/editor`, `/usr/bin/nano`, `/usr/bin/pico`, `/usr/bin/vi` and `/usr/bin/emacs` in turn, and passes over each that cannot be started, one the user set included. When none starts, which is always so on Windows with neither variable set, nothing happens and nothing is said.

## Rust client

- `$VISUAL`, else `$EDITOR`. One that cannot be started is reported by name and no other is tried.
- With neither set, the same editors in the same order, `editor`, `nano`, `pico`, `vi` and `emacs`, each wherever the `PATH` has it: also `editor`, which Python looks for in `/usr/bin` only. With no `PATH` at all, `/usr/bin` and `/bin` are searched, as a shell does. On Windows, Notepad.
- With none of them there, nothing opens, the draft stays, and a notice says to set `EDITOR`.

## Why

On a Mac or NixOS an editor is often outside `/usr/bin`, and the `PATH` is where the user's own is found first. A misspelt `$EDITOR` that quietly opens another editor hides the mistake. A key that does nothing and says nothing reads as broken.
