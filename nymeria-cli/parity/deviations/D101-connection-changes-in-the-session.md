# D101: connection changes in the session (`/login`, `/reconnect`, `/account switch`)

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane B. `nym-cli` `chat/model/link.rs` (the commands, the local forms, what a change does to the session), `chat/link_io.rs` (the work: proving, saving, opening the launch's thread), `login.rs` (`prove`, `durable`, `Secret`, the refusal texts), `config.rs` (`save_active_profile`, through `update`). Tests: `chat/model/tests/lane.rs` (the login, wait, failure, same-place, moved, first-connection and switch tests), `chat/link_io/tests.rs`, `login/tests.rs`, `config.rs` (`a_login_saves_into_a_file_the_python_look_savers_wrote_without_a_version`), `tests/link_pty.rs` (`a_typed_token_connects_and_is_kept_only_in_the_saved_login`).

## Python client

- `/login` prompts inline (`API URL [default]:`, then a secret `API token (empty to cancel):` prompt), tries the saved token first on a loopback address, proves the token, swaps a short-lived one for a personal token, saves, turns local sign-in back on and swaps the client in (`commands/connection.py`). The thread stays the one it was, whatever backend or identity the new client reaches.
- `/account switch <user-id>` asks `/me` as that user, then switches the user and keeps the thread id (`account.py`, `app.py` `switch_user`).
- A failed connection may add "A Nymeria backend is running at ...: Run /login ... to switch to it." (`suggest_reachable_backend`).
- The prompts block the REPL; nothing waits behind them.

## Rust client

- The address and token steps are forms of this client's own, drawn as the server's forms are (D96); the token step is masked. What is typed in them never goes to the server as a command and is never kept in history. An empty step or Escape cancels (`Login cancelled.`, plus why the saved token did not do, when one was tried). An address or option `/login` cannot use is refused at once and the line is not kept.
- A change waits for what is running (a turn or another command: `/login has to wait: ...`). While a change runs nothing is sent: messages queue (`Queued (n waiting): sent once /login has answered.`) and commands wait.
- A change that reaches another backend or identity starts a new thread (a thread id belongs to the account that claimed it) and hands lines that waited back to the composer instead of sending them as someone else. The same backend and identity keep the thread. A first connection (the launch could not connect) opens the thread the launch asked for (`-r`, `-c`) and sends what waited.
- `/account switch` proves the user (`/health`, then `/me` acting as them) before anything changes; offline it says `Not connected: /login connects first.`
- `/reconnect` follows the launch's own policy: the saved login, else this machine's sign-in when the session's address is this machine and local sign-in is on.
- A failure changes nothing: no byte of `cli.json`, not the client, not the thread.
- The token travels in `Secret` (hidden `Debug`, no `Display`) and is written only into `cli.json`, through `config::update`.
- The "a backend is running at ..." hint is not ported (open gap).

## Why

A form keeps the session drawn and the token off the screen in a client that never blocks its loop. Sending a waiting message, or a thread id, to an account it was not meant for would leak it or fail.
