# D104: `/export` never writes over a file unasked; `/import` reads within a bound

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane B. `nym-cli` `export.rs` (formats, `read_import`), `chat/model/files.rs` (`export`, `import`, `imported`), `chat/file_io.rs` (`export`, `import`), `files.rs` (`save`, `read_text`); `nym-core` `pyjson.rs` (`dumps_indented`), `command/owned.rs` (usage). Tests: `export/tests.rs`, `files/tests.rs`, `chat/file_io/tests.rs`, `chat/model/tests/link_and_files.rs` (`an_export_needs_a_thread_and_runs_one_at_a_time`, `an_import_claims_a_thread_and_switches_to_it`), `tests/link_pty.rs` (`an_export_is_written_where_asked_and_never_over_a_file`).

## Python client

- `/export [json|md|jsonl] [--output PATH] [--sanitize]` writes with `write_text`: over any file there, through a link, with the default file mode. It answers `Exported <n> messages to <path> (<format>)`, the path as typed. A non-text content block in Markdown is printed as Python prints it (`commands/export.py`).
- `/import <file>` reads the whole file, of any size; `/export` reads the whole history, of any size.

## Rust client

- All of this holds for `nym --export` too (D194).
- `--force` is added. Without it an existing file, or a link, at the destination is refused before any request: `<path> already exists; add --force to replace it`. The file is written to an owner-only temporary file and put in place in one step (D103's mechanism), so a failure leaves nothing.
- An `--output` naming a directory, or ending in a separator, takes the default name inside it.
- The answer gives the size and the absolute path, which has a row of its own so that it can be copied whole: `Exported <n> messages (<format>, <size>) to`, then `<path>`.
- The formats are byte-compatible with Python's (JSON as `json.dumps(indent=2, ensure_ascii=False)` writes it), except that a non-text content block in Markdown is printed as JSON.
- `/export` reads the history within the client's 32 MiB bound on a plain answer; a longer one fails and writes nothing.
- `/import` reads at most 50 MiB of UTF-8 text; the reason after `This is not JSON:` is the Rust parser's wording. The answer of `/import` says that the title came from the file and the messages were not copied.

## Why

An export a user aims at the wrong path should not cost them a file. A thread's history is private: an owner-only file keeps it so.
