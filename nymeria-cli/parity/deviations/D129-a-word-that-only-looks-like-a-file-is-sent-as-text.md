# D129: an `@word` that only looks like a file name is sent as text, and said

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 4 review fixes. `nym-core` `attach.rs` (`parse`, `plainly_a_path`, `Parsed::notice`; unit tests `a_missing_word_is_a_file_only_when_it_is_plainly_a_path`, `a_word_that_looks_like_a_file_name_but_names_none_is_said_once`); the vectors `missing-file`, `missing-dotfile`, `dotted-words-in-code` in `conformance/cli/attachments/parse.json` (`rust` overrides naming this file), held by `nym-core/tests/attach_fixtures.rs` and `Nymeria/tests/test_cli_attachment_fixtures.py`; the session `chat/model/tests/attach.rs` `a_leading_file_mention_or_a_word_naming_no_file_is_sent_as_typed_and_said`.

## Python client

Every `@` token after the first is a file path (`input.py` `parse_composer_submission`). Pasted code with a decorator (`@pytest.fixture`, `@app.route("/")`) or a version (`@v1.2`) is refused with `Attachment not found: <cwd>/pytest.fixture`, the draft kept, until each `@` is taken out.

## Rust client

A missing `@token` is refused only when it is plainly meant as a path: quoted (D120), holding a path separator (`./x`, `../x` and `docs/x.md` all do), or starting with `~`. A dotted word with no separator that names no file (`@pytest.fixture`, `@v1.2`, `@.env`, `@notes.md` when there is none) stays in the message as typed and the message is sent; one status notice says so: `@pytest.fixture names no file, so it was sent as text.` (`... and 2 more name no file, so they were sent as text.` for several). A word that names a file on disk is that file, as before; a plain word with no dot (`@bob`) stays text without a notice (D120).

## Why

A refusal for pasted code makes the user edit the paste before it can be sent, and the file the refusal names was never meant. The notice keeps the one real case (a typo in a file name) visible: the message went, and the user sees at once that its file did not.
