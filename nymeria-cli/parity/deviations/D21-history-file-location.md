# D21: history file location

- **Area:** Files
- **Status:** implemented
- **State:** Milestone 2; the rule for command lines in milestone 3. `nym-cli` `chat/history_file.rs`, `chat/model/commands.rs` (`accept`: every submitted line except one `may_carry_secret` flags, D82; nothing typed in a form step). Tests there, `nym-cli/tests/chat_pty.rs` (`sent_messages_and_commands_are_remembered_for_the_next_session`), `chat/model/tests/commands.rs` (`the_secret_vectors_decide_what_the_session_remembers`), `tests/commands_pty.rs` (`secrets_typed_in_a_form_step_or_a_command_line_are_nowhere_on_screen_or_on_disk`).

## Python client

History in the backend data dir.

## Rust client

The composer's history is `nym_history` beside the client's `cli.json` (so `NYMERIA_CLI_CONFIG` moves both), one JSON string per line so a multi-line prompt survives, created owner-only (mode 0600). The last 1000 entries are kept. It is not shared with the Python client's `cli_history`; neither reads the other's. A line that may carry a secret (D82) is neither written nor kept for Up in the session, as in Python.

## Why

Works against remote backends.
