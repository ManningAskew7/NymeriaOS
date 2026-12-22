# D190: `/doctor api` says where the address and the token came from, not a startup notice

- **Area:** Connection
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `config.rs` (`Source`, `Origin`, `Connection::origin`), `connect.rs` (`Live::token`), `chat/model/doctor.rs` (`origin_rows`), `chat/link_io.rs` (`finish`: the origin after a `/login` or `/reconnect`). Tests: `config.rs` (`the_default_url_uses_the_installs_port`), `chat/model/tests/offline.rs` (`doctor_api_names_where_the_address_and_the_token_came_from`, `doctor_api_follows_a_login_and_a_logout`), `chat/link_io/tests.rs` (`a_connection_says_where_its_address_and_token_came_from`).

## Python client

- When the address or the token came from one of the install's env files, a session that connected prints one notice at startup naming the file (`transport/api.py` lines 980 to 996). Any other source is named only when it fails.
- `/doctor api` shows the connection label and the health check's outcome.

## Rust client

- Nothing is said at startup.
- `/doctor api` has two rows, `Address from` and `Token from`, connected or not. Each names the one source in use: the flag (`--api-url`, `--api-key`), the variable by its name, the variable with the env file it was read from, the saved login, `/login`, this install's own sign-in, the default, or, for the default address on a port `API_PORT` gives, where that is set. They follow a `/login`, `/reconnect` and `/logout`; with no token the row reads `(no token)`.
- Never the token, nor a part or a length of it.
- An error about an address or a token still names its source, as before.

## Why

The notice answered one case of the question "which backend am I on, and why", at the one moment nobody is asking it, on every launch of an install whose env file is the normal way in. A row that is there for every source, when asked, answers all of them.
