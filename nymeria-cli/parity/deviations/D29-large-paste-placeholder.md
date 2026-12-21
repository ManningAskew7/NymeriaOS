# D29: large paste placeholder

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 6, lane PW. `nym-core` `composer/paste.rs` (`MAX_CHARS`, `MAX_LINES`, `Paste`, `Views`), `composer/buffer.rs` (the pastes beside the text, `Cut` for kills and yanks), `composer/mod.rs` (`text` and `caret` read the full text, `layout_request` the drawn one), `composer/clean.rs` (the mark is never typed or pasted), `composer/completion.rs` (no completion into a paste), `nym-cli` `chat/history_file.rs` (`MAX_LINE_BYTES`, the history file's longest line, older than this). Tests: `composer/paste.rs`, `composer/tests.rs` (from `a_large_paste_is_drawn_as_its_label_and_submitted_in_full` to `up_into_a_label_joined_to_a_prepend_character_still_moves`), `composer/proptests.rs` (large pastes in every walk; `up_and_down_move_on_every_press_while_a_row_is_left`), `nym-cli` `chat/model/tests/pastes.rs`, `tests/paste_pty.rs` (`a_large_bracketed_paste_shows_its_label_and_reaches_the_backend_whole`).

## Python client

A paste is inserted whole, however long.

## Rust client

A paste of more than 1,000 characters or more than 10 lines (counted after cleaning, bracketed or told apart by its speed, D139) is one element of the draft, drawn as `[pasted text #N: 1,234 chars, 42 lines]`. The label wraps and narrows like text. The element is one unit for Left, Right, Backspace, Delete, the word motions and kills (a word of its own), and one step for undo and redo; text can be typed before and after it, and several can be in one draft, each with its own number and text (a new one takes the number above the highest shown; an empty draft starts again at #1). A kill keeps it whole, and a yank puts it back with a fresh number. Up and Down through a label land at its start going up and its end going down, so every press moves.

Everything that leaves the composer carries the full text in its place: the message sent and its echo, a message queued during a turn, the external editor, the history file, a form's value, `/retry` (which sends the echo again). A message over 256 KB (as the history file writes it) is sent whole but left out of the history file, which keeps no line that long. The slash panel, the secret rule and the `@file` parser read the full text, so an `@path` inside a pasted block is taken as if typed. A form's secret step takes a large paste as plain masked text.

Choices:

- What comes back is text, not an element: the editor's result, a message handed back or recalled, a history entry and a draft a form put aside. Only a paste is collapsed.
- Tab completes an `@path` only outside a paste: a token that runs into one is not offered, since the paste's text cannot be edited in place.
- The backslash rule at Enter reads the draft's own text: a backslash ending a pasted block is the paste's and Enter sends.

## Why

A long log or file pasted into the composer would fill the screen and push the conversation away, and editing around it would be slow. The full text is what the user meant to send.
