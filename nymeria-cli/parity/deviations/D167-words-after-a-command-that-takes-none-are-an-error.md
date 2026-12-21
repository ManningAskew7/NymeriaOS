# D167: words after `/exit`, `/cls` or `/redraw` are a usage error

- **Area:** Commands
- **Status:** implemented
- **State:** `nym-cli` `chat/model/commands.rs` (`exit_command` for `/exit`, `/quit`, `/q`; `without_arguments` for `/cls` and `/redraw`). Tests: `chat/model/tests.rs` (`a_leaving_command_with_words_after_it_does_not_leave`). `/cls` and `/redraw` with words are read in code only (no test).

## Python client

`/exit` (and its aliases `/quit`, `/q`), `/cls` and `/redraw` ignore their arguments (`commands/registry.py` `_handle_exit`, `_handle_clear`; `commands/system.py` `_handle_redraw_context`): `/exit now` leaves, `/cls everything` clears.

## Rust client

Words after any of them are a usage error: a warning notice names the usage (`Usage: /exit`), nothing runs, and the text stays in the composer to be corrected.

## Why

`/exit now please` is more likely a message that began with a slash by mistake than a wish to leave; leaving, or clearing the screen, on a line the user did not mean as that command cannot be undone. Bare `exit`, `quit` and `q` still leave as typed (OC08).
