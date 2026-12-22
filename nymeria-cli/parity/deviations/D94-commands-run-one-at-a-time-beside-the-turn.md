# D94: commands run one at a time beside the turn, and the bar names the one out

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3, session lane. `nym-cli` `chat/model/commands.rs` (`forward`, `next_command`, `command_done`, `CommandLine`), `chat/model/bar.rs` (`notice`), `chat/model.rs` (`outcome`), `chat/mod.rs` (`Effect::Execute`, the exit lines). Tests: `chat/model/tests/commands.rs` (`commands_run_one_at_a_time_in_the_order_typed_and_the_bar_names_the_one_out`, `escape_or_ctrl_c_with_only_a_command_out_says_it_cannot_be_stopped`, `a_command_whose_call_failed_is_an_error_entry_and_the_next_one_runs`, `a_command_typed_during_a_turn_runs_at_once_and_lands_after_the_reply`), `tests/commands_pty.rs` (`a_command_typed_during_a_reply_runs_at_once_and_lands_after_it`, `leaving_while_a_command_is_out_says_so`).

## Python client

Each submitted line runs in a task of its own (`repl_runtime.py` `_handle_submission_async`), so a command typed during a turn runs at once, and a second command typed before the first answered runs beside it: their results print in the order the server answers. Nothing on the bar says a command is out, and leaving does not mention one.

## Rust client

- A command typed during a turn runs at once, as in Python; its result lands after the reply's rows, drawn collapsed until the reply settles, so the reply goes on in view above it (D89).
- Commands run one at a time, in the order typed: the next is sent when the one out has answered. The bar says `Running /thread rename...` (`(2 more waiting)` when more wait), with the command's words only, never its arguments, which may be a secret.
- Escape or Ctrl+C with no turn running and a command out says that the command cannot be stopped (the server has no way to stop one) rather than seeming to do nothing. With a turn running they stop the turn, as before.
- A call that fails on the way (the backend unreachable, a 500) is an error entry naming the reason, and the next command runs; the line is in the history to send again, unless the secret rule kept it out (D82).
- Leaving with a command out says it is still running on the server and its result is not shown; commands typed and not sent are counted.

## Why

Results in the order typed keep the transcript readable, and a form chain's steps can never overtake each other. Saying what is out, and that it cannot be stopped, keeps Escape and Ctrl+C from looking broken while a slow command (a provider test) runs.
