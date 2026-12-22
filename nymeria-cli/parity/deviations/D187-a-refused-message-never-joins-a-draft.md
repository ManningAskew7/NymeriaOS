# D187: a message the provider refused comes back only into a blank draft

- **Area:** Background turns
- **Status:** implemented
- **State:** Milestone 7. `nym-cli` `chat/model.rs` (`turn_update`), `chat/model/rewind.rs` (`message_refused`), `chat/model/panels.rs` (`draft_is_blank`, `set_draft`). Tests: `chat/model/tests/refused.rs`.

## Python client

When the provider refuses a message before any output, the server takes the exchange out of the thread and says so (`turn_rewound`). The client puts the refused prompt back in the composer (`repl_runtime.py` `render_event_above_prompt`, `restore_texts_to_composer`), below a `---` line when a draft was typed meanwhile. The text is the server's copy, so an attached file's `@path` is gone from it. Nothing is sent again.

## Rust client

- The message goes back into the composer (or, while a form has it, into the draft the form put aside) when that draft is blank, once, and only the user sends it again.
- A draft typed since stays exactly as it is, and a notice says so: `The refused message was not put back; Up finds it.` It is added to the history if it is not there already.
- It comes back as it was typed, its `@file` tokens included. The server's copy is taken only when it holds more than the message: a message refused together with one before it that never got a reply.
- Only for a turn this client started. For one started elsewhere the refusal is shown, and the message is the other client's to give back.

## Why

A refused message has to be changed before it is worth sending. Joined below a draft typed since, it would go out again unchanged with the next Enter, and a second refusal would take the new draft with it.
