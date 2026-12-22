# D134: a prompt on another thread is a notice

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane A (`nym-core` `prompt/` `Prompt::elsewhere`) and lane B (`nym-cli` `chat/model/prompts.rs` `prompt_arrived`); several at once counted in one line since the milestone 5 review fixes (lane P: `nym-core` `prompt::told_elsewhere`, `Prompts::tell_elsewhere`). Tests: `prompt/tests.rs` (`prompts_told_on_other_threads_together_are_counted_in_one_line`), `chat/model/tests/prompts.rs` (`p7_a_prompt_waiting_when_the_thread_opens_is_asked_and_one_elsewhere_is_a_notice`, `prompts_on_other_threads_in_a_burst_are_counted_in_one_notice_and_each_is_told_once`, `a_prompt_on_another_thread_fits_the_bar_and_leaves_this_transcript_alone`, `the_end_of_a_prompt_on_another_thread_prints_nothing_here`), `tests/watch_pty.rs` (`p7_a_prompt_waiting_when_the_thread_opens_gets_a_form_and_one_elsewhere_a_notice`).

## Python client

A prompt for a thread other than the open one shows nothing.

## Rust client

A status notice says how to answer it, then what waits and where (`/hooks approvals: web_fetch waits on thread c62f0a1e.`), once per record; no form opens. The thread goes by the first eight characters of its id, so the line fits the bar for a tool name of up to 16 characters. The command comes first because the bar cuts a longer one at its end (one that is cut is in the transcript too, D197). Another that arrives while that notice is still showing joins it, and the notice counts them all in one line that fits the bar (`3 prompts wait on other threads: /hooks approvals`, or `/fallback approvals` for model swaps), so none is replaced unseen; the command lists them with their threads. The bar has no room for both commands: with prompts of both kinds the line ends in `/hooks approvals and more`. Its end, on the feed, is not this screen's and prints nothing.

## Why

A turn on another thread is waiting on the user; saying nothing leaves it stuck until it times out, and a status line holds one notice at a time.
