# D01: commands forwarded as typed

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `command/route.rs` (`route` reads the command word and nothing more), `nym-protocol` `client.rs` (`execute_command` sends the line exactly as given), `nym-cli` `chat/model/commands.rs` (`submit`, `forward`: the submitted line, its ends trimmed). Fixtures `conformance/cli/commands/exchanges.json` (`quoted-spaces`, `apostrophe`, `root-alias`); tests `nym-protocol/tests/commands.rs` (`every_recorded_line_is_sent_as_typed_and_its_answer_read`), `nym-cli` `chat/model/tests/commands.rs` (`every_recorded_exchange_leaves_the_client_by_its_route_and_as_typed`, `every_spelling_of_the_admin_catalog_typed_reaches_the_server_or_the_chat_as_typed`), `tests/commands_pty.rs` (`a_typed_command_reaches_the_server_as_typed_and_its_result_is_printed_once`), `Nymeria/tests/test_cli_command_corpus.py`.

## Python client

Line re-composed after shell-style split.

## Rust client

Forwarded as typed.

## Why

Fidelity; verbatim arguments.
