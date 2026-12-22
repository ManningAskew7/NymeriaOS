# D17: startup errors exit nonzero

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Built and tested in milestone 1 (`nym-cli` `connect.rs`, `app.rs`). A history that cannot be read: `chat/loader.rs` (`open`: a history that cannot be read fails the whole), test `tests/session_pty.rs` (`a_history_that_cannot_be_read_ends_the_launch_with_the_reason`).

## Python client

A launch that cannot go on (a thread that does not resolve, a token from a flag that is refused) prints the reason and exits 0. A token from the environment that the backend refuses starts a disconnected REPL. A thread whose history cannot be loaded prints one warning, `Could not load thread history: ...`, and the session goes on with nothing above the prompt (`app.py` lines 1271 to 1278).

## Rust client

Exits 1 after printing `Error: <reason>` in every mode. A setting given for this run (a flag or the environment: the address, the token) is taken at its word, so its failure ends the launch, the environment token included. Only a saved or default setting starts disconnected and is retried. A thread whose history cannot be read at launch ends the launch the same way, with the reason (`Error: Could not open thread <id>: ...`). Usage errors exit 2, as Python's argument parser does; that is not a difference.

## Why

Scripting: a launch that did not do what was asked must say so in its status. And a token that was just typed or exported and is wrong will not become right by waiting. A thread opened without its history would let the user reply to a conversation they cannot see.
