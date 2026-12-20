# D80: the slash panel closes and sends what was typed

- **Area:** Input
- **Status:** planned
- **State:** Panel logic built, drawing and keys not (milestone 3, rendering and session lanes). `nym-core` `command/panel.rs` (`SlashPanel`, `usage_hint`), `command/catalog.rs` (rows), `command/owned.rs` (the client's own rows). Tests: `nym-core/tests/command_panel.rs`, which pins the Python panel's row lists on the recorded catalog.

## Python client

- Escape with the panel open does not stop the turn, and the panel stays open while the draft starts with `/`.
- Enter on a row first writes the row's spelling into the composer: `/Thread Show` is sent as `/thread show`.
- The rows include the client's endpoint wrappers (`/history`, `/model set`, ...) and its own command texts ("Exit the CLI"); `/help` reads `/help [query]`.

## Rust client

- Escape closes the panel until the draft changes; it does not stop the turn either.
- Enter on a row that is the draft's own spelling sends the draft as typed, case included; on any other row it sends that row (or writes it in and waits, for a command that needs input, as Python does).
- The client's own rows are PLAN 4.12's list (`/transcript` is new; the endpoint wrappers are server commands, D03), in this client's words; `/help` shows the server's usage, `/help [command|all [category]]` (D04).
- Catalog text is cleaned once, when the catalog is read (the D54 rule, with line breaks and tabs made spaces).

## Why

The plan's expected behavior is that Escape closes the panel. Sending the typed spelling keeps the rule that a forwarded line is the user's text (D01).
