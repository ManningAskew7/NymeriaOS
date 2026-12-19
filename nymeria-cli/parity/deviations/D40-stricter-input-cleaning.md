# D40: stricter cleaning of typed and pasted text

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 2. `nym-core` `composer/clean.rs`; tests there (`escape_sequences_go_whole`, `writing_system_marks_stay_and_hiding_characters_go`, `line_breaks_of_every_spelling_become_line_feeds`), `composer/tests.rs` (`a_paste_loses_whole_escape_sequences_and_keeps_its_tabs`, `control_and_bidi_characters_typed_as_keys_are_dropped`), `proptests.rs` (`cleaning_drops_whole_sequences_and_forbidden_characters_only`).

## Python client

Only NUL and the bracketed-paste markers are removed from composer text.

## Rust client

Escape sequences, control characters other than tab and line feed, bidirectional embedding, override and isolate characters, and invisible format characters are removed from what is sent; U+2028 and U+2029 become a line feed. Joiners needed by emoji and by scripts such as Persian are kept, and so are the left-to-right and right-to-left marks that mixed-direction text needs.

## Why

Pasted terminal output otherwise sends raw escape sequences to the model, and bidi overrides can make a prompt read differently from what is sent.
