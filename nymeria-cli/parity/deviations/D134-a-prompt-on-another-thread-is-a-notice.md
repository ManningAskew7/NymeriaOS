# D134: a prompt on another thread is a notice

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane A (`nym-core` `prompt/` `Prompt::elsewhere`) and lane B (`nym-cli` `chat/model/prompts.rs` `prompt_arrived`); several at once counted in one line since the milestone 5 review fixes (lane P: `nym-core` `prompt::told_elsewhere`, `Prompts::tell_elsewhere`). Tests: `prompt/tests.rs` (`prompts_told_on_other_threads_together_are_counted_in_one_line`), `chat/model/tests/prompts.rs` (`p7_a_prompt_waiting_when_the_thread_opens_is_asked_and_one_elsewhere_is_a_notice`, `prompts_on_other_threads_in_a_burst_are_counted_in_one_notice_and_each_is_told_once`, `the_end_of_a_prompt_on_another_thread_prints_nothing_here`), `tests/watch_pty.rs` (`p7_a_prompt_waiting_when_the_thread_opens_gets_a_form_and_one_elsewhere_a_notice`).

## Python client

A prompt for a thread other than the open one shows nothing.

## Rust client

A status notice names the prompt, its thread and how to answer it (`Approval needed: web_fetch (thread thread-9). Switch to it to answer, or use /hooks approvals.`), once per record; no form opens. Another that arrives while that notice is still showing joins it, and the notice counts them all in one line (`2 prompts wait on other threads (web_fetch on thread thread-9, a model swap on thread thread-7). Switch to one to answer, or use /hooks approvals or /fallback approvals.`), so none is replaced unseen. Its end, on the feed, is not this screen's and prints nothing.

## Why

A turn on another thread is waiting on the user; saying nothing leaves it stuck until it times out, and a status line holds one notice at a time.
