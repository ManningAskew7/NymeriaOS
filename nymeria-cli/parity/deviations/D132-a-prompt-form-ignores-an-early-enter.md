# D132: a prompt's form ignores Enter for 750 ms after it opens, and takes no typed text

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane B; since the milestone 5 review fixes (lane P) the form waits out the editor and the pager, and takes no typed text. `nym-cli` `chat/model/prompts.rs` (`ENTER_GUARD`, `answer_prompt`, `screen_free`), `chat/model/away.rs` (`handing_off`, `handed_back`), `chat/model/panels.rs` (`form_key`: the prompt form's keys; `set_draft`), `chat/model.rs` (`edited`, `outcome` for the editor), `chat/model/inspect.rs` (`transcript`, `paged`). Tests: `chat/model/tests/prompts.rs` (`p3_enter_within_750_ms_of_the_form_opening_sends_nothing`, `a_prompt_that_arrives_while_the_editor_runs_opens_on_its_return_and_the_edited_text_is_the_draft`, `the_edited_text_filters_no_prompt_row_and_enter_counts_from_the_editors_return`, `a_prompt_that_arrives_while_the_pager_runs_opens_on_its_return_with_the_guard_from_then`, `a_form_that_opened_before_the_editor_took_the_terminal_keeps_the_edited_text_as_the_draft`, `typing_into_a_prompts_form_filters_nothing_restarts_its_guard_and_loses_no_draft`), `tests/watch_pty.rs` (`p1_p3_an_approval_opens_a_form_that_ignores_an_early_enter_and_sends_the_row_chosen`).

## Python client

Enter on an approval or model-swap form decides at once, however soon after the form opened. Typed text filters the form's rows like any other form's, and the cursor starts on the first row (Approve).

## Rust client

- Enter does nothing for 750 ms after a prompt's form opens (the session's clock).
- No prompt's form opens while the editor or the pager has the terminal (from the moment it is asked for until it gives the terminal back): one that arrives meanwhile waits and opens on the return, and every return starts the 750 ms again, also for a form already open. The edited text always lands in the composer's draft, never in a form.
- The form takes no typed text: no filter, and a typed key restarts the 750 ms (the Enter that ends a line typed into it cannot approve). The arrow keys and Escape work at once; Ctrl+C, Ctrl+D and Ctrl+L act as on any open form. Nothing typed into the composer before the form opened is lost: it comes back when the form closes.

## Why

The form opens by itself, under the composer, while the user may be typing or reading in the pager: the Enter that ends their line, or that pages the pager to its end, would otherwise approve a tool call nobody read. A filter that matches "ap" puts the cursor on Approve.
