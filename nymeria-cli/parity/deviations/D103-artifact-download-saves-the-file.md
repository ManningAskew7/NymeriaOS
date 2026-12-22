# D103: `/artifacts download` saves the file

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane B. `nym-cli` `chat/model/inspect.rs` (`artifacts_open`, `artifact_named`), `chat/model/files.rs` (`artifacts_download`), `chat/file_io.rs` (`download`), `files.rs` (`safe_name`, `destination`, `Pending`); `nym-protocol` `client.rs` (`download`); `nym-core` `command/owned.rs` (usage). Tests: `chat/model/tests/link_and_files.rs` (`an_artifact_is_named_by_index_name_or_path`), `chat/file_io/tests.rs`, `files/tests.rs`, `nym-protocol/tests/client.rs` (`a_download_arrives_in_parts_and_stops_at_its_limit`).

## Python client

- `open` and `download` find the artifact among the terminal's recent ones, fetching the thread's history again when it has none; a reference starting with `/` that matches nothing is taken as a path (`commands/artifacts.py`).
- `download` fetches the file whole (50 MiB at most) and answers `Downloaded artifact: <name> (<size>, <type>)`, but writes nothing to disk; the name comes from the response's `Content-Disposition`.

## Rust client

- `open` resolves the same way from the artifacts the session holds (its thread's history is already loaded); it does not fetch the history again.
- `download <index-or-path> [--output PATH] [--force]` saves the file: into the current directory by default, or at `--output` (a directory, or a path ending in a separator, takes the name inside). The name is the artifact's (its name, else its path's last segment), made one safe path component: only what follows the last separator is kept, control characters and the characters Windows refuses become `_`, leading and trailing dots and spaces go (an empty name becomes `artifact`), a Windows device name gets a `_` in front, and it is cut at 200 bytes. `Content-Disposition` is never read.
- The body streams into a private temporary file (owner-only) beside the destination, capped at 50 MiB, and is put in place without replacing anything there, a link included, unless `--force`; a file over the cap, or a failure, leaves nothing behind.
- The answer gives the saved path, on a row of its own so that it can be copied whole: `Downloaded <name> (<size>, <type>) to`, then `<path>`. No program is run on the file.

## Why

A download that saves nothing is not one. A name and a body from the server are untrusted: they must never choose where the file goes or replace a file the user has.
