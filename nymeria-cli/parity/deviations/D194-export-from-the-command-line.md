# D194: `nym --export <thread>` is the session's `/export`, and connects as every mode does

- **Area:** Launch
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `export_mode.rs`, `args.rs` (`checked`), `app.rs` (`named`), `export.rs` (`Format::of_file`). Tests: `tests/export_flag.rs`, `args.rs` (`an_export_takes_a_thread_a_file_and_the_formats_a_file_has`, `an_export_is_a_mode_of_its_own_and_its_flags_mean_nothing_without_it`, `a_format_without_a_message_or_an_export_is_refused`).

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
- It is the session's `/export` from there on: the same formats and default name, and a file that is there is kept unless `--force` is added (D104). The answer is the same line, on standard output. A failure is one `Error:` line on standard error and exit 1.
- `--export` with `-m`, `-c`, `-r` or `list`, and `-o` or `--force` without `--export`, are usage errors, exit 2 (as in D65).
- `/export --sanitize` has no flag here; neither has Python's.

## Why

A flag with no working default, that ignores the login every other command uses, was meant to do what `/export` does. Here it does.
