# D125: `/undo` asks in a step of this client's own, waits for a running turn, and leaves scrollback alone

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 4, lane C. `nym-cli` `chat/model/rewind.rs` (`undo`, `answer_undo`, `rewound`), the question in `chat/model/panels.rs` (`Local::Undo`), the screen `chat/screen.rs` (`removed`) and `nym-render` `transcript/mod.rs` (`TranscriptView::removed`). Tests: `chat/model/tests/rewind.rs` (`undo_asks_first_then_rewinds_and_drops_the_exchange`, `undo_with_yes_does_not_ask_and_other_words_are_a_usage_error`, `escape_on_the_question_removes_nothing`, `a_refused_rewind_says_the_servers_sentence_and_changes_nothing`, `while_a_rewind_is_out_nothing_typed_starts_and_no_command_runs`, `a_rewinds_refusal_is_the_servers_detail_or_pythons_fallback`), `chat/screen.rs` (`an_exchange_taken_out_stays_printed_and_what_followed_is_not_printed_again`, `an_exchange_taken_out_from_behind_a_clear_leaves_what_follows_shown`), `tests/attach_pty.rs` (`undo_asks_then_rewinds_and_says_what_it_removed`).

## Python client

`commands/conversation.py` `_handle_undo`: without `--yes` (or `-y`) it answers `Confirmation required for /undo. Re-run with --yes to proceed.`; with it, it rewinds one step and says `Undid last exchange.`. `app.py` `_undo_last_exchange_from_renderer` cuts the renderer's state from the last user message before the last reply, dropping everything after it. Nothing stops it while a turn runs.

## Rust client

- Without `--yes` (`-y`, any case) it asks in a step of this client's own under the composer (`Undo the last exchange`, the message quoted), drawn as a form (D96): Enter removes, Escape keeps (`Nothing was removed.`). Its usage and refusals are Python's words (`Usage: /undo [--yes]`, `No exchange to undo.`, `No active thread is selected.`).
- Refused, the line kept, while a turn runs or messages wait, as `/retry` is (D124).
- The state drops the exchange the server dropped: the last reply, the user message before it, and the summary and notices after the reply; command answers after it stay. Scrollback is never touched: the rows stay printed, nothing after them is printed again, and `/redraw` draws the transcript without them. The answer says so with the server's count: `Removed the last exchange from the thread (2 messages). Its rows stay on screen; /redraw draws the transcript without it.`
- A refused rewind (409 while a turn holds the thread, 404 when the exchange is gone) shows the server's `detail`, else `Rewind failed (HTTP N).`, and changes nothing.

## Why

This client never erases scrollback (the user's decision), so it says where the exchange went instead. A question in place keeps the user from retyping the command, and a rewind during a turn would race it.
