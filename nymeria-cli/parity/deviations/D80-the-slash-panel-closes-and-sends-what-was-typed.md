# D80: the slash panel closes and sends what was typed

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `command/panel.rs` (`SlashPanel`, `usage_hint`), `command/catalog.rs` (rows), `command/owned.rs` (the client's own rows); keys in `nym-cli` `chat/model/panels.rs` (`panel_key`), drawn by `nym-render` `slash_panel.rs`. Tests: `nym-core/tests/command_panel.rs`, which pins the Python panel's row lists on the recorded catalog, `nym-cli` `chat/model/tests/commands.rs` (`escape_closes_the_panel_keeps_the_text_and_stops_no_turn`, `tab_writes_the_selected_row_and_enter_runs_the_spelling_or_the_selected_row`), `tests/commands_pty.rs` (`escape_closes_the_panel_and_stops_no_turn`, `the_panel_opens_under_a_slash_and_tab_and_enter_run_its_row`); with no catalog: `nym-core/tests/command_panel.rs` (`with_no_server_catalog_enter_leaves_a_typed_word_to_the_composer`), `chat/model/tests/crossings.rs` (`with_no_catalog_enter_sends_a_typed_server_command_as_typed`).

## Python client

- Escape with the panel open does not stop the turn, and the panel stays open while the draft starts with `/`: no number of Escapes stops a turn while the draft starts with `/` (`input.py` lines 459 to 480).
- Enter on a row first writes the row's spelling into the composer: `/Thread Show` is sent as `/thread show`.
- The rows include the client's endpoint wrappers (`/model set`, `/model available`, `/mcp add`) and its own command texts ("Exit the CLI"); `/help` reads `/help [query]`.

## Rust client

- Escape closes the panel until the draft changes; it does not stop the turn either. With the panel closed, a second Escape on the same `/` draft stops the turn as Escape does anywhere (test `escape_closes_the_panel_keeps_the_text_and_stops_no_turn` presses it).
- Enter on a row that is the draft's own spelling sends the draft as typed, case included, also when the draft reaches the row through a root alias (`/config get` for `/settings get`, `/hook list` for `/hooks list`); on any other row it sends that row (or writes it in and waits, for a command that needs input, as Python does, keeping the user's spelling).
- With no server catalog (before the first fetch answers, or after it failed) the rows are this client's own only, and a server command typed whole would otherwise send the client row it is a prefix of (`/status` for `/statusbar`). There Enter takes the selected row only when the draft spells it or the arrows picked it; else the draft is sent as typed. The bare `/` still runs `/help`.
- While the panel is up, Up and Down move its selection (Down never takes queued messages back); a recalled history entry that spells a command shows the panel but the arrows keep walking the history.
- The client's own rows are PLAN 4.12's list (`/transcript` is new; the endpoint wrappers are server commands, D03), in this client's words (D197). `/theme preset` has no row, since `/theme <preset>` does the same; it still works typed. `/toolicon` alone is listed without `<glyph>`, which its own row has; `/help` shows the server's usage, `/help [command|all [category]]` (D04).
- The rest of a command shown dimmed after the caret is cut to the row with `...`, so a hint cut there does not read as the whole usage.
- Catalog text is cleaned once, when the catalog is read (the D54 rule, with line breaks and tabs made spaces).

## Why

The plan's expected behavior is that Escape closes the panel. Sending the typed spelling keeps the rule that a forwarded line is the user's text (D01).
