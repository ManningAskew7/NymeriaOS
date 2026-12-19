# D34: Alt+Enter inserts a newline in forms

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core` `composer/` (the key map has no form exception; `alt_enter_inserts_a_newline`, `shift_enter_inserts_a_newline`), and Alt+Enter already makes a newline in the chat composer. The forms it is about arrive with milestone 3.

## Python client

Alt+Enter is disabled while a form is open, because prompt_toolkit's half-second escape wait made Escape then Enter read as Alt+Enter.

## Rust client

Alt+Enter (and Shift+Enter or Ctrl+Enter where the terminal reports them) inserts a newline in a form text step as well.

## Why

With the short escape timeout (D15) the two gestures no longer collide, so the restriction has no purpose.
