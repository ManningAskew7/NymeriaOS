# D01: commands forwarded as typed

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `command/route.rs` (`route` reads the command word and nothing more), `nym-protocol` `client.rs` (`execute_command` sends the line exactly as given), `nym-cli` `chat/model/commands.rs` (`submit`, `forward`: the submitted line, its ends trimmed). Fixtures `conformance/cli/commands/exchanges.json` (`quoted-spaces`, `apostrophe`, `root-alias`); tests `nym-protocol/tests/commands.rs` (`every_recorded_line_is_sent_as_typed_and_its_answer_read`), `nym-cli` `chat/model/tests/commands.rs` (`every_recorded_exchange_leaves_the_client_by_its_route_and_as_typed`, `every_spelling_of_the_admin_catalog_typed_reaches_the_server_or_the_chat_as_typed`), `tests/commands_pty.rs` (`a_typed_command_reaches_the_server_as_typed_and_its_result_is_printed_once`), `Nymeria/tests/test_cli_command_corpus.py`.

## Python client

The line is split shell-style (`shlex`) and rebuilt before it is forwarded (`commands/backend.py` `_backend_line`): the command's canonical path in place of an alias spelling, then the words, each quoted again for the server's reader since `6b5fc20b` (so a quoted value still arrives whole), one space between them. What the server gets differs from what was typed in the alias spelling and the spacing between words, and a line with an unbalanced quote (an apostrophe in prose) is not sent at all: `Could not parse command: ...`.

## Rust client

Forwarded as typed, only its ends trimmed: the alias as spelled, the spacing as typed, an apostrophe as text. The server's reader splits it.

## Why

Fidelity; verbatim arguments.
