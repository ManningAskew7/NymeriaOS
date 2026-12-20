# D95: a thread switch starts the screen again from the new thread

- **Area:** Commands
- **Status:** implemented
- **State:** Milestone 3, session lane. `nym-cli` `chat/model/commands.rs` (`switch_to`, `thread_opened`), `chat/model.rs` (`stopped`, `turn_left`, `hand_back`), `chat/model/panels.rs` (`dismiss_form`), `turn_io.rs` (`TurnUpdate::Sent`), `chat/loader.rs` (`open`, the launch's loader), `chat/mod.rs` (`Effect::OpenThread`, `Effect::NewThread`, `Effect::Detach`, `Report::Stopped`), `chat/screen.rs` (`new_thread`). Tests: `chat/model/tests/commands.rs` (`a_switch_hint_opens_the_thread_and_the_next_message_goes_there`, `a_switch_that_cannot_load_keeps_the_thread_and_says_why`), `chat/model/tests/crossings.rs` (`a_stop_asked_before_a_switch_never_stops_or_empties_the_new_thread`, `a_switch_closes_a_form_of_the_thread_left_and_gives_the_draft_back`, `a_switch_before_the_turn_reached_the_server_does_not_cut_its_send_short`, `a_turn_left_before_it_reached_the_server_is_let_go_once_it_does`, `a_turn_left_whose_request_failed_says_so_on_the_thread_open`, `a_switch_forgets_the_title_heard_on_the_thread_left`), `chat/screen.rs` (`a_new_thread_is_drawn_from_its_start_even_before_its_replay`), `tests/commands_pty.rs` (`a_switch_opens_the_other_thread_and_the_next_message_goes_there`, `a_turn_left_by_a_switch_feeds_nothing_to_the_new_thread`, `clear_then_a_switch_shows_the_new_threads_history`).

## Python client

A result with a `switch_thread` hint switches the session's thread, shows the result's first line as a status notice, and draws the header and the new thread's history from the top of the screen (`app.py` `_render_current_thread_history_above_prompt`). It stops following a background turn.

## Rust client

- The new thread is read through the launch's own loader (history and overview together), then the screen is replayed from its welcome panel: its history, and under it the command's result. The bar names it (the overview's title, else the label the hint gave).
- Messages that were waiting for the old thread go back to the user, with a notice: they were typed for that thread. They join the composer's draft, or, while a form is open, the chat draft it put aside (D96). Messages typed while the new one loads go to the new one once it is open. Commands wait for the load.
- A form open when the switch lands asked about the thread left: it closes with its note (`{title}: closed, nothing sent.`) in the new thread's transcript, and the draft it put aside comes back. A step of it waiting behind the switch is dropped.
- A turn this session was running on the thread it left keeps running on the server. Once its message has reached the server (its stream opened), the client stops listening to it and one line in the new transcript says so, naming that thread. Before then, letting go could cut the request short, so the client keeps listening until it has, then lets go with the same line, and holds messages for the new thread meanwhile (a notice says why). If that request ends first, a line names the thread and says what became of the message: one never sent comes back to the composer, one that may have reached the server is said to be in that thread's history if it did. Nothing of that turn reaches the new thread's transcript.
- A stop asked for the thread left whose answer arrives after the switch changes nothing: it neither stops a turn on the new thread nor hands anything back. With steering (D106) it still hands back the text it took out of a queue.
- When the thread cannot be read, the session stays on the old thread, shows the result and an error naming the reason, and hands back what was typed meanwhile.

## Why

The replay is the engine's one way to start the screen over (the plan names thread switching as its use), and drawing from data keeps live and replayed rows the same (D61). Sending queued messages to a thread the user has left would put them where the user no longer looks. A message the user sent must not be lost to a switch typed while it was on its way.
