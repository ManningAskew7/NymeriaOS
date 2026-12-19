# D56: settled entries never change

- **Area:** State
- **Status:** implemented
- **State:** Milestone 2 (live turns print through it). `nym-core` `state/mod.rs` (`Session::settled_len`, the `TranscriptChange` that `apply` returns); tests `nym-core/tests/settled.rs` (`output_after_a_finished_turn_opens_a_new_reply_below_its_summary`, `a_tool_reload_after_the_turn_is_a_notice_of_its_own`, `a_reply_left_behind_a_rewind_stays_settled`), `properties.rs` (`settled_entries_never_change_and_every_change_is_reported`).

## Python client

The reducer can reach back into any reply that is still the last one: output after a turn's `done` reopens the finished reply (its text grows below the summary line already printed for it, and no new summary line follows), and a late tool reload, artifact, running-tool update or `context_attached` edits it or its user message. After a rewind, output reopens whatever reply is last, including the previous turn's.

## Rust client

The transcript is printed once, so the session says which leading entries are final (`settled_len`) and the reducer never changes one of them. An entry is live while an event can still reach it: the reply output goes into and the last user message, until their turn records its summary line; a summary recorded at an error stays live, with its turn, until the `done` that follows it brings the turn's figures. Where Python would reach into a settled entry:

- output (text, reasoning, a tool call or result, an error, a task's completion text it had not shown, a dispatch reference) opens a new reply below the summary, which gets its own summary line when its turn ends;
- a tool reload becomes a `Tools reloaded` notice;
- a status, an artifact for one of its tool steps, a running tool's end, or `context_attached` leave it as it is (the session-wide artifact list and attached context still update).

A rewind is the one event that removes entries; it can cut below the settled prefix, which then falls to the cut. A reply the prefix passed stays settled after the rewind, so output after the rewind notice opens a new reply. A loaded history is settled whole. `apply` and `start_turn` report the lowest entry they changed and how many entries they removed and appended.

## Comparing projections

Python keeps one message where the Rust client has two: the late reply's steps follow the finished reply's under the Python append rules, with the later status. A comparer stops comparing a stream at the first event that reaches a settled entry. The corpus has no such stream.

## Why

Scrollback cannot be rewritten (PLAN.md 4.3): a renderer commits settled entries for good and keeps only the rest live, without comparing transcripts after every event. Output after a turn's end belongs to a later turn (a background turn attaching, D06), not to the finished reply.
