# D181: no log file and no `--log-level`

- **Area:** Files
- **Status:** dropped
- **State:** Not carried over. `nym-cli` `args.rs` declares no `--log-level` or `-l` (clap refuses either as an unknown argument), and nothing in `nymeria-cli/crates` opens a log file. What a log would hold is shown on request instead: `/details` (diagnostics, errors, tool payloads; D99) and `/doctor terminal` and `/doctor api` (D105).

## Python client

`nymeria` takes a global `--log-level`/`-l` (`run.py` line 1710, `DEBUG`, `INFO`, `WARNING` or `ERROR`), and `setup_logging` (`run.py` line 2468) opens `<data_dir>/logs/cli.log` for the `cli` command. The client then sets its own `nymeria` logger to `CRITICAL` (`run.py` line 659, and line 653 for `--export`), so the file is created but holds almost nothing.

## Rust client

No log file is created and no log level is taken; `nym --log-level` is a usage error.

## Why

The Python file is nearly empty by the Python client's own choice, and a file that grows unseen in a data directory helps no one. Everything worth seeing is in the session on request, where it can also be copied, and the client writes nothing to standard error while interactive (RN57).
