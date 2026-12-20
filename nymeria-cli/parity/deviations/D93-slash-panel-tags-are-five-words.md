# D93: the slash panel's tags are five words, and what this build does not run is marked

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 3, session lane. `nym-cli` `chat/model/panels.rs` (`tag`, `slash_panel`); drawn by `nym-render` `slash_panel.rs` (D92). Tests: `chat/model/tests/commands.rs` (`the_rows_say_what_enter_does_in_words_and_what_this_build_does_not_run`), `tests/commands_pty.rs` (`the_panel_opens_under_a_slash_and_tab_and_enter_run_its_row`).

## Python client

Each row's tag is one of six words for the catalog's `on_enter` (`ON_ENTER_MARKERS` in `rendering/slash_panel.py`): `shows`, `panel`, `menu`, `input`, `runs`, `asks`. Every row it lists, it runs.

## Rust client

- Five words, by what Enter leads to: `form` (a picker or a family menu: both open a form), `args` (arguments are typed next), `asks` (a question first), `runs` (it acts at once), `shows` (it prints something). `form` and `args` are drawn in colors of their own (D92).
- A command of this client's that this build does not run yet stays in the list, its description ending `(later build)`; run, it says it arrives in a later build of this client and stays in the composer.

## Why

The user asked that the list show at a glance which commands open a form and which need arguments; `panel` and `menu` both mean a form here. Listing the client's own commands before they are built keeps the panel the map of everything the terminal will do, and says honestly which part is not there yet.
