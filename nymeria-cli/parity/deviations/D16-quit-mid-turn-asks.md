# D16: quit mid turn asks

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 4, lane B. `nym-cli` `chat/model/leave.rs` (`leave`, `answer_leave`, `stop_and_leave`, `leave_form`), `chat/model/panels.rs` (`Local::Leave`), `config.rs` (`LeaveChoice`, `load_leave_choice`, `save_leave_choice`), `chat/mod.rs` (`Effect::SaveLeaving`). Tests: `chat/model/tests/steering.rs` (`leaving_at_rest_never_asks`, `leaving_during_a_turn_asks_and_escape_or_ctrl_c_stays`, `each_answer_to_the_question_is_honored`, `stop_and_leave_waits_for_the_answer_and_keeps_what_came_back`, `a_second_leave_while_stopping_on_the_way_out_leaves_at_once`, `a_saved_answer_is_used_without_asking`), `config.rs` (`the_leave_choice_is_a_key_of_its_own_beside_the_python_clients`), `tests/chat_pty.rs` (`leaving_during_a_turn_asks_once_and_the_answer_can_be_kept`, `stop_and_leave_waits_for_the_stop_and_keeps_what_came_back_for_next_time`, `a_signal_during_a_turn_leaves_without_asking_and_the_turn_goes_on`).

## Python client

Quit mid-turn leaves the turn running silently.

## Rust client

- Ctrl+D, `/exit` or a bare `exit`, `quit` or `q` while a turn of the session runs opens a question of this client's own under the composer ("A turn is running"): leave it running, stop it and leave, stay, always leave it running, always stop it and leave. Escape or Ctrl+C stays. At rest nothing asks.
- "Stop it and leave" asks the stop (or, while this client's request is only queued, the withdrawal of D107) and leaves once it is answered or has failed, saying which; a second Ctrl+D meanwhile leaves at once. What the stop hands back goes to the history file, so Up finds it in the next session (D76).
- An "always" answer is kept in `cli.json` as `nym_leave_during_turn` (`running` or `stop`), written through `config::update`, and used from then on without asking; the line on the way out says it was saved, or why not. The Python client's `cli.json` writers merge into the file, so they keep the key.
- A signal never asks: the turn is left running, the terminal restored, exit 128 plus the signal.

## Why

Surprise: leaving silently strands a running turn and anything queued behind it. The question is asked once; the remembered answer is for those who always want the same.
