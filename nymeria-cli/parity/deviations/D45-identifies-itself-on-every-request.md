# D45: every request names the client

- **Area:** Transport
- **Status:** implemented
- **State:** Built and tested in `nym-protocol` and `nym-cli` `connect.rs`; user-facing since milestone 1.

## Python client

Sends no client id on its requests (only when subscribing to the account feed) and no user agent of its own. Its own actions therefore come back to it on the feed as if another client had made them.

## Rust client

Every request carries `X-Nymeria-Client-Id` (one value for the life of the process, the same one the feed subscribes with) and `User-Agent: nym/<version>`. `X-Nymeria-Act-As` is sent on every request, `/health` included (where the server ignores it), but only when the launch names a user other than `default`. The Python client sends it always, `default` too, so an admin account other than `default` whose saved profile says `default` sees `default`'s threads there and its own here. The chat request body carries no `user_id`: the server takes the user from the token.

## Why

The backend stamps the client id on what a request causes and the feed drops events whose origin is the subscriber. That is what lets the client tell another device's message from its own echo without the timers the Python client needs. The user agent makes the client visible in server logs.
