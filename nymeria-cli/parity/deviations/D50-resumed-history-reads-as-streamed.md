# D50: a resumed history reads as it streamed

- **Area:** State
- **Status:** implemented
- **State:** Milestone 1 (`nym -r`, `nym -c`). `nym-core` `history.rs` (`session_from_history`), used by `nym-cli` `chat/loader.rs`; tests `nym-core/tests/history.rs` (`a_queued_system_input_loads_as_the_marker_it_streamed_as`, `a_stored_tool_failure_keeps_the_status_the_server_recorded`, `a_loaded_history_is_settled_whole`).

## Python client

`cli_state_from_history` builds entries the live stream never does: a queued batch is one system block of model-facing text (`Queued input` plus each input's trigger header), a model-fallback note and a TTL notice are generic system lines, any untyped system message mentioning "compact" becomes a compaction notice, adjacent stored steps of one kind stay separate blocks, and a hidden anchor stub becomes an empty user message.

## Rust client

The entries the reducer builds from the same turns live: a queued batch becomes what `prompt_injected` adds (a user message per user input, a `Picked up mid-turn` marker per other input), a model-fallback note is a provider notice, only a typed compaction entry is a compaction notice, adjacent steps of one kind are one block (as streamed deltas join), hidden stubs are skipped. An artifact without a name takes the last part of its path, as a live announcement does.

The loader follows the live reducer's rules where Python's loader has its own:

- a tool status of `failed` or `failure` reads as an error (Python's loader reads it as a success; the server writes only `success` and `error`);
- the session's artifacts keep one entry per path, the last announcement replacing an earlier one in place (Python's loader keeps the first);
- a typed system message of a kind the server does not write (it writes `queued_batch`, `compaction_notice`, `fallback_notice`, `tool_expiry_notice`) is a plain system notice, and its `details` are dropped;
- the whole loaded history is settled (D56): output that arrives later opens a new reply.

## Why

A resumed thread should read the way it streamed (EB19); the stored model-facing headers are harness context, not what the user saw. Where history cannot give back what streamed (errors, the stop marker, live tool status and timing), the difference stays; the corpus fixtures with a `history.json` pin it. Two more such differences: a failed tool reads as an error when resumed (the server derives it from an `[Error]` result prefix) but as a success live (a live `tool_result` carries no status), and the autonomous-task markers and the next-turn tool-expiry card exist on one side only.
