# D180: a request whose stream ends while it is still queued says where its reply will be

- **Area:** Queue
- **Status:** implemented
- **State:** Milestone 4. `nym-cli` `chat/model.rs` (`turn_ended`: the turn on screen still reads `queued` and no `done` came, so one notice is put in the transcript). The stream itself is finished, never rejoined: `nym-core` `turn.rs` (tests `nym-core/tests/turn_protocol.rs` `only_prompt_queued_proves_a_queued_request`, `a_queued_request_whose_stream_drops_is_over_and_is_not_called_lost`). Test of the line: `chat/model/tests.rs` (`a_message_left_queued_behind_another_turn_says_where_its_reply_will_be`).

## Python client

When the backend queues this client's message behind a turn already running on the thread, its stream carries `queued` (the bar reads `Waiting...`) and `prompt_queued`, then mirrors the turn ahead (`app.py` lines 1755 to 1789 render whatever the stream carries, unless the account feed is already drawing that turn). If the stream ends there, with no turn of its own and no `done`, nothing is said: the bar goes back to idle and the message's reply appears only if some later stream or the feed draws it.

## Rust client

The same stream ending puts one notice in the transcript: `The message is queued behind a turn already running on this thread. Its reply will be in the thread's history.` The reply so far is closed as finished, the composer is free, and nothing is sent again.

## Why

The message was accepted, not lost, yet nothing on screen would show its reply; without a word the user cannot tell a queued message from one that vanished, and may send it twice.
