# D04: help shows server cards

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3. `/help` and `/h` route to the client (`nym-core` `command/route.rs`, `Owned::Help`); `/help`, `/help all [category]` and `/help <server command>` are forwarded as typed, and the listings get the client's own commands under the category each names (`command/owned.rs` `OWNED`; `nym-cli` `chat/help.rs` `merge`, in the index line, the category's table, or a new section in its sorted place); `/help <a command of this client's>` is answered here (`chat/help.rs` `card`). Commands this build does not run yet are listed and marked "in a later build of this client". Tests: `chat/help.rs` tests, `chat/model/tests/commands.rs` (`help_listings_are_the_servers_with_this_clients_commands_added`, `help_for_this_clients_own_command_is_answered_here`), `tests/commands_pty.rs` (`help_lists_the_servers_commands_with_this_clients_own`). The bare word `help` shows the keys (D97).

## Python client

Local `/help` shadows server help.

## Rust client

Server cards plus local entries.

## Why

Reachability.
