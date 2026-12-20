# D123: a message that is one `@path` naming a file is that file alone

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 4, lane C. `nym-core` `attach.rs` (`parse`, `lone`, `may_name_files`); the vectors `lone-leading-token`, `lone-quoted-token`, `lone-token-naming-nothing` and `lone-token-naming-a-directory` in `conformance/cli/attachments/parse.json` (the first two with `rust` overrides naming this file), held by `nym-core/tests/attach_fixtures.rs` and `Nymeria/tests/test_cli_attachment_fixtures.py`; unit test `attach.rs` `a_lone_token_naming_a_file_is_that_file_alone_and_anything_else_a_mention`; the session `nym-cli` `attach_io/tests.rs` (`a_message_naming_files_is_checked_and_keeps_its_paths_not_their_bytes`), `chat/model/tests/attach.rs` (`a_lone_path_naming_a_file_is_that_file_alone`).

## Python client

The message's first `@` token is a thread mention, always (`input.py` `parse_composer_submission`): `@notes.md` typed alone attaches nothing and is sent as the text `@notes.md`. The server reads a mention only with a prompt after it (`core/mention.py` `_parse_mention_prefix`), so that text reaches the model as it is.

## Rust client

A message that is exactly one `@path` token (white space around it aside) naming an existing file is that file alone: sent with the text `[attachment]`. In every other case the first token is a mention, as in Python, and is sent as typed: `@thread-2` alone (no such file), `@sub` naming a directory, `@notes.md summarize this`.

## Why

A lone token can never be a mention the server acts on, so reading it as the file it names loses nothing and does what the user meant.
