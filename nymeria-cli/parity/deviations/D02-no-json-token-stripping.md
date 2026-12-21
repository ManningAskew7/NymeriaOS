# D02: no json token stripping

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3. No token is scanned on the way out: `nym-protocol` `client.rs` (`execute_command` sends the line as given), `nym-cli` `chat/model/commands.rs` (`forward`). Fixture `conformance/cli/commands/exchanges.json` `json-token`; tests `nym-protocol/tests/commands.rs` (`every_recorded_line_is_sent_as_typed_and_its_answer_read`), `nym-cli` `chat/model/tests/commands.rs` (`every_recorded_exchange_leaves_the_client_by_its_route_and_as_typed`), `Nymeria/tests/test_cli_command_corpus.py`. Not built: the non-interactive runner (`nym --command "/todos list" --json`, PLAN.md 4.14), which the Python client does not have either.

## Python client

A `--json` word anywhere in a command line (any case) is taken out before the line is run or forwarded (`commands/registry.py` `_strip_json_flag`, and the forward's own pass), and the result is printed as JSON.

## Rust client

No word is scanned: `/thread rename corpus --json` reaches the server as typed, and the server decides what `--json` means. The result is drawn as any command result. JSON output of a command belongs to a non-interactive runner, which is not built.

## Why

Correctness: `--json` can be the user's own text (a title, a note), and a word dropped by the client is a word the server never sees.
