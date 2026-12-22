# D72: a failed turn hands waiting messages back

- **Area:** Queue
- **Status:** implemented
- **State:** Milestone 2; since milestone 4 lane B the steering machine owns every waiting message and the session carries out its hand-backs: `nym-cli` `chat/model/turn.rs` (`turn_ended`), `chat/model/steer.rs` (`stopped`, `returned`). Tests: `chat/model/tests.rs` (`a_failed_turn_hands_waiting_messages_back`, `a_stop_hands_waiting_messages_back_and_sends_none`, `a_message_the_backend_never_took_returns_to_the_composer_ahead_of_what_waited`), `chat/model/tests/steering.rs` (`a_stop_brings_a_sent_message_back_once_whichever_report_comes_first`). The machine: `nym-core` `steering/mod.rs` (`send_what_waited`), tests `steering/tests.rs` (`a_failed_turn_hands_back_what_waited_instead_of_sending_it`, `nothing_is_sent_into_a_late_turn_shown_while_its_stop_is_out`), queue scripts `failed-turn-with-messages-waiting` and `typed-after-the-stop-answered` (`rust` values).

## Python client

After a turn that ended in an error, the next waiting message is sent anyway (`app.py:1514-1535`); only a stop or a recall holds the queue (backlog #16).

## Rust client

A turn that ends in an error or a stop hands every waiting message back to the composer, joined in order below the draft, and sends none. A message the backend never took (a refused request) comes back the same way, ahead of what waited behind it. Only a turn that completes sends the next one.

## Why

A follow-up was written for the reply the user expected. After a failure (a lapsed login, a refused model) sending it blind repeats the failure or answers a question that was never asked.
