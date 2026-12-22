# D101: connection changes in the session (`/login`, `/reconnect`, `/account switch`)

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3b, lane B. `nym-cli` `chat/model/link.rs` (the commands, the local forms, what a change does to the session; since milestone 4 lane B what waits is the steering machine's, told of a new thread through `steer_thread`), `chat/link_io.rs` (the work: proving, saving, opening the launch's thread), `login.rs` (`prove`, `durable`, `Secret`, the refusal texts), `config.rs` (`save_active_profile`, through `update`). Tests: `chat/model/tests/lane.rs` (the login, wait, failure, same-place, moved, first-connection and switch tests), `chat/link_io/tests.rs` (`reconnect_proves_the_sessions_own_token_before_any_saved_login`, `reconnect_with_its_own_token_refused_uses_the_saved_login_and_says_so`, `reconnect_falls_back_only_on_a_refused_token_and_never_to_the_same_one`, `a_login_that_cannot_be_saved_issues_no_token`, `a_token_issued_for_a_login_whose_save_fails_is_revoked`, `a_saved_token_for_a_user_the_backend_does_not_know_asks_for_another`), `login/tests.rs` (`a_swapped_token_is_kept_or_revoked_never_left_live`), `config.rs` (`a_login_saves_into_a_file_the_python_look_savers_wrote_without_a_version`), `tests/link_pty.rs` (`a_typed_token_connects_and_is_kept_only_in_the_saved_login`).

## Python client

- `/login` asks for a token when the saved one is refused with 401, 403 or 404 (`transport/api.py`); `LOOPBACK_HOSTS` (`127.0.0.1`, `localhost`, `::1`, `0.0.0.0`) are the addresses where the saved token is tried unasked.
- A short-lived token is swapped before the save; a save that fails after the swap leaves the long-lived token issued.
- `/login` prompts inline (`API URL [default]:`, then a secret `API token (empty to cancel):` prompt), tries the saved token first on a loopback address, proves the token, swaps a short-lived one for a personal token, saves, turns local sign-in back on and swaps the client in (`commands/connection.py`). The thread stays the one it was, whatever backend or identity the new client reaches.
- `/reconnect` reconnects with the saved login, else says `No saved connection to reconnect to. Run /login first.`, whatever the session itself is connected with.
- `/account switch <user-id>` asks `/me` as that user, then switches the user and keeps the thread id (`account.py`, `app.py` `switch_user`).
- A failed connection may add "A Nymeria backend is running at ...: Run /login ... to switch to it." (`suggest_reachable_backend`).
- The prompts block the REPL; nothing waits behind them.

## Rust client

- The address and token steps are forms of this client's own, drawn as the server's forms are (D96); the token step is masked. What is typed in them never goes to the server as a command and is never kept in history. An empty step or Escape cancels (`Login cancelled.`, plus why the saved token did not do, when one was tried). An address or option `/login` cannot use is refused at once and the line is not kept.
- A change waits for what is running (a turn or another command: `/login has to wait: ...`). While a change runs nothing is sent: messages queue (`Queued (n waiting): sent once /login has answered.`) and commands wait.
- A change that reaches another backend or identity starts a new thread (a thread id belongs to the account that claimed it) and hands lines that waited back to the composer instead of sending them as someone else. The same backend and identity keep the thread. A first connection (the launch could not connect) opens the thread the launch asked for (`-r`, `-c`) and sends what waited.
- `/account switch` proves the user (`/health`, then `/me` acting as them) before anything changes; offline it says `Not connected: /login connects first.`
- `/reconnect` proves the session's own address and token again when it holds one (a session connected by `NYMERIA_CLI_API_KEY` or a flag has no saved login to fall back on, and before milestone 4 lane C was told to set the variable it was already using). A session that holds none (signed out, or never connected), or whose own token the backend refuses with 401 (revoked, or replaced by `nym login` or `nymeria cli login` in another terminal), follows the launch's policy: the saved login, unless it is the very token refused, else this machine's sign-in when the session's address is this machine and local sign-in is on. After a refusal the answer says which it used (`The session's token was refused, so the saved login was used.`), or, with nothing else to try, the refusal and `There is no other login to reconnect with.` Any other refusal (403, 404) or a backend that does not answer tries nothing else: another token cannot help.
- A failure changes nothing: no byte of `cli.json`, not the client, not the thread.
- This machine is `localhost`, the whole `127.0.0.0/8` range (every address in it is this machine) and `::1`; `0.0.0.0` is not, since what it reaches depends on the system and this decides where a saved token goes unasked. A 401, 403 or 404 for the saved token asks for another, as in Python.
- A short-lived token is swapped for a long-lived one only when `cli.json` can be written (a file this client understands, or none yet); otherwise the login lasts for the session, the typed token is kept as it is, and the answer says why. A save that still fails after the swap revokes the issued token (or, if the revoke fails too, names it: `run /account tokens revoke <prefix>`). `Saved` is said only after the save.
- The token travels in `Secret` (hidden `Debug`, no `Display`) and is written only into `cli.json`, through `config::update`.
- A failed connection to this machine is followed by a hint at a backend that answers at another of its addresses (D192), except the one the session is connected to.
- A 403 is about who the token may act as (the backend answers it for a user the token's account may not name), so the advice is another user, never another token.

## Why

A form keeps the session drawn and the token off the screen in a client that never blocks its loop. Sending a waiting message, or a thread id, to an account it was not meant for would leak it or fail.
