# D18: a message whose new thread cannot be claimed is not sent

- **Area:** Lifecycle
- **Status:** implemented
- **State:** One-shot in milestone 1 (`nym-cli` `oneshot.rs`; `tests/modes.rs` `a_message_without_a_thread_claims_a_new_one_then_sends_to_it`, `a_new_thread_that_cannot_be_claimed_is_never_sent_to`), the chat session in milestone 2 (`turn_io.rs` `claim_first`, `chat/model.rs`; `tests/chat_pty.rs` `a_new_thread_is_claimed_before_its_first_message`, `a_refused_claim_sends_nothing_and_gives_the_message_back`; `session_pty.rs` `a_bare_launch_connects_shows_the_welcome_and_asks_only_who_it_is`). The launch itself is no difference any more: since 2026-12-23 the Python client claims nothing until its first message either.

## Python client

Claims a new thread right before its first message, in the session and in a one-shot. A claim that fails is ignored: the message is sent anyway, and the session tries the claim again with the next one.

## Rust client

Claims at the same moment. If that claim is refused, the message is not sent: the one-shot ends with the reason (exit status 1), and the chat session shows the reason in the reply, puts the message back in an empty composer and stays on no thread.

## Why

A thread that could not be claimed for the terminal would otherwise be created by the send without the terminal's mark, which is the state the claim exists to prevent.
