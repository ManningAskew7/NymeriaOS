# D135: small differences of the prompt forms

- **Area:** Prompts
- **Status:** implemented
- **State:** Milestone 5, lane A. `nym-core` `prompt/` (`Prompt::form`, the hold rows, `hold_phrase`, `one_line`). Tests: `prompt/tests.rs`, `chat/model/tests/prompts.rs` (`p2_a_model_swap_answers_its_hold_and_a_decline_carries_none`).

## Python client

A swap row's id is its hold in whole minutes (`max(1, seconds // 60)`), so the server's 0 s row sends 60 s; every hold the server lists is offered. The swap form's hint separates its parts with `-`. A prompt's title, argument preview and notes are drawn as the server wrote them.

## Rust client

- A swap row sends its hold in seconds, exactly.
- A hold the server would refuse (negative, over 604,800 s, not a whole number) is not offered.
- The swap form's hint separates its parts with `·`, as the approval form's does.
- A prompt's title, argument preview and notes are folded onto one line.

## Why

A row the server refuses is an answer that fails after the turn waited for it; a line break in server text would break the form's layout.
