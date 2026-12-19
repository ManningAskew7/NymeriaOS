# D63: `nym list` prints the server's listing

- **Area:** Commands
- **Status:** implemented
- **State:** Built and tested in milestone 1 (`nym-cli` `list.rs`).

## Python client

`nymeria cli list` forwards `/thread list` and shows the result through its command-output renderer.

## Rust client

`nym list` forwards `/thread list` and prints the server's text line for line (cleaned of control sequences, a leading heading marker removed). A failed command is printed on standard error with exit status 1.

## Why

D03: listings are server commands. The result is line-oriented text with space-aligned columns, which a markdown renderer would join and collapse, so it is printed as it is. A status for a failed listing lets a script tell.
