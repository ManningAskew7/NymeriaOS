# D179: a held message is counted by the queued panel and the `queued` segment, not a notice

- **Area:** Queue
- **Status:** implemented
- **State:** Milestone 4. `nym-render` `queued_panel.rs` (the rows and the `+K more queued` count), `status.rs` (the `queued` segment); `nym-cli` `chat/model.rs` (what waits here, listed until it goes). Tests: `chat/model/tests.rs` (`a_message_queued_during_a_turn_is_listed_until_it_goes`), `chat/screen.rs` (`the_queued_panel_is_under_the_composer_above_the_slash_panel_and_never_in_scrollback`), `nym-render/tests/queued_panel_rows.rs` (`past_three_messages_the_rest_are_counted_on_a_row_of_their_own`). No code sets a `Queued message` notice.

## Python client

When a message is held locally behind a busy turn, the runtime sets the status notice `Queued message (1)` or `Queued messages (N)` (`command_routing.py` `queued_notice`, set at `repl_runtime.py` lines 290 and 494), keeps the count true as messages land or come back (`_sync_queued_notice`), and clears it when the session goes idle (`clear_queued_notice_if_idle`). The queued panel and the `queued` segment show the same count beside it.

## Rust client

The count is shown by the queued panel under the composer (each message, at most three, then `+K more queued`) and by the status bar's `queued` segment. The bar's notice slot is left for news.

## Why

The panel and the segment already say it and stay true by construction; a third copy in the notice slot pushes out notices that are news (a stop's answer, a file refused) and has to be kept in step by hand.
