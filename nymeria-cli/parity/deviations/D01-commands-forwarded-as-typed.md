# D01: commands forwarded as typed

- **Area:** Commands
- **Status:** planned
- **State:** Routing and the request built, session wiring not (milestone 3, session lane): `nym-core` `command/route.rs` (`route` reads the command word and nothing more), `nym-protocol` `client.rs` (`execute_command` sends the line exactly as given). Fixtures `conformance/cli/commands/exchanges.json` (`quoted-spaces`, `apostrophe`, `root-alias`); tests `nym-protocol/tests/commands.rs` (`every_recorded_line_is_sent_as_typed_and_its_answer_read`), `Nymeria/tests/test_cli_command_corpus.py`. Until the session uses `route`, a `/` line other than the client's own stays in the composer with a notice (`nym-cli` `chat/model.rs` `Line::of`).

## Python client

Line re-composed after shell-style split.

## Rust client

Forwarded as typed.

## Why

Fidelity; verbatim arguments.
