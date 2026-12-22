# D122: the queued panel gives way by its own order and keeps its count

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 4. Drawn by `nym-render` `queued_panel.rs` (`queued_panel_rows`, `queued_panel_height`; lane A2, the key at the milestone 7 close-out), placed by `nym-cli` `chat/screen.rs` (`build`; lane B), its rows and the bar's count from the steering machine (`rows`, `count`). Tests: `nym-render/tests/queued_panel_rows.rs`, `chat/screen.rs` (`the_queued_panel_is_under_the_composer_above_the_slash_panel_and_never_in_scrollback`), `chat/model/tests/steering.rs` (`the_queued_panel_names_down_exactly_while_it_takes_messages_back`), `tests/chat_pty.rs` (`typing_during_a_stream_is_kept_and_a_message_submitted_meanwhile_goes_into_the_turn`).

## Python client

`rendering/queued_panel.py`: always its full height, up to three rows `queued N: text` and `+K more queued`, each padded to the width (taken as at least 8 columns, so a narrower terminal is overrun); it sits last in the footer, under the slash and form panels (`repl_runtime.py` footer layout).

## Rust client

- The same rows, cut by display columns with `...`, folded to one line, cleaned. The last one names the key that takes the messages back (`(Down takes it back)`), where the message keeps at least 16 columns beside it, and only while Down does that: not with a form, the slash panel or the `@path` menu below it, not while Down moves in the draft or the history, and not while they are already on their way back. No row is padded (D07), and none is wider than the terminal.
- Given fewer rows than it needs, it lists fewer messages and keeps the count (`queued 1: a`, `+4 more queued`); at one row it lists the oldest message alone.
- It sits under the composer, above a slash or form panel, which is drawn at the room left (`footer::panel_room`), so the panel being worked in gives way by its own order (D92).

## Why

The live region never exceeds the screen and the caret's row survives (D92). A count says what is hidden; rows cut from the bottom would hide the count first.
