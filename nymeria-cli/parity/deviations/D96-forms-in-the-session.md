# D96: small differences of forms in the session

- **Area:** Forms
- **Status:** implemented
- **State:** Milestone 3, session lane. `nym-cli` `chat/model/panels.rs` (`form_key`, `submit_form`, `dismiss_form`, `open_form`), `chat/model/commands.rs` (`result`, `command_done`). Tests: `chat/model/tests/commands.rs` (`every_recorded_form_session_typed_into_the_session_sends_its_line`, `escape_or_ctrl_g_closes_a_form_and_sends_nothing`, `a_step_dismissed_before_it_was_sent_is_never_sent`, `a_form_waiting_on_its_step_is_frozen_and_closing_it_says_the_step_goes_on`, `a_secret_step_is_masked_and_reaches_no_history_echo_or_bar`), `tests/commands_pty.rs` (`a_form_filters_submits_its_line_and_closes_on_the_answer`, `secrets_typed_in_a_form_step_or_a_command_line_are_nowhere_on_screen_or_on_disk`).

## Python client

- A form's submit prints no line of its own; the step's result is printed.
- Escape or Ctrl+G prints `{title} - dismissed`.
- A step's answer that arrives after the form was closed is handled by the panel's own reset.

## Rust client

- A step's submit is a command like a typed one: its line is echoed above its result. A step that holds a secret value (a masked field) is echoed by its command words only (`/provider setup`), as a typed line that may carry a secret is (D82), and is never sent again as a chat message.
- Escape or Ctrl+G notes `{title}: closed, nothing sent.`, or, when the step is already on the server, `{title}: closed. The step already sent finishes on the server.` A step that was still waiting behind another command is dropped, never sent.
- The answer to a step of a form that was closed shows its output and opens nothing: a chain goes on only while its form is open.
- A form step's typed text never enters the history (Python's rule too), and the chat draft put aside when the form opened comes back when it closes, also after a chain of steps.

## Why

The echo makes the transcript say what was run, which the user did not type as a line. The note's words avoid a dash and say what happened to the step. A closed form reopening because a late answer arrived would undo the user's Escape.
