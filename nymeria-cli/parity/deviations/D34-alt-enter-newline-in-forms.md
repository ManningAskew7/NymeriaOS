# D34: Alt+Enter inserts a newline in forms

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 3. `nym-core` `composer/keymap.rs` has no form exception, and `nym-cli` `chat/model/panels.rs` (`form_key`) hands every key a form does not take to the composer; the step's value drops line breaks (`nym-core` `form/mod.rs` `set_input`, `one_line`). Tests: `nym-core/src/composer/tests.rs` (`alt_enter_inserts_a_newline`, `shift_enter_inserts_a_newline`), `nym-core/src/composer/keymap.rs` (`enter_submits_and_every_modified_enter_inserts_a_newline`). The form case itself is read in code: no session test presses Alt+Enter in a form.

## Python client

The client's own Alt+Enter binding is off while a form is open (`input.py:672-679`), because prompt_toolkit's half-second escape wait made Escape then Enter read as Alt+Enter. What prompt_toolkit's own Escape Enter binding then does in a form is not established (`MATRIX.md`, KB06).

## Rust client

Alt+Enter (and Shift+Enter or Ctrl+Enter where the terminal reports them) inserts a newline in a form text step as well. As in Python, where a step's text becomes its value (and a list's filter) the line breaks are dropped, so the newline shows in the composer and sends nothing.

## Why

With the short escape timeout (D15) the two gestures no longer collide, so the restriction has no purpose.
