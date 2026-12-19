# D26: no upward root search

- **Area:** Files
- **Status:** planned

## Python client

Walks up from the working directory to find a source checkout.

## Rust client

`--root`, the environment variable, or `~/.nymeria` only.

## Why

Predictable; no backend import.
