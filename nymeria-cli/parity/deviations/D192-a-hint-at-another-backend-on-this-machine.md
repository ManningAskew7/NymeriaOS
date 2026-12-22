# D192: the hint at another backend on this machine asks without a token and does not vouch for what answers

- **Area:** Connection
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `nearby.rs` (`Nearby`, `hint`), `chat/loader.rs` (at startup), `chat/link_io.rs` (`Here::failed`: `/login`, `/reconnect`). Tests: `nearby/tests.rs`, `chat/loader.rs` (`a_launch_that_waits_looks_elsewhere_once`, `a_stuck_launch_looks_elsewhere_unless_its_backend_is_fine`), `chat/link_io/tests.rs` (`a_login_that_reaches_nobody_names_a_backend_that_answers_elsewhere_here`, `a_reconnect_that_reaches_nobody_names_one_too_and_never_the_sessions_own`, `a_refused_token_is_no_reason_to_look_elsewhere`), `tests/offline_pty.rs` (`a_launch_whose_backend_is_gone_names_one_that_answers_elsewhere_and_login_goes_there`).

## Python client

`suggest_reachable_backend` (`transport/api.py` line 1325): when a loopback address fails, it asks `/health` at the install's `API_PORT`, `NYMERIA_API_URL`, port 8000 and the addresses of the saved profiles, in that order, those on this machine only, and adds `A Nymeria backend is running at <url>. Run /login <url> to switch to it.` (`commands/connection.py`; the startup notice is worded alike). Each request carries `Authorization: Bearer health-probe`; `0.0.0.0` counts as this machine.

## Rust client

The same addresses in the same order, with these differences:

- The request carries no `Authorization` header and no user, not even a stand-in. Any program may have the port.
- Of the answer only whether it is a health answer that says it is up is used. None of its text is shown, no redirect is followed, and the wording does not vouch for it: `A backend answers at <url>. If that is the one you meant, /login <url> connects to it.` `/login` then asks before a token goes anywhere, unless the login saved for that very address has one.
- `localhost` and `127.0.0.1` are one address, asked once. `0.0.0.0` is not this machine (as in D101). Neither the address that failed nor the one the session is connected to is asked.
- Each address has 750 ms and all of them 2 s. A launch looks once, beside its first pause before trying again, not at every retry; a failed `/login` or `/reconnect` is answered when the look is over. Neither holds up the composer.
- A launch that ends with an error (a setting given for this run, D17), `nym -m`, `nym list` and `nym --export` do not look.
- `NYM_NEARBY_PORT` names a port to ask in place of 8000. The tests set it, so that they never ask a backend running on the machine they run on.

## Why

A hint is a guess about the user's own machine. It is worth one short look, and worth nothing if it can leak a login or put a stranger's words on the screen.
