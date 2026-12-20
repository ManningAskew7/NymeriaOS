# D82: the history rule reads words, not shell tokens

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `command/secret.rs` (`may_carry_secret`, with `command/entities.rs` generated from Python's entity table); the session applies it to every submitted line (`nym-cli` `chat/model/commands.rs` `accept`, `pending`: such a line is echoed and named on the bar by its command words only). Tests: `nym-core/tests/command_secret.rs` and `Nymeria/tests/test_cli_command_corpus.py` on the shared vectors `conformance/cli/commands/secrets.json`, `nym-cli` `chat/model/tests/commands.rs` (`the_secret_vectors_decide_what_the_session_remembers`, `a_line_that_may_carry_a_secret_is_sent_whole_and_echoed_by_its_words`), `tests/commands_pty.rs` (`secrets_typed_in_a_form_step_or_a_command_line_are_nowhere_on_screen_or_on_disk`).

## Python client

Under a family with a secret-taking member, the words after the command are split shell-style, so `/auth "set"` names `/auth set` with no argument and is kept in the input history. The client always holds a catalog, so it has no state without one.

## Rust client

The words are split at white space only: a quoted word is not a subcommand, so `/auth "set"` counts as having an argument and is kept out. With no catalog yet, any command word outside the client's own commands with arguments is kept out. Everything else is the Python rule, read the server's way (`core/command_text.py`).

## Why

The client never tokenizes arguments (PLAN 4.12). On a history rule the error must fall on the side of leaving a line out, which costs one recall; this way the Rust rule is never less strict than Python's.
