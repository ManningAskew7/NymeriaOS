# D168: Ctrl+Z undoes, Alt+Z and Ctrl+Shift+Z redo

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/keymap.rs` (`map_ctrl`, `map_char`). Tests: `composer/keymap.rs` (`redo_has_a_spelling_for_every_terminal`), `composer/tests.rs` (`ctrl_z_undoes_a_word_at_a_time_and_ctrl_shift_z_redoes`).

## Python client

Ctrl+Z inserts a literal Ctrl+Z character (0x1A) into the draft: prompt_toolkit's `_insert_ctrl_z` (`key_binding/bindings/basic.py`), which the client leaves live. Undo is Ctrl+_ or Ctrl+X Ctrl+U, and nothing redoes.

## Rust client

Ctrl+Z undoes. Redo is Ctrl+Shift+Z, and Alt+Z for terminals that send Ctrl+Shift+Z as the same byte as Ctrl+Z. Ctrl+_ (and Ctrl+/) and Ctrl+X Ctrl+U undo too, as in Python.

## Why

Ctrl+Z is undo in nearly every editor a user knows, and a literal 0x1A in a chat message is never wanted: the input cleaning would drop it again anyway (D40). The terminal's own suspend is not offered, as in Python.
