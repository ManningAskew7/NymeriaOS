# D66: a notice that arrives mid-reply is drawn after the reply

- **Area:** Rendering
- **Status:** implemented
- **State:** `nym-render` `transcript/mod.rs` (`TranscriptView::pass`: an open reply holds the frontier, and everything after it is provisional); covered by `transcript_properties.rs` (`live_frames_equal_the_render_from_data`, provider retries, iteration limits, notices and absorbed input mid-reply).

## Python client

The live renderer prints a notice where it arrived: a provider retry or fallback between two model calls, the iteration limit the server sends right after a tool result, or the marker of queued input picked up mid-turn flushes the reply so far, prints the notice, and the reply's later output goes below it. The model keeps no such split: output after the notice joins the same reply, so a redraw or a replayed history draws the notice after the whole reply.

## Rust client

The transcript model is the same as Python's (output after a notice goes on into the reply above it; only a user message the turn absorbed opens a new reply), and every row is drawn from it. While the reply is open, the notice shows in the live region under it; once the reply settles, the notice is printed after all of it, live and replayed alike.

## Why

The rows a resumed history renders must equal the rows the live session printed (EB19), and printed rows are never rewritten. The model does not record where in the reply a notice arrived, and a reply's text is one markdown stream that output keeps extending, so printing the notice mid-reply would make the printed rows depend on when frames were taken and differ from any later render of the same entries. Recording the split in the reducer (closing the reply at a notice, as at an absorbed user message) would change D56 and the corpus projection; that is left for a later decision.
