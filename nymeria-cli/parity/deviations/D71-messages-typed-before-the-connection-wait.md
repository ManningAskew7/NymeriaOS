# D71: messages typed before the connection wait for it

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 2. `nym-cli` `chat/model/commands.rs` (`submit`), `chat/model/launch.rs` (`connected`, `stuck`). Tests: `chat/model/tests.rs` (`messages_typed_before_the_connection_go_out_in_order_one_turn_at_a_time`, `the_launch_says_where_it_stands`), `tests/chat_pty.rs` (`the_composer_is_there_before_the_backend_answers_and_early_messages_go_out_in_order`). Facts that cannot be read: `tests/session_pty.rs` (`an_overview_that_cannot_be_read_is_a_warning_not_the_end`), `chat/loader.rs` (`an_account_overview_that_hangs_does_not_hold_the_launch`).

## Python client

The prompt appears once the client has connected or given up. A message sent while disconnected is answered with "Not connected. Run /login ..." and dropped (`transport/disconnected.py:72-84`). The header's facts are fetched at startup with a 5 second bound that `NYMERIA_HEADER_TIMEOUT` changes (`header.py` line 23).

## Rust client

The composer is on screen before any request is made. A message submitted while the backend is being reached waits and is sent once connected, in order, one turn at a time. When the launch cannot connect at all (a refused saved login), nothing is accepted: the text stays in the composer, what waited is handed back to it, and a notice says it cannot be sent. The thread's facts are read beside its history, within the ordinary bounds of D46, and their failure is a warning (MD29). A launch with no thread to open reads the account's instead, and goes on without them after 3 seconds. `NYMERIA_HEADER_TIMEOUT` is not read.

## Why

PLAN expected behaviors 1 and 3: typing should never wait for the network. A message is only held when it can still be delivered in this session.
