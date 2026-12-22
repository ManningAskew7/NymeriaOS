# D125: `/undo` asks in a step of this client's own, waits for a running turn, and leaves scrollback alone

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 4, lane C; the rewind by message since the milestone 4 review fixes (the rules in D124). `nym-cli` `chat/model/rewind.rs` (`undo`, `history_read`, `answer_undo`, `rewound`, `head`), the question in `chat/model/panels.rs` (`Local::Undo`), the screen `chat/screen.rs` (`removed`) and `nym-render` `transcript/mod.rs` (`TranscriptView::removed`). Tests: `chat/model/tests/rewind.rs` (`undo_asks_quoting_the_message_the_history_named_then_reads_again_and_rewinds`, `a_turn_that_ran_while_undo_asked_stops_the_rewind`, `undos_question_quotes_a_short_head_of_a_long_message`, `undo_with_yes_does_not_ask_and_other_words_are_a_usage_error`, `escape_on_the_question_removes_nothing`, `a_refused_rewind_says_the_servers_sentence_and_changes_nothing`, `while_the_thread_is_read_or_rewound_nothing_typed_starts_and_no_command_runs`, `a_failed_rewind_says_what_became_of_the_thread_first`), `chat/screen.rs` (`an_exchange_taken_out_stays_printed_and_what_followed_is_not_printed_again`, `an_exchange_taken_out_from_behind_a_clear_leaves_what_follows_shown`), `tests/attach_pty.rs` (`undo_asks_then_rewinds_and_says_what_it_removed`).

## Python client

`commands/conversation.py` `_handle_undo`: without `--yes` (or `-y`) it answers `Confirmation required for /undo. Re-run with --yes to proceed.`; with it, it rewinds one step and says `Undid last exchange.`. `app.py` `_undo_last_exchange_from_renderer` cuts the renderer's state from the last user message before the last reply, dropping everything after it. Nothing stops it while a turn runs.

## Rust client

- It takes back exactly the message of the client's last exchange, or nothing, by the rules of D124: the history is read and the message matched before anything is asked, and the rewind names it (`to_message_id`).
- Without `--yes` (`-y`, any case) it asks in a step of this client's own under the composer, quoting the message that will be removed by a short head (one line, cleaned, at most 40 cells: `Remove "please summarise the meeting notes fr..." and its reply?`, so the row fits 80 columns), drawn as a form (D96): Enter reads the history again and removes only if the thread still ends with that message, Escape keeps (`Nothing was removed.`). Its usage is Python's (`Usage: /undo [--yes]`); its refusals are this client's (`There is nothing to undo.`, `This thread has no messages yet. Send one first.`, D197).
- Refused, the line kept, while a turn runs or messages wait, as `/retry` is (D124).
- The state drops the exchange the server dropped: the last reply, the user message before it, and the turn's own summary and notices; notes after the turn (a background turn, a connection note) and command answers after it stay. `removed: 0` drops nothing. Scrollback is never touched: the rows stay printed, nothing after them is printed again, and `/redraw` draws the transcript without them. The answer says so with the server's count: `Removed the last exchange from the thread (2 messages). Its rows stay on screen; /redraw prints the transcript without it.`
- A refused rewind (409 while a turn holds the thread, 404 when the exchange is gone) changes nothing: `Nothing was removed: <the server's detail>`, or the status where there is none. A request that failed without an answer may have removed the exchange, so it reads `Could not confirm the removal: <why>`.

## Why

This client never erases scrollback (the user's decision), so it says where the exchange went instead. A question in place keeps the user from retyping the command, and a rewind during a turn would race it.
