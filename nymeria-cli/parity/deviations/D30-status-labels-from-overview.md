# D30: status labels from overview

- **Area:** Status bar
- **Status:** planned
- **State:** The mapping is built in `nym-render` (`overview.rs`: `WelcomeInfo::from_overview`, `StatusInput::from_overview`, tests `overview_inputs.rs`); the app slice wires it, with no fallback.

## Python client

Falls back to backend configuration for provider, thinking and context labels.

## Rust client

Overview only.

## Why

No backend import.
