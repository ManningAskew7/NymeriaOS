# D34: Alt+Enter inserts a newline in forms

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

Alt+Enter is disabled while a form is open, because prompt_toolkit's half-second escape wait made Escape then Enter read as Alt+Enter.

## Rust client

Alt+Enter (and Shift+Enter or Ctrl+Enter where the terminal reports them) inserts a newline in a form text step as well.

## Why

With the short escape timeout (D15) the two gestures no longer collide, so the restriction has no purpose.
