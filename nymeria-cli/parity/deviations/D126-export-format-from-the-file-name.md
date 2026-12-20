# D126: `/export --output name.md` takes its format from the name

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 4, lane C. `nym-cli` `export.rs` (`export_args`). Test: `export/tests.rs` (`an_output_name_gives_the_format_unless_a_format_word_is_typed`).

## Python client

`commands/export.py` takes the format from its first word and defaults to JSON: `/export --output notes.md` writes JSON into a file named `notes.md`.

## Rust client

Without a format word, an output whose name ends in `.md`, `.json` or `.jsonl` (any case) gives the format; any other name, or none, keeps the JSON default. A format word wins over the name: `/export json --output notes.md` writes JSON.

## Why

A file named `.md` that holds JSON is a surprise nobody asked for.
