# D169: selection is the terminal's own

- **Area:** Input
- **Status:** implemented (no test)
- **State:** `nym-core` `composer/keymap.rs` (`Keymap::map`: Shift is not read on the arrows, Home and End, so a shifted key moves the caret as the plain key does). No selection state exists in the composer.

## Python client

prompt_toolkit's shift-selection bindings are live (`load_emacs_shift_selection_bindings`, `key_binding/bindings/emacs.py`): Shift with an arrow, Home or End, and Ctrl+Shift with Left or Right, select text in the composer; typing or Backspace replaces the selection, and its cut keys put it on prompt_toolkit's own clipboard, which is not the system's.

## Rust client

The composer has no selection. Shift with an arrow, Home or End moves the caret like the plain key. Text is selected and copied with the terminal's own selection (the mouse), which reaches the system clipboard; the composer cuts and pastes with the kill ring (Ctrl+K, Ctrl+U, Ctrl+W, Alt+D, Ctrl+Y, Alt+Y).

## Why

The client never captures the mouse (a rule of this client), so the terminal's selection always works, and it is the one that reaches the clipboard. A second, keyboard-only selection whose cuts stay inside the client would be a separate clipboard to explain.
