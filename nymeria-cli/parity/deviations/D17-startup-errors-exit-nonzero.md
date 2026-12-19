# D17: startup errors exit nonzero

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Built and tested in milestone 1 (`nym-cli` `connect.rs`, `app.rs`).

## Python client

A launch that cannot go on (a thread that does not resolve, a token from a flag that is refused) prints the reason and exits 0. A token from the environment that the backend refuses starts a disconnected REPL.

## Rust client

Exits 1 after printing `Error: <reason>` in every mode. A setting given for this run (a flag or the environment: the address, the token) is taken at its word, so its failure ends the launch, the environment token included. Only a saved or default setting starts disconnected and is retried. Usage errors exit 2.

## Why

Scripting: a launch that did not do what was asked must say so in its status. And a token that was just typed or exported and is wrong will not become right by waiting.
