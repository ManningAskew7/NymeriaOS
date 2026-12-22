# D188: which editor opens when none is set, and what is said when there is none

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `chat/editor.rs` (`choose`), `chat/mod.rs` (the handoff). Tests: `chat/editor.rs` (`with_neither_set_the_first_usual_editor_there_is_opens`, `visual_wins_over_editor_and_blank_settings_do_not_count`, `a_failing_or_missing_editor_is_reported_and_leaves_nothing_behind`), `chat/model/tests.rs` (`the_editor_key_asks_for_the_editor_and_its_text_becomes_the_draft`).

## Python client

prompt_toolkit (`buffer.py` `_open_file_in_editor`) tries `$VISUAL`, `$EDITOR`, `/usr/bin/editor`, `/usr/bin/nano`, `/usr/bin/pico`, `/usr/bin/vi` and `/usr/bin/emacs` in turn, and passes over each that cannot be started, one the user set included. When none starts, which is always so on Windows with neither variable set, nothing happens and nothing is said.

## Rust client

- `$VISUAL`, else `$EDITOR`. One that cannot be started is reported by name and no other is tried.
- With neither set, the same editors in the same order: `/usr/bin/editor`, then `nano`, `pico`, `vi` and `emacs` wherever the `PATH` has them. On Windows, Notepad.
- With none of them there, nothing opens, the draft stays, and a notice says to set `EDITOR`.

## Why

On a Mac or NixOS an editor is often outside `/usr/bin`, and the `PATH` is where the user's own is found first. A misspelt `$EDITOR` that quietly opens another editor hides the mistake. A key that does nothing and says nothing reads as broken.
