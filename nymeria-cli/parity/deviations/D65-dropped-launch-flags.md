# D65: launch flags the Rust client does not take

- **Area:** Launch
- **Status:** implemented
- **State:** Built and tested in milestone 1 (`nym-cli` `args.rs`).

## Python client

`nymeria cli` takes `--fat`, `--thin`, `--transport` and `-t` (which engine runs the turn), a positional thread reference, and `list` as a special positional word.

## Rust client

`nym` is an API client only (D19), so the transport flags do not exist and are usage errors that say so. A thread is named with `-r`/`--resume` or `-c`/`--continue`, never positionally. `list` is a subcommand. `--format` is accepted only with `-m`.

## Why

A flag that is silently ignored hides a wrong assumption in a script; an error names it.
