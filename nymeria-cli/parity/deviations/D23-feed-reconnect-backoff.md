# D23: feed reconnect backoff

- **Area:** Feed
- **Status:** planned

## Python client

Reconnect delay never grows.

## Rust client

Real backoff with a cap.

## Why

Bug.
