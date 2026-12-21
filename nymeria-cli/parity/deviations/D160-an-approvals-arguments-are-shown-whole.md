# D160: an approval's arguments are shown whole

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5 review fixes (lane P). `nym-core` `prompt/` (`ARGUMENTS_CHARS`, `HookApproval::arguments`, `Prompt::note`), `nym-cli` `chat/model/prompts.rs` (`open_waiting_prompt` prints the note). Tests: `prompt/tests.rs` (`the_note_carries_every_argument_up_to_the_servers_cap_and_the_row_their_start`), `chat/model/tests/prompts.rs` (`the_arrival_note_carries_every_argument_and_the_row_only_their_start`, `p1_an_approval_opens_a_form_whose_enter_sends_the_row_and_one_line_tells_the_end`).

## Python client

The note above an approval's form says only `Approval needed: <tool> (<question>)`. The tool call's arguments (`tool_args_preview`, up to 2,000 characters from the server) appear only as the Approve row's meta, cut to 60 cells and again to the panel's width (`repl_runtime.py` `_hook_approval_form_spec`).

## Rust client

The note printed above the form, in the transcript, adds a second line, `Arguments: <the arguments>`: all of them as the server sent them (cleaned, on one line, cut at 2,000 characters with `...` only when a record holds more), wrapped to the terminal's width. The Approve row keeps the short preview. A note with no arguments is the one line Python prints.

## Why

The approval decides whether a tool call runs on the user's behalf. A command cut after 60 cells (`cd /srv/app && git pull && ./deploy.sh --pr...`) hides exactly the part that decides it.
