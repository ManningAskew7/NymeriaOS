# D194: `nym --export <thread>` is the session's `/export`, and connects as every mode does

- **Area:** Launch
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `export_mode.rs`, `args.rs` (`checked`), `app.rs` (`named`), `export.rs` (`Format::of_file`, `ExportArgs::to_stdout`), `chat/file_io.rs` (`export`, `export_text`), `files.rs` (`check_free`, `SaveError::NotAFile`). Tests: `tests/export_flag.rs`, `files/tests.rs` (`what_is_there_and_is_no_file_is_never_replaced`), `chat/model/tests/link_and_files.rs` (`an_export_needs_a_thread_and_runs_one_at_a_time`), `args.rs` (`an_export_takes_a_thread_a_file_and_the_formats_a_file_has`, `an_export_is_a_mode_of_its_own_and_its_flags_mean_nothing_without_it`, `a_format_without_a_message_or_an_export_is_refused`).

## Python client

`nymeria cli --export THREAD_ID [--output PATH] [--format json|md|jsonl]` (`run.py`, `_run_export`, lines 700 to 736):

- The thread is an id, taken as it is typed.
- Without `--format` it fails: the flag's default is `plain`, which is not a format an export has.
- It connects with `--api-url` and `--api-key` alone; the environment and the saved login are not read.
- It writes over a file that is there.

## Rust client

- The thread is named as `-r` names one: an id, the start of one, a title or a part of one. One that is nowhere is an error.
- The format is `--format json|md|jsonl`, else the one the file's extension names (D126), else JSON. `--format plain` with `--export` is a usage error.
- It connects as the session and `nym -m` do: flags, environment, env files, saved login, local sign-in.
- It is the session's `/export` from there on: the same formats and default name, and a file that is there is kept unless `--force` is added (D104). The answer is the same line, on standard output. A failure is one `Error:` line on standard error, whatever the titles in it hold, and exit 1. A usage error is exit 2, a signal 128 plus its number, and a standard output whose reader has gone 141 (the file is written all the same).
- `-o -` writes the export to standard output, as `-m -` reads standard input, and the answer to standard error. It makes no file; `./-` does. A pipe or a file gets the text exactly; a terminal gets it without control characters, since anyone may have written them into the thread. In a session standard output is the screen, so `/export -o -` is refused, naming the flag.
- What is there and is not a file (a pipe, a device, a directory, or a link to one) is never written over, by `--export`, `/export` or `/artifacts download`, with `--force` or without: a forced save puts a new file in the place of what is there, so it would replace the pipe, not write into it. The refusal does not name `--force`. A link that points nowhere can be replaced with it.
- `--export` with `-m`, `-c`, `-r` or `list`, and `-o` or `--force` without `--export`, are usage errors, exit 2 (as in D65).
- `/export --sanitize` has no flag here; neither has Python's.

## Why

A flag with no working default, that ignores the login every other command uses, was meant to do what `/export` does. Here it does.
