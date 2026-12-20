# D120: `@file` tokens: a quoted path is one token, and a word that names nothing stays text

- **Area:** Input
- **Status:** planned
- **State:** Milestone 4, lane A2. The rules are built and tested in `nym-core` `attach.rs` (`parse`), against the shared vectors in `conformance/cli/attachments/parse.json` (the overrides naming this file), held by `nym-core/tests/attach_fixtures.rs` and `Nymeria/tests/test_cli_attachment_fixtures.py`. The session reads them on Enter since milestone 4 lane C (`nym-cli` `attach_io.rs`, `chat/model/attach.rs`; D123, D127).

## Python client

`input.py` `parse_composer_submission`: every `@` token at the start or after white space, except the message's first (a thread mention), is a file path, and a token runs to the next white space. A path with a space cannot be written (`@"my report.pdf"` looks for a file named `"my`), and `ping @bob about lunch` is refused with `Attachment not found: <cwd>/bob`, the draft kept, until the `@` is taken out.

## Rust client

- `@"my report.pdf"` is one token: from the quote to the next quote on the same line, which must be followed by white space or the end. An unclosed or empty quote is no quoted token, and the plain rule reads the word.
- An unquoted `@word` is a file when it looks like a path (a `/` or `\`, an extension: a dot with something on both sides, a leading `~` or `.`) or names something on disk; any other `@word` stays in the message as typed (`ping @bob about lunch`, `thanks @bob.`). A message whose `@` words all stay text is sent as one without tokens: trimmed, its spacing kept.
- The rest is Python's: the first token is a mention and never a file (unless it is the whole message, D123), a line starting with `/` is never read, the text left once files are taken out folds runs of spaces and tabs to one space, every problem is found and the first is said, in Python's words.

## Why

Paths with spaces are common (Windows and macOS home folders, exported documents), and the server's own mention syntax already quotes the same way (`@"Quoted Name" prompt`). Naming a person mid-sentence should not block the message.
