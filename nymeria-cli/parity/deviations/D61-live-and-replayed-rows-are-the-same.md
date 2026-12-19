# D61: live and replayed rows are the same

- **Area:** Rendering
- **Status:** implemented
- **State:** `nym-render` `transcript/assistant.rs` (verbose and blank reasoning in `render_block`; `awaiting_extras`; `reload`); snapshots `transcript_snapshots__reasoning_*` and `transcript_snapshots__reply_*`; tests `transcript_live.rs`, `transcript_frontier.rs` (`an_artifact_sent_after_its_tool_result_is_in_the_printed_row`, `the_answer_after_the_last_call_is_printed_as_it_settles`, `tools_reloaded_during_a_reply_show_under_it_live_and_resumed`), `transcript_properties.rs` (`live_frames_equal_the_render_from_data`, artifacts and reloads included).

## Python client

The live renderer and the history replay renderer differ:

- A tool row is printed when its result arrives. The workspace artifacts the server sends right after the result never reach the printed row; a replayed history shows them in the row (`[artifact: report.pdf]`).
- With `/verbose on`, live reasoning prints as it streams, each streamed piece rendered as markdown on its own (a paragraph or list cut between two pieces is rendered as two); a replayed history renders each reasoning step as one markdown document. Both wrap at the width minus 4.
- With `/verbose on`, a replayed history adds, under each tool row, its arguments and result as indented JSON (`args:`, `result:`, up to 24 rows each), and under a user message the attached context (`context: ...`). The live session shows neither.
- Tools reloaded during a reply (a skill activating): a replayed history draws `Tools reloaded: a, b` right under the reply, in the system style; the live session draws nothing.
- Reasoning with nothing to show: the live session draws nothing for empty or whitespace-only reasoning; a replayed history draws `│ ...` for empty reasoning (in both modes) and a bare `│` for whitespace-only reasoning in the preview.
- A progress update next to reply text: the live session streams them as one text, each its own paragraph (a blank row between); a replayed history draws them as one block with no blank row between when they come before a tool call.

## Rust client

- A landed tool row waits in the live region until the reply moves on at a later moment (output, a call, a result or the next model call), the live region runs out of room, or the reply settles, so the row printed carries the artifacts sent after the result, as a replayed history does.
- Reasoning is one markdown stream per step, live and replayed alike, each row prefixed `  │ ` (`  | ` in ASCII). Prose wraps two columns narrower than Python's (the markdown renderer's own two-column gutter is inside the width minus 4); code wraps at the width minus 4.
- No argument, result or attached-context rows, live or replayed.
- `Tools reloaded: a, b` right under the reply, live and replayed (live, it waits in the live region until the reply settles, as output can still come before it). A reload whose tools have no names reads `Tools reloaded.`
- Reasoning with nothing to show draws its preview row, `  │ ...`, in either mode.
- A progress update and reply text next to it are separated by a blank row, live and replayed.

## Why

A resumed history must render the rows the live session printed (EB19). Where Python's two renderers disagree, one form serves both: the artifact in the row is worth the short wait, the reload line says what changed under the reply where the replay puts it, blank reasoning still marks that the model reasoned, and the verbose payload rows and the update spacing follow the live session; showing the payload rows in both would be an addition beyond the Python client, left for a later decision.
