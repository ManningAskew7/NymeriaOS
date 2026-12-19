# D38: Backspace deletes a whole cluster

- **Area:** Input
- **Status:** planned
- **State:** Built and tested in `nym-core::composer`; not user-facing until milestone 2.

## Python client

Backspace and Delete remove one code point, which can leave half of an emoji or a bare combining mark.

## Rust client

Backspace and Delete remove one extended grapheme cluster: a whole emoji sequence, a letter with its accents, or a conjunct such as a Devanagari one typed with three keys.

## Why

The caret already moves by cluster, and a half-deleted cluster renders as garbage in most terminals.
