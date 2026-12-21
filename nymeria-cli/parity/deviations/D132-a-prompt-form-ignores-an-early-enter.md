# D132: a prompt's form ignores Enter for 750 ms after it opens

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane B. `nym-cli` `chat/model/prompts.rs` (`ENTER_GUARD`, `answer_prompt`, `prompt_guard_from`), `chat/model.rs` (`edited`: the guard starts again when the editor gives the terminal back). Tests: `chat/model/tests/prompts.rs` (`p3_enter_within_750_ms_of_the_form_opening_sends_nothing`), `tests/watch_pty.rs` (`p1_p3_an_approval_opens_a_form_that_ignores_an_early_enter_and_sends_the_row_chosen`).

## Python client

Enter on an approval or model-swap form decides at once, however soon after the form opened.

## Rust client

Enter does nothing for 750 ms after a prompt's form opens (the session's clock), and for 750 ms after the editor gives the terminal back. The arrow keys, Escape and typing work at once.

## Why

The form opens by itself, under the composer, while the user may be typing: the Enter that ends their line would otherwise approve a tool call nobody read.
