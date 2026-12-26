# D30: status labels from overview

- **Area:** Status bar
- **Status:** implemented
- **State:** Milestone 1. `nym-render` `overview.rs` (`WelcomeInfo::from_overview`, `StatusInput::from_overview`), wired by `nym-cli` `chat/screen.rs`; tests `overview_inputs.rs`, `nym-cli/tests/session_pty.rs` (`the_welcome_and_the_bar_show_what_the_server_says_about_the_thread`, `an_overview_that_cannot_be_read_is_a_warning_not_the_end`), `chat/screen.rs` (`the_bar_shows_the_default_model_until_the_new_threads_turn_names_one`).

## Python client

Falls back to backend configuration for provider, thinking and context labels.

## Rust client

The welcome panel takes the provider, model, thinking and context labels from the thread overview, and the status bar its model, reasoning and context figures. With no thread open both take them from the account's overview (`GET /overview`), which says what a new thread starts with, and the bar keeps those for the thread the first message makes. The bar's context figures then follow this session's turns while one runs, and the server at rest; its model and effort are the server's (D199). Nothing is read from the backend's configuration. When the overview cannot be read, or a section of it failed, those labels are left out until a turn reports them.

## Why

No backend import.
