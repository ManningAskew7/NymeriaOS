# D93: the slash panel's tags are five words

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 3, session lane. `nym-cli` `chat/model/panels.rs` (`tag`, `slash_panel`); drawn by `nym-render` `slash_panel.rs` (D92). Tests: `chat/model/tests/commands.rs` (`the_rows_say_what_enter_does_in_words`), `tests/commands_pty.rs` (`the_panel_opens_under_a_slash_and_tab_and_enter_run_its_row`).

## Python client

Each row's tag is one of six words for the catalog's `on_enter` (`ON_ENTER_MARKERS` in `rendering/slash_panel.py`): `shows`, `panel`, `menu`, `input`, `runs`, `asks`. Every row it lists, it runs.

## Rust client

- Five words, by what Enter leads to: `form` (a picker or a family menu: both open a form), `args` (arguments are typed next), `asks` (a question first), `runs` (it acts at once), `shows` (it prints something). `form` and `args` are drawn in colors of their own (D92).
- Until milestone 4 lane C, a command of this client's that the build did not run yet was listed with its description ending `(later build)`; every one runs now.

## Why

The user asked that the list show at a glance which commands open a form and which need arguments; `panel` and `menu` both mean a form here.
