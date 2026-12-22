# D187: a message the provider refused comes back as it was typed, and only into a blank draft

- **Area:** Background turns
- **Status:** implemented
- **State:** Milestone 7; which messages come back, since its review fixes. `nym-core` `state/mod.rs` (`rewind_refused`, `take_refused`), `state/transcript.rs` (`UserMessage::to_edit`), `steering/mod.rs` (`sent_from_here`); `nym-cli` `chat/model/rewind.rs` (`messages_refused`), `chat/model/watching.rs`, `chat/model/panels.rs` (`draft_is_blank`, `set_draft`), `chat/model/commands.rs` (`may_keep`, `keep_for_up`). Tests: `chat/model/tests/refused.rs`, `nym-core/tests/exchange_entries.rs` (`a_refusal_reports_the_last_run_of_messages_once_each_as_it_was_typed`, `a_refused_input_that_is_no_message_reports_none_whose_tool_ran`, `a_scheduled_turns_refusal_reports_what_it_took_in_and_cuts_nothing`).

## Python client

When the provider refuses a message before any output, the server takes the exchange out of the thread and says so (`turn_rewound`). The client puts the refused prompt back in the composer (`repl_runtime.py` `render_event_above_prompt`, `restore_texts_to_composer`), below a `---` line when a draft was typed meanwhile. The text is the server's copy, so an attached file's `@path` is gone from it. Nothing is sent again.

## Rust client

- What comes back is what the state took out for the refusal: the messages the turn ends on. A message sent into a running turn and refused there comes back itself, never the turn's first message, and one whose tools ran is not brought back by the refusal of a later one. Several refused together all come back, in order, with a blank line between them.
- Each comes back as it was typed, its `@file` tokens included, without the notes the server puts above a message for its files.
- They go back into the composer (or, while a form has it, into the draft the form put aside) when that draft is blank, once, and only the user sends them again. A draft under a history walk or a search is a draft, an open walk or search is not blank, and neither are keys still held to see whether they are a paste. While the external editor has the draft they wait and go below its text (D196).
- A draft typed since stays exactly as it is, and a notice says so: `The refused message was not put back; Up finds it.` (`The refused messages were not put back; Up finds them.`) They are added to the history if they are not there already.
- A message that may hold a secret is never put in the history, in memory or in the file. It goes below the draft instead, after a `---` line: `The refused message is back, below your draft.`
- In a turn started elsewhere only the messages sent into it from here come back, known by the id each was queued under. The turn's other messages are the other client's to give back.
- One case is not covered: a message that failed here without an answer and is refused together with the next one is taken out of the thread by the server too, but this client still shows it with its error, so only the next one comes back. The earlier one is in the history (Up).

## Why

A refused message has to be changed before it is worth sending. Joined below a draft typed since, it would go out again unchanged with the next Enter, and a second refusal would take the new draft with it. A message that would be nowhere at all otherwise is the one exception.
