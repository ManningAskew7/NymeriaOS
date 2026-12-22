# D192: the hint at another backend on this machine asks without a token and does not vouch for what answers

- **Area:** Connection
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `nearby.rs` (`Nearby`, `hint`, `last_words`), `chat/loader.rs` (at startup), `app.rs` (`connect`: `-m`, `list`, `--export`), `chat/link_io.rs` (`Here::failed`: `/login`, `/reconnect`). Tests: `nearby/tests.rs`, `chat/loader.rs` (`a_launch_that_waits_looks_elsewhere_once`, `a_stuck_launch_looks_elsewhere_unless_its_backend_is_fine`, `a_launch_that_waits_and_is_then_stuck_looks_and_says_so_once`, `a_look_that_is_held_up_does_not_hold_up_the_next_try`), `chat/link_io/tests.rs` (`a_login_that_reaches_nobody_names_a_backend_that_answers_elsewhere_here`, `a_reconnect_that_reaches_nobody_names_one_too_and_never_the_sessions_own`, `a_refused_token_is_no_reason_to_look_elsewhere`), `tests/offline_pty.rs` (`a_launch_whose_backend_is_gone_names_one_that_answers_elsewhere_and_login_goes_there`, `a_launch_that_ends_for_its_address_names_the_other_backend_under_the_error`, `a_login_that_fails_in_a_session_names_a_backend_that_answers_elsewhere`), `tests/modes.rs` (`a_mode_that_reaches_nobody_names_a_backend_that_answers_elsewhere_on_this_machine`, `a_mode_that_fails_for_another_reason_looks_nowhere_else`, `a_port_that_never_answers_does_not_hold_up_a_failed_mode`).

## Python client

`suggest_reachable_backend` (`transport/api.py` line 1325): when a loopback address fails, it asks `/health` at the install's `API_PORT`, `NYMERIA_API_URL`, port 8000 and the addresses of the saved profiles, in that order, those on this machine only, and adds `A Nymeria backend is running at <url>. Run /login <url> to switch to it.` (`commands/connection.py`; the startup notice is worded alike). Each request carries `Authorization: Bearer health-probe`; `0.0.0.0` counts as this machine. It looks only when the address did not answer (`RECONNECTABLE_STARTUP_CODES`, `transport/api.py` line 157: no connection, or a connection that broke); an address where something else answers gets no hint. A launch whose address comes from a flag or the environment ends with the error alone; a one-shot with a saved login gives the hint in place of the error, naming `/login` although it has no prompt to type it at (`app.py` line 320).

## Rust client

The same addresses in the same order, with these differences:

- The request carries no `Authorization` header, no user and no `X-Nymeria-Client-Id` (the random id this process names itself by to its backend), not even a stand-in. What it does carry is `User-Agent: nym/<version>`. Any program may have the port.
- Of the answer only whether it is a health answer that says it is up is used. None of its text is shown, no redirect is followed, and the wording does not vouch for it: `A backend answers at <url>. If that is the one you meant, /login <url> connects to it.` Doing so sends that address no token it was not given: `/login` asks for one first, unless the login saved for that very address has one (D101).
- `localhost` and `127.0.0.1` are one address, asked once. `0.0.0.0` is not this machine (as in D101). Neither the address that failed nor the one the session is connected to is asked.
- Each address has 750 ms and all of them 2 s. A launch looks once, whatever it goes through: beside its first pause before trying again, not at every retry, and not again when what answers later turns out to be no backend; a failed `/login` or `/reconnect` is answered when the look is over. Neither holds up the composer.
- It looks when nothing answers and also when what answers is not a backend, or is one that fails (Python only for the first).
- A launch that ends because of its address looks too: one with an address given for this run (D17), and `nym -m`, `nym list` and `nym --export` with any address. All of them together then have 1 s, since the shell waits for it. The hint is a second line under the error, and names the flag, for there is no session to type `/login` in: `A backend answers at <url>. If that is the one you meant, pass --api-url <url>.` A launch, unlike `/login`, sends the saved token to the address it is given (both clients, MATRIX CN04; whether to stop that is the open decision #741). So when this launch would have used a token saved for another address, the hint asks for one along with the address: `... pass --api-url <url> and a token for it with --api-key (the saved login is for another address).` The exit status is the error's. A launch that ends for another reason (a refused token, no sign-in, a thread that does not exist) does not look.
- `NYM_NEARBY_PORT` names a port to ask in place of 8000 (digits only, as `API_PORT`; anything else counts as not set). The tests set it, so that they never ask a backend running on the machine they run on.

## Why

A hint is a guess about the user's own machine. It is worth one short look, and worth nothing if it can leak a login or put a stranger's words on the screen.
