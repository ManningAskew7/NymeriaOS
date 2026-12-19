# D75: a layout is never saved over a settings file the client cannot read

- **Area:** Files
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `config.rs` (`save_status_bar`, `SaveError`), `chat/mod.rs` (`cli_config`). Tests: `config.rs` unit tests, `tests/chat_pty.rs` (`a_pushed_layout_that_cannot_be_saved_is_not_applied_and_the_agent_is_told`).

## Python client

Saving a status bar layout replaces a `cli.json` that does not parse with a new file holding only the layout (`statusbar_config.py:236-272`).

## Rust client

A `cli.json` that is not a JSON object, or carries a format version this client does not know, is left untouched. The layout is then not applied either, and the agent that asked is told it could not be kept. A file without a version gets `"version": 1` added when it is saved. Writes go through a private temporary file and a rename.

## Why

The file also holds the saved login. Replacing something unreadable can destroy a token or a newer client's settings to save a status bar.
