# D18: thread claimed on first send

- **Area:** Lifecycle
- **Status:** implemented
- **State:** One-shot in milestone 1 (`nym-cli` `oneshot.rs`; `tests/modes.rs` `a_message_without_a_thread_claims_a_new_one_then_sends_to_it`, `a_new_thread_that_cannot_be_claimed_is_never_sent_to`), the chat session in milestone 2 (`turn_io.rs` `claim_first`, `chat/model.rs`; `tests/chat_pty.rs` `a_new_thread_is_claimed_before_its_first_message`, `a_refused_claim_sends_nothing_and_gives_the_message_back`; `session_pty.rs` `a_bare_launch_connects_shows_the_welcome_and_asks_only_who_it_is`).

## Python client

Claims a new thread on every launch, before anything is sent, so a launch that is closed again leaves an empty thread behind. A claim that fails is ignored and the message is sent anyway.

## Rust client

A launch that sends nothing asks the backend only to read: it creates and claims nothing. A new thread is claimed when its first message is about to be sent. If that claim is refused, the message is not sent: the one-shot ends with the reason (exit status 1), and the chat session shows the reason in the reply, puts the message back in an empty composer and stays on no thread.

## Why

No empty threads. And a thread that could not be claimed for the terminal would otherwise be created unclaimed by the send, which is the state the claim exists to prevent.
