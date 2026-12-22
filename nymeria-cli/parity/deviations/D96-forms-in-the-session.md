# D96: small differences of forms in the session

- **Area:** Forms
- **Status:** implemented
- **State:** Milestone 3, session lane. `nym-cli` `chat/model/panels.rs` (`form_key`, `submit_form`, `dismiss_form`, `open_form`, `OpenForm::hand_back`), `chat/model.rs` (`hand_back`), `chat/model/commands.rs` (`result`, `command_done`, `thread_opened`), `nym-core` `composer/mod.rs` (`restored`). Tests: `chat/model/tests/crossings.rs` (`a_stop_answered_while_a_form_is_open_hands_back_into_the_put_aside_draft`, `a_turn_that_fails_while_a_form_is_open_leaves_the_step_alone`, `a_message_that_never_left_comes_back_beside_a_secret_step_not_inside_it`, `what_was_handed_back_during_a_form_survives_ctrl_g_and_a_chains_next_step`, `a_form_step_whose_call_fails_closes_the_form_and_says_why`, `a_submitted_steps_text_leaves_the_composer`, `a_switch_closes_a_form_of_the_thread_left_and_gives_the_draft_back`), `chat/model/tests/commands.rs` (`every_recorded_form_session_typed_into_the_session_sends_its_line`, `escape_or_ctrl_g_closes_a_form_and_sends_nothing`, `a_menu_or_a_picker_only_looked_at_closes_without_a_word`, `a_form_begun_and_closed_says_that_nothing_was_sent`, `a_step_dismissed_before_it_was_sent_is_never_sent`, `a_chains_next_step_replaces_the_form_and_its_notes_are_the_output`, `a_form_waiting_on_its_step_is_frozen_and_closing_it_says_the_step_goes_on`, `a_secret_step_is_masked_and_reaches_no_history_echo_or_bar`), `tests/commands_pty.rs` (`a_form_filters_submits_its_line_and_closes_on_the_answer`, `secrets_typed_in_a_form_step_or_a_command_line_are_nowhere_on_screen_or_on_disk`).

## Python client

- A form's submit prints no line of its own; the step's result is printed.
- Escape or Ctrl+G prints `{title} - dismissed`.
- A step's answer that arrives after the form was closed is handled by the panel's own reset.

## Rust client

- A step's submit is a command like a typed one: its line is echoed above its result. A step that holds a secret value (a masked field) is echoed by its command words only (`/provider setup`), as a typed line that may carry a secret is (D82), and is never sent again as a chat message.
- Escape or Ctrl+G on a menu, a picker or a form in which nothing was typed, ticked or submitted closes it without a line: nothing happened. A filter counts as typed; the arrows and the tabs do not. A form the user had begun says `Closed. Nothing was sent.`, also when its step was still waiting behind another command: that step is dropped, never sent. In a later step of a chain, whose earlier step was sent, the line is `Closed. This step was not sent.` When the step is already on the server the line is `Closed. The step already sent finishes on the backend.`
- The answer to a step of a form that was closed shows its output and opens nothing: a chain goes on only while its form is open.
- A form step's typed text never enters the history (Python's rule too), and leaves the composer when the step is sent. The chat draft put aside when the form opened comes back when it closes, by any path and also after a chain of steps, with whatever was handed back while it was open (messages of a stopped or failed turn, a message that never left, waiting messages of a thread switched away from) joined below it as the composer joins them. The form's own filter or value is never touched, so a secret step sends exactly what was typed.
- A step whose call fails on the way closes the form, and the error entry under its echo says why. A thread switch closes an open form (D95).

## Why

The echo makes the transcript say what was run, which the user did not type as a line. A closed form is worth a line only when it carries news: the user began something and may wonder whether it was sent, or a step still finishes. A line for every menu looked at fills the scrollback with nothing (the user found it so). A closed form reopening because a late answer arrived would undo the user's Escape.
