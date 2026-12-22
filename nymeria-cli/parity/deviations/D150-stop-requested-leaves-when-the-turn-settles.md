# D150: "Stop requested." leaves the bar when the stopped turn settles

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 5 fixes, lane W (live check L4). `nym-core` `steering/mod.rs` (`STOP_REQUESTED`), `nym-cli` `chat/model/steer.rs` (`carried`, `request_stop`), `chat/model.rs` (`stop_at_rest`), `chat/model/bar.rs` (`NOTICE_TTL`). Tests: `chat/model/tests/watching.rs` (`stop_requested_leaves_the_bar_when_the_stopped_turn_settles`), `tests/watch_pty.rs` (`w11_a_thread_opened_mid_turn_at_launch_is_stopped_on_that_thread_by_ctrl_c`).

## Python client

`repl_runtime.py` sets `Stop requested.` as a status notice when the stop's answer arrives (`_stop_current_turn`, after `finish_stop`), with no lifetime of its own, so it takes the bar's default: six seconds (`rendering/status_bar.py` `DEFAULT_NOTICE_TTL_SECONDS`, `_notice_is_active`), unless a newer notice replaces it. It shows its six seconds whether or not the stopped turn has ended meanwhile, and also when the answer arrives after the turn's end is already in the transcript.

## Rust client

- The same six seconds (`NOTICE_TTL`), but the notice leaves at once when the stopped turn, own or started elsewhere, has settled and nothing runs or waits to be sent. An answer that arrives after the turn has settled shows no notice.
- A stop asked at rest (no turn on screen, the backend asked about the open thread) keeps its notice for its six seconds, as in Python: no turn's end is coming to take it.
- A notice that also counts the queued messages handed back (`Stop requested; 2 queued messages returned to the composer.`) stays its six seconds, as in Python: what came back is still news.

## Why

Once the turn's end is in the transcript, a bar reading `Ready | Stop requested.` says a stop is still on its way.
