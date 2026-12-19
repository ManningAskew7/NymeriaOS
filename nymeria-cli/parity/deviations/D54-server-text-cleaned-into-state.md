# D54: server text is cleaned on its way into the state

- **Area:** State
- **Status:** implemented
- **State:** Milestone 1. `nym-core` `text.rs` (`sanitize`, `Sanitizer`), `state/transcript.rs` (`clean`); tests `nym-core/tests/reducer.rs` (`server_text_is_cleaned_on_its_way_into_the_transcript`, `an_escape_sequence_cut_across_two_chunks_cleans_as_if_whole`), `properties.rs` (`streamed_text_cleans_the_same_however_it_is_cut`).

## Python client

The state holds server text as received: reply text, reasoning, progress updates, tool names, arguments and results, notices, errors, diagnostics, context figures, artifact fields, dispatch fields, the queue holder and the compaction summary. Escape sequences, carriage returns and bidirectional controls in them reach whatever renders the state.

## Rust client

Every string copied from the server into the session passes through one function, `text::sanitize`, map keys included:

- terminal control sequences go whole, as a terminal would consume them: CSI (parameters, intermediates, final byte), OSC up to BEL or ST, DCS, SOS, PM and APC strings up to ST, two-byte escapes, and the C1 spellings of each. A character outside a sequence's grammar ends it and is read as text, so a broken sequence never eats what follows; a sequence the text ends inside is removed to the end;
- CRLF, a lone CR, U+2028 and U+2029 become a line feed;
- other control characters, bidirectional controls and invisible format characters are removed; line feed and tab stay.

Streamed deltas are cleaned as one text per step (`Sanitizer`): a sequence cut between two `response` chunks is removed whole, so the result does not depend on where the server cut its chunks. A new step starts clean. Identifiers the client compares or sends back stay exact: tool call ids, notice dedupe keys, queued request ids and the thread id.

## Comparing projections

The Rust projection holds the cleaned text where the Python projection holds raw text, so the two agree only on streams in which cleaning changes nothing. No corpus fixture contains such a character. A comparer that must handle one cleans the Python side first: every projected string except `thread_id`, `turn.queued_request_ids` and each entry's `dedupe_key`, object keys included, with the rules above. Two limits of that recipe:

- Python joins an error onto the reply text before it (and reply text onto an error) in one string, while the Rust client cleans each part on its own. A sequence left open at the end of one part (an OSC string with no terminator, say) swallows the separator and the next part in Python's joined string, but ends at the part's boundary here.
- Two raw keys of one object that clean to the same key become one key (the last one wins).

## Why

One choke point: a renderer that forgets to clean cannot leak a control sequence to the terminal (EB20), and a replay from the state is safe by construction. Removing sequences whole, rather than only their ESC byte, keeps coloured tool output and progress bars readable.
