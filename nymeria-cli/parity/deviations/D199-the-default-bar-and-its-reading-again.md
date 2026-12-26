# D199: the default bar's segments, and what it shows is read again

- **Area:** Status bar
- **Status:** implemented
- **State:** `nym-render` `status/layout.rs` (`DEFAULT_TOP`, `EXTRA_SEGMENTS`) and `status.rs` (`model_effort`, `context_usage`, `active_threads`), `nym-cli` `chat/model/bar.rs` (`poll_soon`, `poll_later`, `polled`) and `chat/screen.rs` (`status_input`); tests `status_layout.rs` (`the_default_bar_reads_model_context_threads_and_latency`, `the_context_reads_as_the_user_set_compaction`, `a_layout_saved_with_the_old_default_segments_reads_as_it_did`), `chat/model/tests/bar.rs` (`an_idle_session_reads_the_bar_again_once_a_minute`, `an_answer_asked_for_before_the_last_change_is_dropped`, `a_turn_run_elsewhere_has_the_bar_read_again_when_it_ends`), `chat/screen.rs` (`a_model_changed_during_a_turn_stays_in_the_bar_when_the_turn_ends`), `chat/model/tests/bar.rs` (`the_context_follows_the_server_at_rest_and_the_turn_while_one_runs`), `tests/chat_pty.rs` (`a_model_changed_elsewhere_during_a_turn_is_in_the_bar_once_the_turn_ends`).

## Python client

- The default bar is `activity`, `notice`, `context_percent`, `queued`, `thread`, `model`, `reasoning`, `context_tokens`, `tps`, `connection`, `cwd`.
- The model is the one the last turn ended with, or a command's hint; whichever came last. A model changed while a turn runs is therefore undone in the bar when that turn ends, and a change made without a hint (`/model x global`, `/provider`, another client) shows only after the next turn.
- The latency is measured when the header is refreshed.

## Rust client

- The default bar is `activity`, `notice`, `model_effort`, `context_usage`, `queued`, `active_threads`, `connection`, for example `Ready | claude-opus-5-6/medium | 35k/200k/1M [██░░░░░░░░] | Active threads 3 | api 62ms`. The Python client's other segments are extras, so a layout saved with them draws as before. The Python client ignores the three new names in a saved layout.
- `context_usage` reads as compaction is set: tokens in use, the trigger and the window; the shares when the trigger is a percentage (`18%/80%/1M`); turns for a sliding window (`3/5 turns/1M`). The bar fills toward the trigger, the color follows the window.
- `active_threads` counts the user's other threads that are working or ran a turn within `ACTIVE_THREADS_WINDOW_MINUTES`, as the server counts them.
- The model and effort are the ones the next message gets: a command's hint at once, then the server's word. A turn's own model stands in only when the server names none.
- The context figures are the running turn's while one runs. At rest the server's replace them, so a changed model, trigger or context shows without another turn; the last turn's rate and price stay.
- The overview and the latency are read again after every command that worked, at the end of every turn on screen, when a lost connection is back, and once a minute at rest. An answer asked for before the last of those is dropped.

## Why

The user asked for this bar, and for segments that follow a change. The count falls as time passes, which no event says, and no event tells a client that the thread's configuration changed elsewhere, so a session at rest asks once a minute. That is an exception to "an idle session makes no request" (D138, which stays true of the thread's status) and to expected behavior 4's wakeups; the terminal is still written to only when a figure moved.
