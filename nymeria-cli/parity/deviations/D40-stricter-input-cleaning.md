# D40: stricter cleaning of typed and pasted text

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

Only NUL and the bracketed-paste markers are removed from composer text.

## Rust client

Escape sequences, control characters other than tab and line feed, bidirectional embedding, override and isolate characters, and invisible format characters are removed from what is sent; U+2028 and U+2029 become a line feed. Joiners needed by emoji and by scripts such as Persian are kept.

## Why

Pasted terminal output otherwise sends raw escape sequences to the model, and bidi overrides can make a prompt read differently from what is sent.
