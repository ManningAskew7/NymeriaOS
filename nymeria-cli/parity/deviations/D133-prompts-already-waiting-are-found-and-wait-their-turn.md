# D133: prompts already waiting are found, and each form waits its turn

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane B. `nym-cli` `chat/model/prompts.rs` (`Prompts`, `prompt_arrived`, `open_waiting_prompt`, `prompt_put_back`, `prompt_left`), `chat/model/watching.rs` (`show_opened` asks for the lists), `chat/model.rs` (`feed`: and when the feed comes back), `chat/watch_io.rs` (`pending`: both lists side by side, off the loop). Tests: `chat/model/tests/prompts.rs` (`p4_escape_leaves_the_prompt_pending_and_its_later_end_is_one_line`, `p6_a_second_prompt_waits_for_the_first_form_and_none_is_lost`, `p7_a_prompt_waiting_when_the_thread_opens_is_asked_and_one_elsewhere_is_a_notice`), `chat/model/tests.rs` (`the_feeds_state_is_the_connection_shown`), `tests/watch_pty.rs` (`p7_a_prompt_waiting_when_the_thread_opens_gets_a_form_and_one_elsewhere_a_notice`).

## Python client

Prompts arrive on the account feed only, and the feed has no replay: a prompt published before the client connected, or while its feed was down, is never shown (`/hooks approvals` lists it). A prompt that arrives while a form is open replaces that form.

## Rust client

- The waiting lists (`GET /hooks/approvals`, `GET /llm/fallback-approvals`) are read when a thread is opened (launch, switch, opened again in place) and when the feed comes back after a loss; a prompt for the open thread opens as a form.
- One form at a time: a prompt that arrives while another form, a panel, a menu or a search is up waits, a status notice says so, and it opens when the screen is free. A form that takes its place (a command's result, the question about leaving) puts it back first in line. None is lost.
- Escape leaves the prompt pending on the server, says which command answers it, and it is not opened again this session.

## Why

A prompt nobody sees is a turn stuck until it times out (a hook as denied, a swap as approved), and one form replacing another loses the first decision without a word.
