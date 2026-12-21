# D123: a message that is one `@path` naming a file is that file alone; a leading `@file` before text is said

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 4, lane C; the notice and the completion since the milestone 4 review fixes (`attach.rs` `a_leading_mention_naming_a_file_is_sent_as_typed_and_said`, the vector `leading-mention-naming-a-file`; `composer/completion.rs` `a_line_that_is_so_far_one_token_completes_it`, `chat/model/tests/attach.rs` `tab_on_a_line_that_is_one_token_completes_it_and_on_a_mention_asks_nothing`, `tests/attach_pty.rs` `tab_completes_a_path_from_the_disk`). `nym-core` `attach.rs` (`parse`, `alone`, `may_name_files`); the vectors `lone-leading-token`, `lone-quoted-token`, `lone-token-naming-nothing` and `lone-token-naming-a-directory` in `conformance/cli/attachments/parse.json` (the first two with `rust` overrides naming this file), held by `nym-core/tests/attach_fixtures.rs` and `Nymeria/tests/test_cli_attachment_fixtures.py`; unit test `attach.rs` `a_lone_token_naming_a_file_is_that_file_alone_and_anything_else_a_mention`; the session `nym-cli` `attach_io/tests.rs` (`a_message_naming_files_is_checked_and_keeps_its_paths_not_their_bytes`), `chat/model/tests/attach.rs` (`a_lone_path_naming_a_file_is_that_file_alone`).

## Python client

The message's first `@` token is a thread mention, always (`input.py` `parse_composer_submission`): `@notes.md` typed alone attaches nothing and is sent as the text `@notes.md`. The server reads a mention only with a prompt after it (`core/mention.py` `_parse_mention_prefix`), so that text reaches the model as it is.

## Rust client

A message that is exactly one `@path` token (white space around it aside) naming an existing file is that file alone: sent with the text `[attachment]`. In every other case the first unquoted token is a mention, as in Python, and is sent as typed: `@thread-2` alone (no such file), `@sub` naming a directory, `@notes.md summarize this`.

- When that leading mention names an existing file (`@notes.md summarize this`), the message is still sent as typed, and one status notice says why the file did not go: `@notes.md is read as a thread mention; files go after the text.` The disk is asked about every line with an `@` token for this, the mention too.
- Tab completes a line that is so far one `@token` (`@no`, `@"my no`, `@su` at the start of an empty line), since it may become a lone file; a leading token with text after it is a mention and Tab asks nothing, as in Python.

## Why

A lone token can never be a mention the server acts on, so reading it as the file it names loses nothing and does what the user meant. Before text, the mention rule is kept (a thread named like a file is still reachable), but a user who typed a file name there meant the file, so the client says where a file goes instead of dropping it silently.
