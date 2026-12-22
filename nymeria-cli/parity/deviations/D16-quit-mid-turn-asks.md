# D16: quit mid turn asks

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 4, lane B; the way out after the milestone 4 review fixes. `nym-cli` `chat/model/leave.rs` (`leave`, `answer_leave`, `stop_and_leave`, `leave_once_answered`, `kept`, `farewell`, `leave_form`), `chat/model/steer.rs` (`stopped`, `withdrawn`: what the answer said), `chat/model/panels.rs` (`Local::Leave`), `config.rs` (`LeaveChoice`, `load_leave_choice`, `save_leave_choice`), `chat/mod.rs` (`Effect::SaveLeaving`); the machine's `stop_wanted()` (D74, D107) and `nym-core` `composer` (`remember`: no line twice). Tests: `chat/model/tests/steering.rs` (`leaving_at_rest_never_asks`, `leaving_during_a_turn_asks_and_escape_or_ctrl_c_stays`, `each_answer_to_the_question_is_honored`, `stop_and_leave_waits_for_the_answer_and_keeps_what_came_back`, `a_second_leave_while_stopping_on_the_way_out_leaves_at_once`, `a_saved_answer_is_used_without_asking`, `stop_and_leave_through_a_withdrawal_leaves_once_it_is_answered`, `stop_and_leave_sends_the_stop_a_request_that_left_the_queue_still_needs`, `stop_and_leave_goes_when_the_stop_it_waits_for_can_no_longer_be_sent`, `stop_and_leave_after_a_stop_that_came_too_early_waits_for_the_turn_to_take_the_thread`, `a_switch_that_lands_while_leaving_still_waits_for_the_stop_and_holds_what_is_typed`, `what_came_back_while_the_question_was_open_is_kept_whichever_way_the_session_leaves`, `what_waits_stays_while_the_question_about_leaving_is_open`), `composer/tests.rs` (`remember_keeps_a_line_for_up_and_leaves_the_draft`), `config.rs` (`the_leave_choice_is_a_key_of_its_own_beside_the_python_clients`), `tests/chat_pty.rs` (`leaving_during_a_turn_asks_once_and_the_answer_can_be_kept`, `stop_and_leave_waits_for_the_stop_and_keeps_what_came_back_for_next_time`, `a_signal_during_a_turn_leaves_without_asking_and_the_turn_goes_on`).

## Python client

Quit mid-turn leaves the turn running silently.

## Rust client

- Ctrl+D, `/exit` or a bare `exit`, `quit` or `q` while a turn of the session runs opens a question of this client's own under the composer ("A turn is running"): leave it running, stop it and leave, stay, always leave it running, always stop it and leave. Escape or Ctrl+C stays. At rest nothing asks.
- "Stop it and leave" asks the stop (or, while this client's request is only queued, the withdrawal of D107) and leaves once nothing of it is outstanding: its answer or failure, and a stop still to be sent when the request takes the thread (D74, D107) until it is sent and answered or the turn ends. A switch landing meanwhile does not cut that short, and nothing typed meanwhile starts. A second Ctrl+D leaves at once. The first line on the way out follows the stop's answer (stopped, nothing was running, too early, not reached, taken back out of the queue, left the queue), so it never says the turn is still running when the stop went through.
- What the stop hands back, and what came back to the composer while the question was open (whichever way the session then leaves), goes to the history file once, so Up finds it in the next session (D76), and is counted on the way out. One that may hold a secret does not go there, and the last lines say so.
- An "always" answer is kept in `cli.json` as `nym_leave_during_turn` (`running` or `stop`), written through `config::update`, and used from then on without asking; the line on the way out says it was saved, or why not. The Python client's `cli.json` writers merge into the file, so they keep the key.
- A signal never asks: the turn is left running, the terminal restored, exit 128 plus the signal.

## Why

Surprise: leaving silently strands a running turn and anything queued behind it. The question is asked once; the remembered answer is for those who always want the same.
