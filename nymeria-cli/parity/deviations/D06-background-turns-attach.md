# D06: background turns attach

- **Area:** Background turns
- **Status:** implemented
- **State:** Milestone 5, lane A (the machine) and lane B (the session). `nym-core` `watch/` (`Watch`, `FeedEvent`, `Effect`), `anchor.rs` (anchors, `trim_after`), `turn.rs` (`Rejoin::watch`); `nym-cli` `chat/model/watching.rs` (each effect carried out: `open_thread`, `carry_watch`, `attach`, `taken_in`, `feed_watch`, `feed_notice`, `feed_unknown`), `chat/loader.rs` (the history with its hidden anchors, beside the status), `chat/watch_io.rs` (status reads, history reads), `turn_io.rs` (`watch`: a turn's stream read from its first event, or followed to its end, by the rejoin rules), `chat/stream_io.rs` (`Streams`, keyed by the watcher's ticket). Tests: `watch/tests.rs`, `anchor.rs`, `chat/model/tests/watching.rs` (W1 to W13, N1, U1; `a_message_a_turn_on_screen_took_in_is_not_looked_for_and_the_next_is_echoed_for_its_turn`, `a_scheduled_prompt_taken_in_leaves_a_message_of_the_same_words_to_look_for`, `switching_back_to_a_thread_whose_own_turn_was_let_go_shows_it_running`, `w12_a_connection_change_during_a_watched_turn_lets_its_stream_go_and_draws_nothing_more`), `chat/watch_io.rs` (`an_empty_message_id_is_no_anchor`), `turn_io.rs` (`a_watched_turn_is_read_from_its_first_payload_and_a_loss_is_rejoined`, `a_followed_turn_is_read_from_where_it_stands_after_a_status_check`, `a_watched_turn_the_server_no_longer_holds_ends_with_turn_lost`), `tests/watch_pty.rs` (W1, W2, W3 on the recorded fixtures of `conformance/cli/watch/`, W6, W9, W11).

## Python client

Rendered from the account feed: the open thread's background events go through the reducer whatever task they belong to (#654 gap 1), and a turn already running when a thread is opened is not drawn.

## Rust client

- A turn this client did not start is looked for in the thread's status (D138) and attached: its own stream, from its first event, read by the rejoin rules of an own turn (D67 to D70). The stream lacks the turn's start, so a stand-in is drawn first: the autonomous marker with the task's source, or another device's message as a user entry.
- A thread opened mid-turn draws its history up to and including the turn's message (read with hidden anchors, and read once more when the message is not there yet), then the turn from its start: nothing twice, nothing missing.
- The feed draws a turn only as a fallback: a `task_started` for the open thread whose lookup found nothing to attach, drawn from that task's events alone and ended by its `task_completed`. Another task's events and `fanout` copies change nothing; a feed loss ends it on screen with a line.
- A turn that cannot be placed (no message to anchor it, a truncated buffer, its message still missing after one more read, no buffer and no start seen) is said in one line and not drawn; its end is said too.
- A live turn found when the feed comes back, whose message is not on screen, opens the thread again in place (printed again from the welcome panel), then attaches. So does a turn found for another device's message that waited behind a turn while other messages wait too: which message it answers cannot be told, so the history says it, never a guess.
- A message the turn on screen took in (its stream names it in `prompt_injected`, as a user's prompt) is not looked for as the start of another turn.
- The feed's late tail of a turn attached or shown whole changes nothing; a task started while a turn is attached is looked for once its output comes.
- A notice of the task being looked for (a prompt that needs the user, say) is kept and drawn once: with the turn drawn from the feed, or under the line that says a turn not drawn. With the turn's stream attached, the stream draws it.
- A thread opened again whose own turn a switch let go shows that turn running, watched like any other.
- A feed event of a type this client does not know, for the open thread, is counted as a diagnostic (`/details diagnostic`, D99) and changes nothing else; one that belongs to a turn whose stream is on screen is counted once, from that stream (U1). Python drops it silently.

## Why

Shrinks the de-duplication logic: one stream per turn, never two copies to reconcile; and a thread opened mid-turn shows that turn.
