# D195: while a command's arguments are typed, the slash panel shows that command's row

- **Area:** Slash menu
- **Status:** implemented
- **State:** Milestone 7. `nym-core` `command/panel.rs` (`SlashPanel::view`, `commands_own_row`). Tests: `nym-core/tests/command_panel.rs` (`while_arguments_are_typed_the_panel_keeps_the_commands_own_row`, `every_command_that_waits_for_input_keeps_a_row_while_it_is_typed`, `the_row_shown_beside_arguments_takes_no_key`), `nym-cli` `tests/commands_pty.rs` (`a_command_that_waits_for_input_keeps_its_row_while_the_input_is_typed`).

## Python client

After a space the panel lists the subcommands under what was typed (`rendering/slash_panel.py`, `filter_commands`). A command that takes typed input has none, so from the space on the panel reads `No matching commands` under a command that is right (`/memory search trips`), for as long as it is typed. Enter on the bare command writes it in with that space, so the message is the first thing its user sees.

## Rust client

- While the draft is a command and its arguments, the panel shows that command's own row: how it is used, its marker and what it does. The command is the longest one the draft starts with, word by word, through an alias too.
- The row is there to read. Up, Down, Tab and Enter are the composer's, as they are in Python there: Enter sends the line. Escape closes the panel (D80).
- `No matching commands` stays for a draft that starts with no command, and for a word after a command that only has subcommands to follow (`/thread nosuch`).

## Why

The panel said that a command does not exist while the user was giving it what it had just asked for. Its row holds what is wanted at that moment, the usage, which the hint after the caret stops showing at the first typed character.
