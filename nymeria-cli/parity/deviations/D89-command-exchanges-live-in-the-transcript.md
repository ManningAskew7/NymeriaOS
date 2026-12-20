# D89: a command's line and result are a transcript entry

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 3, lane R. `nym-core` `state/transcript.rs` (`Entry::Command`, `CommandExchange`, `CommandLevel`), `state/mod.rs` (`Session::command`, the rewind keeps a held exchange), left out of `projection.rs`; drawn by `nym-render` `transcript/mod.rs` (`exchange_rows`). Tests: `nym-core/tests/exchange_entries.rs`, `nym-core/tests/properties.rs` (`command_exchanges_never_change_the_projection`), `nym-render/tests/exchange_output.rs`, `transcript_frontier.rs` (`a_command_run_during_a_reply_prints_after_the_reply_and_once`), `transcript_properties.rs` (commands in generated sessions), `transcript_snapshots.rs` (`command_exchanges_*`).

## Python client

A command's output is printed above the prompt the moment it arrives (`rendering/command_output.py`), into scrollback, wherever the stream happens to be: run while a reply streams, it lands between that reply's lines. The typed line is not echoed (`app.py` `_dispatch_command_async` prints only the result's messages). Nothing is kept: a redraw or a replayed history does not show it.

## Rust client

A command run in the session is an entry of the transcript: the line as the session chooses to echo it (`› ` and the line in the user text color, no rules, wrapped with its spacing kept), the output in the command voice (D90), and the client's own notes about it (a form closed, a form error), dim, in the gutter. It is final when added and printed once; `/redraw` and a resize replay draw it the same. Run while a reply is open, it lands after that reply, shows at once in the live region under it, and is printed when the reply settles, after the turn's summary line: the summary stays under the reply it sums up, with the turn's own notices above it (D66), and a command run meanwhile is no part of the turn. A rewind keeps an exchange the refused turn held back and drops one already printed rather than print it twice. Between an exchange and what follows there is one blank row (one also separates it from a summary line above it); the last one has the live region's blank row under it.

## Why

Print-once (D56): a command's rows printed in the middle of a streaming reply would split rows the reply's later text joins, so the live rows and any later render of the same entries would differ (EB19). Keeping the exchange in the state is what lets `/redraw` and a resize draw it again, which the Python client cannot. The echo makes the scrollback say what was run, so a result is never read without its command. The corpus projection leaves the entry out, as the Python client models nothing of it.
