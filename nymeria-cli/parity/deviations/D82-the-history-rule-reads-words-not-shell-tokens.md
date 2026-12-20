# D82: the history rule reads words, not shell tokens

- **Area:** Commands
- **Status:** planned
- **State:** Rule built, session wiring not (milestone 3, session lane). `nym-core` `command/secret.rs` (`may_carry_secret`, with `command/entities.rs` generated from Python's entity table). Tests: `nym-core/tests/command_secret.rs` and `Nymeria/tests/test_cli_command_corpus.py` on the shared vectors `conformance/cli/commands/secrets.json`.

## Python client

Under a family with a secret-taking member, the words after the command are split shell-style, so `/auth "set"` names `/auth set` with no argument and is kept in the input history. The client always holds a catalog, so it has no state without one.

## Rust client

The words are split at white space only: a quoted word is not a subcommand, so `/auth "set"` counts as having an argument and is kept out. With no catalog yet, any command word outside the client's own commands with arguments is kept out. Everything else is the Python rule, read the server's way (`core/command_text.py`).

## Why

The client never tokenizes arguments (PLAN 4.12). On a history rule the error must fall on the side of leaving a line out, which costs one recall; this way the Rust rule is never less strict than Python's.
