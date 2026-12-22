# D97: small differences of commands in the session

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3, session lane. `nym-cli` `chat/model.rs` (`command_thread`, `new_thread_id`, `KEY_HELP`), `chat/model/commands.rs` (`submit`, `result`, `hint`), `chat/screen.rs` (`status_input`). Tests: `chat/model/tests/commands.rs` (`a_command_before_the_first_message_runs_on_the_thread_that_message_will_claim`, `a_model_reasoning_or_label_hint_is_the_new_value_at_once`, `a_refresh_hint_reads_the_overview_again_once`), `chat/model/tests.rs` (`help_before_the_connection_is_a_launch_note_and_leaves_the_transcript_alone`), `tests/commands_pty.rs` (`a_command_before_the_first_message_runs_on_the_thread_that_message_claims`).

## Python client

- A new session picks its thread id at launch (`state/__init__.py`) and sends it with every command and message.
- The bare word `help` runs `/help`.
- The `thread_metadata_updated` and `thread_context_updated` hints refresh the header snapshot.

## Rust client

- Before the first message, a command runs with the id the first message will claim, chosen once at the first need; the server reads that id without registering it (`core/command_service.py` `execute`, `gate_thread`), and a command that writes to it claims it for this user, so the first message's claim then succeeds and what the command set applies to the conversation. No thread is created for a command that only reads. Leaving after one that changed it offers that thread to resume (D76).
- The bare word `help` shows the keys, one row for each thing a person wants to do, as an answer under the typed word, and points to `/help`, which lists the commands (both work before the connection; the keys are a launch note until then).
- The two refresh hints read the open thread's overview again, once for both, and the context figures of the last turn give way to the overview's after a context change. A `reasoning` hint shows on the bar as `think on`, `think <effort>`, or nothing when off.

## Why

Claiming a thread to run a read-only command would leave an empty thread behind for every `/help`; sending no id would make thread-scoped settings impossible before the first message. The keys have nowhere else to be listed now that `/help` is the server's (D04).
