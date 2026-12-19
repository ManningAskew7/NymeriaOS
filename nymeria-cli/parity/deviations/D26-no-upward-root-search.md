# D26: no upward root search

- **Area:** Files
- **Status:** implemented
- **State:** Milestone 1. `nym-cli` `config.rs` (`install_root`); test there (`install_root_order`).

## Python client

Walks up from the working directory to find a source checkout.

## Rust client

The install root is `--root`, else `NYMERIA_PROJECT_ROOT` (a leading `~` expanded), else `~/.nymeria`; the working directory is never searched. From that root only the connection keys of its env files are read (D44).

## Why

Predictable; no backend import.
