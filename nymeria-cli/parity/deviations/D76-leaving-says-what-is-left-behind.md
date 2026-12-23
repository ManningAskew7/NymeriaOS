# D76: leaving says what is left behind

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 2; the resume hint for a thread a command changed, milestone 3; the steering lines, milestone 4 lane B. `nym-cli` `chat/mod.rs` (`run`), `chat/model.rs` (`resume_thread`), `chat/model/leave.rs` (`farewell`), `chat/screen.rs` (`leave`). Tests: `tests/chat_pty.rs` (`a_signal_during_a_turn_leaves_without_asking_and_the_turn_goes_on`, `leaving_says_what_is_still_queued_on_the_server_and_what_was_not_sent`, `stop_and_leave_waits_for_the_stop_and_keeps_what_came_back_for_next_time`), `chat/model/tests/steering.rs` (`the_leaving_lines_say_what_is_still_queued_and_what_was_saved`, `leaving_keeps_nothing_that_may_hold_a_secret_and_says_so`), `tests/commands_pty.rs` (`a_command_that_changed_the_new_thread_leaves_a_resume_line_for_it`), `chat/model/tests/crossings.rs` (`a_command_that_changed_the_new_thread_makes_it_the_one_to_resume`), `chat/screen.rs` (`leaving_prints_what_was_still_live_and_erases_the_footer`, `leaving_while_the_reply_is_open_prints_a_held_result_whole`).

## Python client

Leaving prints "Goodbye!" for the exit words and the resume hint `Use nymeria cli --resume <id> to return to this thread.` (`repl_runtime.py:2320`, `2381-2388`), the id as it is, for the open thread once it exists: a new one that nothing was sent to and no command wrote to gets no hint, in both clients. A turn still running is not mentioned.

## Rust client

No farewell line. The part of a reply that was still streaming stays in scrollback where it stood, with a command result held under it printed whole (D89); only the footer is erased. When a turn of the session is still running, one line says it goes on at the server and its reply will be in the thread; after "stop it and leave" (D16) the line says what the stop did instead. Then one line each, when there are any: messages sent into the turn and still queued on the server (the turn will pick them up), a command still running, commands typed and not sent, messages waiting here that were never sent, and messages a stop on the way out brought back. The last two say that Up recalls them next time: they are in the history file. A message that may hold a secret (a `/login`, a command line with a token in it) is never written there; its line says `It may hold a secret, so it was not kept.` instead. A choice saved at the question says so. The resume hint is last, in this client's words: `Resume with: nym -r <id>`, the id one shell word (quoted when it must be, `chat/mod.rs` `shell_word`, test `the_resume_hint_is_one_shell_word`). It names the thread on screen, or, before the first message, the new thread when a command's result said it changed it (a state hint: a model, a label, a setting); with neither, the server holds no such thread and there is no hint.

## Why

Text the user was reading should not vanish because they left, and a message that never left the client must not look delivered.
