# D131: a prompt's answer goes over REST, and its end is one line

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane A (`nym-core` `prompt/`: `Prompt::answer`, `Prompt::sent`, `Resolved::line`; `nym-protocol` `client.rs`: `resolve_hook_approval`, `resolve_fallback_approval`) and lane B (`nym-cli` `chat/model/prompts.rs`: `answer_prompt`, `prompt_answered`, `prompt_resolved`; `chat/watch_io.rs`: `resolve`, off the loop); who answered and the thread named since the milestone 5 review fixes (lane P: `Prompts::answering`, `note_about`). Tests: `prompt/tests.rs`, `chat/model/tests/prompts.rs` (`p1_an_approval_opens_a_form_whose_enter_sends_the_row_and_one_line_tells_the_end`, `p5_a_prompt_ended_elsewhere_closes_its_form_and_says_who`, `p8_a_resolve_call_that_fails_says_why_once_and_retries_nothing`, `an_end_told_while_the_answer_was_out_waits_for_it_and_names_who_unless_this_answer_took`, `a_failed_answer_is_not_asked_again_and_its_later_end_names_who`, `an_answer_whose_result_arrives_after_a_switch_names_its_thread`), `tests/watch_pty.rs` (`p1_p3_an_approval_opens_a_form_that_ignores_an_early_enter_and_sends_the_row_chosen`), `tests/chat_pty.rs` (`the_feed_renames_the_thread_closes_a_prompt_answered_elsewhere_and_answers_a_bar_command`).

## Python client

The form's answer runs a slash command through the command path (`repl_runtime.py` `_hook_approval_form_spec`, `_fallback_prompt_form_spec`): `/hooks approve|deny <record>`, `/fallback approve <record> <minutes|permanent>` or `/fallback deny <record>`, behind any command already running, and that command's output is printed. The `*_resolved` event prints its own line as well; an outcome it has no words for (`declined` on a hook, `stale`) reads "no longer pending".

## Rust client

- The answer goes to `POST /hooks/approvals/{id}/resolve` or `POST /llm/fallback-approvals/{id}/resolve` with a typed body, off the event loop: nothing is echoed and nothing waits behind a running command. The form closes at once and the draft comes back.
- One line per record says how it ended. While this client's answer is out, an end the feed tells waits for it: when the answer took effect the line is this client's and names no one; when it did not (an answer from elsewhere got there first) the line is the feed's and names who answered, as the server names them (the account's id: the server records no surface). An end that comes with no answer of this client's out names who as well. Every outcome is worded (approved, denied or declined, timed out, turn cancelled, stale); `declined` on a hook reads as denied, `denied` on a swap as declined.
- A line about a record whose thread is no longer the open one (the answer's result came after a switch) starts with `Thread <id>:`.
- A resolve that fails (404: no longer pending; 409: stale; a network error) says why in one line and is not retried; the prompt is not opened again this session (`/hooks approvals` or `/fallback approvals` lists it), and its end, when the feed tells it, is still said.

## Why

The record is known exactly. The command path echoes a line the user did not type, waits behind an unrelated command, and prints that command's output rather than the decision. A line that drops who answered when this client's answer lost the race reads as this client's decision.
