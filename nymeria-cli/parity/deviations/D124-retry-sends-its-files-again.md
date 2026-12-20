# D124: `/retry` sends the last message's files again, keeps the new prompt as typed, and waits for a running turn

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 4, lane C. `nym-cli` `chat/model/rewind.rs` (`retry`, `retry_checked`, `rewound`, `rewind_refused`), the rewind in `chat/mod.rs` (`Effect::Rewind`), the state's cut `nym-core` `state/mod.rs` (`last_exchange`, `remove_last_exchange`). Tests: `chat/model/tests/rewind.rs` (`retry_rewinds_first_then_drops_the_exchange_and_sends_the_message_again`, `retry_sends_its_files_again_from_their_paths_checked_before_the_rewind`, `a_retry_whose_file_is_gone_stops_before_anything_is_rewound`, `retry_with_a_new_prompt_sends_it_exactly_as_typed`, `retry_and_undo_wait_while_a_turn_runs_or_messages_wait`, `a_retry_of_a_message_whose_files_this_session_did_not_send_is_refused`), `nym-core/tests/exchange_entries.rs` (`removing_the_last_exchange_*`), `tests/attach_pty.rs` (`retry_sends_the_last_message_again_with_its_file`), `tests/chat_pty.rs` (`a_retry_the_server_refuses_to_rewind_says_why_and_sends_nothing`).

## Python client

`commands/conversation.py` `_handle_retry` rewinds one step, drops the exchange from the renderer's state and sends `last_user.content` again, or `" ".join(args)`; the payload names the attachments (`retry_attachments`) but `app.py` sends the message alone, so the files are lost. The new prompt's spacing is folded to single spaces and its `@` tokens are sent as text. Nothing stops it while a turn runs: the server's 409 says the thread is busy.

## Rust client

- The last message is sent again with its files, read again from the paths it was sent with. They are checked first, in Python's order and words, and a file that is gone stops the retry before anything is rewound (`/retry stopped, nothing was removed: ...`), the line kept. A message whose files this session did not send (one from the thread's history) cannot have them read again and is refused.
- `/retry new prompt` sends the words after the command as typed, spacing kept, read as a typed message: its `@path` tokens attach their files (D120, D123).
- Refused, the line kept, while a turn runs, messages wait, a stop or a message is on its way, a command runs or a thread opens: `/retry has to wait: a turn is running.`. While the rewind is out nothing typed starts and no command runs.
- The answer says what was removed (`Removed the last exchange from the thread (2 messages); sending its message again.`), under the `/retry` line. A refused rewind (409, 404) shows the server's sentence and changes nothing. Scrollback is untouched (D125).

## Why

A retry that drops the files asks the model a different question. Folding the spacing changes what the user typed. A retry during a turn can only fail on the server or rewind the wrong exchange.
