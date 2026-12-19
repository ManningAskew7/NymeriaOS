# D19: api only

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 1. Every request goes through `nym-protocol` `client.rs`; the dropped transport flags are refused in `nym-cli` `args.rs` (test `unknown_values_and_dropped_flags_are_errors`).

## Python client

In-process mode.

## Rust client

`nym` only talks to a running backend over its HTTP API; it never runs an agent or opens the backend's stores in its own process (the local sign-in runs the install's own command instead, D20). The flags that chose the in-process engine (`--fat`, `--thin`, `-t`) are usage errors (D65).

## Why

Scope.
