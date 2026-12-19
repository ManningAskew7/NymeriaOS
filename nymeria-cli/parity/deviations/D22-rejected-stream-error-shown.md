# D22: rejected stream error shown

- **Area:** Transport
- **Status:** implemented
- **State:** Milestone 1 (one-shot), milestone 2 (chat). `nym-protocol` `client.rs` (`open_stream`, `reject`), `error.rs` (`Rejection`); tests `nym-protocol/tests/client.rs` (`a_refused_chat_gives_the_server_message_and_for_429_the_retry_delay`, `a_long_refusal_body_is_read_only_in_part`), `nym-cli/tests/modes.rs` (`a_refused_message_is_an_error_in_both_formats`), `turn_io.rs` (`a_refused_message_is_one_error_and_says_whether_the_backend_took_it`).

## Python client

Error body of a rejected stream unread.

## Rust client

When the chat request is refused before its stream starts, the body is read (up to 64 KiB, within the plain request bounds) and the server's own message is taken from it: the `detail` text, a validation list's messages, a `message` or `error` field, or else the body text, at most 2,000 characters. It is shown as `HTTP <status>: <message>`, as the turn's error in the chat session and in the one-shot as `Error: ...` on standard error or an `error` object in JSON. A refused rejoin or feed connection is read the same way.

## Why

Bug.
