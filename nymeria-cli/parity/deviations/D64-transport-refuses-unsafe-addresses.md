# D64: the transport refuses unsafe addresses and never proxies loopback

- **Area:** Transport
- **Status:** implemented
- **State:** Built and tested in `nym-protocol` (`client.rs`).

## Python client

Takes the backend address as given: an address with a user and password in it is used, a loopback backend can be sent through a proxy named in the environment, and every connection failure reads the same.

## Rust client

- An address carrying user information (`http://user:pass@host`) is refused: the token is the only credential, and such an address ends up in logs and titles.
- A loopback backend is always reached directly, whatever proxy the environment names. Other addresses follow the environment's proxy settings.
- A certificate failure is told apart from a backend that is down: it is never retried and names the address.

## Why

The token must not travel through a proxy on its way to the same machine, and a mistyped address should fail with a reason, not half work.
