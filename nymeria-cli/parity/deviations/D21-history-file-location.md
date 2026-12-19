# D21: history file location

- **Area:** Files
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `chat/history_file.rs`; tests there and `nym-cli/tests/chat_pty.rs` (`sent_messages_are_remembered_for_the_next_session_and_command_lines_are_not`).

## Python client

History in the backend data dir.

## Rust client

The composer's history is `nym_history` beside the client's `cli.json` (so `NYMERIA_CLI_CONFIG` moves both), one JSON string per line so a multi-line prompt survives, created owner-only (mode 0600). The last 1000 entries are kept. It is not shared with the Python client's `cli_history`; neither reads the other's. A line starting with `/` is never written until the rule that tells which command lines carry a secret arrives with milestone 3.

## Why

Works against remote backends.
