# D65: launch flags the Rust client does not take

- **Area:** Launch
- **Status:** implemented
- **State:** Built and tested in milestone 1 (`nym-cli` `args.rs`). Tests: `args.rs` (`unknown_values_and_dropped_flags_are_errors`, `continue_and_resume_exclude_each_other`, `a_thread_or_a_message_given_with_a_subcommand_is_an_error_not_dropped`, `a_format_without_a_message_or_an_export_is_refused`).

## Python client

- `nymeria cli` takes `--fat`, `--thin`, `--transport` and `-t` (which engine runs the turn), `--keep-db-backend` (fat mode), `--renderer` and `--rich-scroll-region`, a positional thread reference, and `list` as a special positional word.
- Flags that contradict each other are taken without a word: `-c` with `-r` opens the most recent thread (`app.py` line 549 checks `continue_last` first); `--format md` or `jsonl` with `-m` prints plain (`app.py` lines 293 to 295); `list` with `-c` or `-r` lists and ignores them, and `-m` with `list` sends the message and ignores `list` (`app.py` lines 258 and 545).

## Rust client

- `nym` is an API client only (D19), so the transport flags do not exist and are usage errors that say so. `--keep-db-backend`, `--renderer` and `--rich-scroll-region` are dropped (PLAN 4.14) and refused as unknown.
- A thread is named with `-r`/`--resume` or `-c`/`--continue`, never positionally. `list` is a subcommand. `--format` is accepted only with `-m` or `--export` (D194).
- Contradicting flags are usage errors, exit 2: `-c` with `-r`, and `-c`, `-r` or `-m` with `list`, each naming both flags; a `--format` value the mode does not write (`md` and `jsonl` with `-m`, `plain` with `--export`) is refused as an invalid value.

## Why

A flag that is silently ignored hides a wrong assumption in a script; an error names it.
