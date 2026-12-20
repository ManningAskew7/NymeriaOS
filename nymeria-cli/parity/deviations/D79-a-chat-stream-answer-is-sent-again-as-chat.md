# D79: a chat-stream answer is sent again as chat

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `command/route.rs` (`route`), `nym-protocol` `wire.rs` (`CommandOutcome::runs_as_chat`), `nym-cli` `chat/model/commands.rs` (`command_done`; a line that may carry a secret is never sent as chat, D96). Tests: `nym-core/tests/command_route.rs`, `nym-protocol/tests/commands.rs` (`every_recorded_line_is_sent_as_typed_and_its_answer_read`, `only_a_refusal_that_names_the_chat_stream_runs_as_chat`), `nym-cli` `chat/model/tests/commands.rs` (`a_line_the_server_says_runs_in_a_turn_is_sent_again_as_chat_once`), `tests/commands_pty.rs` (`chat_stream_commands_go_as_messages_and_so_does_a_line_the_server_sends_back`); fixtures `conformance/cli/commands/exchanges.json` `stale-chat-stream`, `flat-alias-chat-stream`; `Nymeria/tests/test_cli_command_corpus.py`.

## Python client

A line the catalog does not resolve to a chat-stream command is forwarded, and when the server answers that it runs inside a turn (`data.execution_kind` is `chat_stream`) the error is shown. That happens with a catalog older than the server, and always with a flat alias such as `/orchestrate_clear`, which the registry does not key. An alias of the server's `/stop` (the user's own, say) is forwarded too, so the server stops the turn behind the terminal's queue.

## Rust client

- The line is sent again as a chat message, once, exactly as typed.
- Any spelling the catalog resolves to `/stop`, the user's own aliases included, stops the turn locally, like `/stop` itself.

## Why

The server has said where the line belongs, so showing an error for a line the user typed correctly is a dead end. The stop rule is PLAN 4.12's first routing rule, applied to every spelling of the command.
