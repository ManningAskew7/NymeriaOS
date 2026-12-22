# D20: local sign-in through the install's own command

- **Area:** Auth
- **Status:** implemented
- **State:** Built and tested in milestone 1 (`nym-cli` `local_signin.rs`, `connect.rs`; `nymeria cli-token` in the backend package).

## Python client

Signs itself in to a backend on the same machine by opening the install's account store in process: it mints a token, presents it to the backend, and keeps it only if that store then shows the token was checked.

## Rust client

Never opens the account store. For a backend on this machine and no configured token, it runs `nymeria cli-token --api-url URL --cli-config PATH --user-id ID` (the command named by `NYMERIA_CLI_HELPER`, else `nymeria` on the path; the install root this launch read is passed as `--root`). That command does the same mint, present, keep-or-revoke round trip with the same code the Python client uses and prints the token alone on standard output. `nym` saves the login itself (`cli.json`, owner-only) and says once that it signed in. Exit statuses: 0 with a token, 3 the backend is not answering (waited for), 4 this install cannot sign in (said, with the reason), 2 an install too old to have the command.

The same rules as the Python client's own sign-in hold:

- Only for a loopback address, never after a sign-out (`local_auto_login: false`), and never in place of a token or an address the user gave for this run.
- A token another terminal saved to `cli.json` for this backend (either spelling of its address: D101) since this launch began is used first, so two clients waiting on one backend share it and the second mints none.
- A saved token that the saved local backend refuses with 401 is replaced once.

The command runs in a process group of its own, so a Ctrl+C or a closing terminal ends `nym` and not a sign-in in mid-flight. `nym` waits 60 seconds for it and never kills it; the command has its own 20 second deadline, and a token it minted is either printed whole or revoked, whatever ends the run.

## Why

No schema coupling: the Rust client stays a pure API client, and the account store has one reader and writer, the Python package that owns it.
