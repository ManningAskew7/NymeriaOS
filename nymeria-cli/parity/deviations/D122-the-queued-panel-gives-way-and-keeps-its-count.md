# D122: the queued panel gives way by its own order and keeps its count

- **Area:** Rendering
- **Status:** planned
- **State:** Milestone 4, lane A2. Drawn by `nym-render` `queued_panel.rs` (`queued_panel_rows`, `queued_panel_height`); tests `nym-render/tests/queued_panel_rows.rs`. Not in the live region yet: the session places it under the composer (milestone 4, lane B).

## Python client

`rendering/queued_panel.py`: always its full height, up to three rows `queued N: text` and `+K more queued`, each padded to the width (taken as at least 8 columns, so a narrower terminal is overrun); it sits last in the footer, under the slash and form panels (`repl_runtime.py` footer layout).

## Rust client

- The same rows and words, cut by display columns with `...`, folded to one line, cleaned. No row is padded (D07), and none is wider than the terminal.
- Given fewer rows than it needs, it lists fewer messages and keeps the count (`queued 1: a`, `+4 more queued`); at one row it lists the oldest message alone.
- It sits under the composer, above a slash or form panel, which is drawn at the room left (`footer::panel_room`), so the panel being worked in gives way by its own order (D92).

## Why

The live region never exceeds the screen and the caret's row survives (D92). A count says what is hidden; rows cut from the bottom would hide the count first.
