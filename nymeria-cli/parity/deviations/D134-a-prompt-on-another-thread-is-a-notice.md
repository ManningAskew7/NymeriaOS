# D134: a prompt on another thread is a notice

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane A (`nym-core` `prompt/` `Prompt::elsewhere`) and lane B (`nym-cli` `chat/model/prompts.rs` `prompt_arrived`). Tests: `chat/model/tests/prompts.rs` (`p7_a_prompt_waiting_when_the_thread_opens_is_asked_and_one_elsewhere_is_a_notice`), `tests/watch_pty.rs` (`p7_a_prompt_waiting_when_the_thread_opens_gets_a_form_and_one_elsewhere_a_notice`).

## Python client

A prompt for a thread other than the open one shows nothing.

## Rust client

A status notice names the prompt, its thread and how to answer it (`Approval needed: web_fetch (thread thread-9). Switch to it to answer, or use /hooks approvals.`), once per record; no form opens. Its end, on the feed, is not this screen's and prints nothing.

## Why

A turn on another thread is waiting on the user; saying nothing leaves it stuck until it times out.
