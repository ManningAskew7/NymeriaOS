# D72: a failed turn hands waiting messages back

- **Area:** Queue
- **Status:** implemented
- **State:** Milestone 2, with the interim local queue (steering arrives in milestone 4). `nym-cli` `chat/model.rs` (`turn_ended`, `stopped`). Tests: `chat/model/tests.rs` (`a_failed_turn_hands_waiting_messages_back`, `a_stop_hands_waiting_messages_back_and_sends_none`, `a_message_the_backend_never_took_returns_to_the_composer_ahead_of_what_waited`).

## Python client

After a turn that ended in an error, the next waiting message is sent anyway (`app.py:1514-1535`); only a stop or a recall holds the queue (backlog #16).

## Rust client

A turn that ends in an error or a stop hands every waiting message back to the composer, joined in order below the draft, and sends none. A message the backend never took (a refused request) comes back the same way, ahead of what waited behind it. Only a turn that completes sends the next one.

## Why

A follow-up was written for the reply the user expected. After a failure (a lapsed login, a refused model) sending it blind repeats the failure or answers a question that was never asked.
