# D130: an attachment problem names the path as typed, its middle cut when long

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 4 review fixes (the lead's live check). `nym-core` `attach.rs` (`not_found`, `not_a_file`, `unreadable`, `unclosed`, `no_answer`, `check`; `said`, `fit`; unit test `a_refusal_names_the_path_as_typed_and_cuts_a_long_one_in_the_middle`); `nym-cli` `attach_io.rs` (each file's typed path from `Parsed::typed`); the vectors `directory`, `errors-in-order`, `missing-path-with-a-separator`, `long-missing-path` in `conformance/cli/attachments/parse.json` (`rust` overrides naming this file); `tests/attach_pty.rs` `a_path_that_names_no_file_keeps_the_draft_and_says_why`.

## Python client

`Attachment not found: <path>`, `Attachment is not a file: <path>` and `Could not read attachment <path>: <reason>` name the resolved absolute path, and the status line cuts a long notice at its end, so a long working directory hides the file name (`Warning: Attachment not found: /tmp/claude-1000/-opt-Proj...`).

## Rust client

- On Enter, each problem names the path as the user typed it (quotes off): `Attachment not found: ~/notes/missing.md`, `Attachment is not a file: sub`. A file read again when its message is sent (or by `/retry`) has no typed form and is named by its full path.
- A path or file name that would not fit the status bar's notice (60 cells, `Warning: ` first) is cut in its middle and keeps its end: the last part, the file name, whole when some of the start fits beside it (`~/proje.../missing-report.pdf`), else the start and the end of the name. The same for a file name in the type and size refusals (`Image an-imag...26.png is too large (11 MB; max 10 MB).`), the unclosed quote and a disk that did not answer. Short paths are Python's words exactly.
- `/retry`'s refusal puts the problem first: `Attachment not found: /w/notes.md (/retry removed nothing)`.

## Why

The path's end is what the user recognises; the directory part is what they already know. Cutting the end of the notice removed exactly the part that said which file was wrong.
