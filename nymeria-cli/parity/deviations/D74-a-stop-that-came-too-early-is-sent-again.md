# D74: a stop that came too early is sent again

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 2; since the milestone 4 review fixes the session's rule is the steering machine's alone: `nym-core` `steering/mod.rs` (`stop_now` marks a stop asked before the request took the thread, `finish_stop` turns its "nothing running" or failed answer into `stop_wanted`, `turn_event` sends it at `turn_started` and drops it at `prompt_injected`, `stop_wanted()`). Tests: `steering/tests.rs` (`a_stop_that_found_nothing_before_the_turn_took_the_thread_is_sent_again_when_it_does`, `a_stop_that_found_nothing_is_sent_again_at_once_when_the_turn_took_the_thread_meanwhile`, `a_stop_that_found_nothing_after_the_turn_took_the_thread_is_final`, `a_wanted_stop_is_known_until_it_is_sent_or_can_no_longer_be`), `nym-cli` `chat/model/tests/steering.rs` (`a_stop_that_came_before_the_turn_took_the_thread_is_sent_again_when_it_does`, `the_events_before_a_queued_request_takes_the_thread_never_send_a_stop_that_came_too_early`, `a_late_stop_is_not_sent_again_while_another_stop_is_on_its_way`, `a_stop_answered_idle_after_the_turn_took_the_thread_is_not_repeated`); queue script `stop-before-the-turn-took-the-thread` (`rust` values). The one-shot keeps its own copy of the rule since milestone 5, lane B, a failed first stop counted since the milestone 5 review fixes (lane P): `oneshot.rs` (`Stopping::before`, `early`, `resent`, `ask_again`; `holds` and `queued` in `turn`), tests `tests/modes.rs` (`a_stop_that_came_before_the_turn_began_is_asked_again_once_the_turn_shows`, `a_first_stop_that_failed_before_the_turn_began_is_asked_again_once_the_turn_shows`, `a_stop_that_found_nothing_to_stop_is_not_taken_for_a_stopped_turn`, `a_stop_that_came_too_early_is_asked_again_only_when_the_turn_takes_the_thread`, `a_stop_answered_after_the_turn_took_the_thread_is_asked_again_at_once`, `a_stop_is_asked_again_at_most_once`).

## Python client

A stop the backend answers with "nothing is running" is final, also when this client's message was sent a moment earlier and its turn has not begun (`repl_runtime.py:2468-2476`). The turn then runs to its end.

## Rust client

- In the session, a stop asked before the turn's request took the thread whose answer is "nothing is running" (or that could not be asked) is sent once more when the request takes the thread (`turn_started`), or at once if it already has by the time the answer comes. Nothing else sends it: not the legacy `queued` event or a receipt (another turn holds the thread, and stopping now would stop that one), not output. The turn ahead picking the request up (`prompt_injected`) drops it, as does the turn ending first. The notice says "Stop requested." rather than that nothing is running.
- The one-shot follows the same rule: a stop asked before the request took the thread whose answer is "nothing is running" (or that could not be asked) is sent once more when the request takes the thread (`turn_started`), or at once if it had by the time the answer came; never at the events before it, and not at all once the turn ahead picked the request up (`prompt_injected` naming its prompt). It is asked again at most once. A turn that never shows within the wait ends with the warning that it may still be running, not with a plain "Interrupted".

## Why

The user pressed stop on a message they had just sent. The server starts a turn a moment after it accepts the message, so an early stop finds nothing; honoring it late is what was asked for.
