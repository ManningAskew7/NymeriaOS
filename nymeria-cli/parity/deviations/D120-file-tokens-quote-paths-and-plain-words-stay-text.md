# D120: `@file` tokens: a quoted path is one token, never dropped, and a word that names nothing stays text

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 4, lane A2; quoted tokens never dropped since the milestone 4 review fixes. The rules are built and tested in `nym-core` `attach.rs` (`parse`; unit tests `a_quoted_path_is_a_file_whatever_follows_its_closing_quote`, `an_unclosed_quote_is_refused_whatever_else_the_message_holds`, `a_missing_word_is_a_file_only_when_it_is_plainly_a_path`, `a_word_that_names_something_on_disk_is_a_file`), against the shared vectors in `conformance/cli/attachments/parse.json` (the overrides naming this file: `quoted-path`, `unclosed-quote`, `quoted-path-then-punctuation`, `quoted-leading-token`, the plain words), held by `nym-core/tests/attach_fixtures.rs` and `Nymeria/tests/test_cli_attachment_fixtures.py`. The session reads them on Enter since milestone 4 lane C (`nym-cli` `attach_io.rs`, `chat/model/attach.rs`; D123, D127).

## Python client

`input.py` `parse_composer_submission`: every `@` token at the start or after white space, except the message's first (a thread mention), is a file path, and a token runs to the next white space. A path with a space cannot be written (`@"my report.pdf"` looks for a file named `"my`), and `ping @bob about lunch` is refused with `Attachment not found: <cwd>/bob`, the draft kept, until the `@` is taken out.

## Rust client

- Any token that starts `@"` is a file token: from the quote to the next quote on the same line. What follows the closing quote stays text (`see @"my notes.md", thanks` sends the file and `see , thanks`). A quote that does not close on its line refuses the message on Enter (`Attachment quote not closed: @"my notes`), the draft kept, before any file is looked at; nothing is dropped silently. `@""` quotes no path and is read as a word.
- A quoted token names no thread (thread names hold no quotes), so it is a file at the start of the message too: `@"my notes.md" summarise` sends the file with `summarise`. Tab completes it there as well.
- An unquoted `@word` is a file when it is plainly a path (a `/` or `\`, or a leading `~`) or names something on disk; any other `@word` stays in the message as typed (`ping @bob about lunch`, `thanks @bob.`; a dotted one is said, D129). A message whose `@` words all stay text is sent as one without tokens: trimmed, its spacing kept.
- The rest is Python's: the first unquoted token is a mention and never a file (unless it is the whole message, D123), a line starting with `/` is never read, the text left once files are taken out folds runs of spaces and tabs to one space (`[attachment]` or `[attachments]` when nothing is left), every problem is found and the first is said, in Python's words (the path as typed, D130).

## Why

Paths with spaces are common (Windows and macOS home folders, exported documents). Naming a person mid-sentence should not block the message. A quote is the user saying "this is a path", so a quoted token is never quietly read as text: either its file goes or the message is refused with a reason.
