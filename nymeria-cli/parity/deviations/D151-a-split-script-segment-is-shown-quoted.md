# D151: a `script:` or `text:` segment split at its spaces is shown quoted

- **Area:** Status bar
- **Status:** implemented
- **State:** Milestone 5 fixes, lane W (live check L6). `nym-cli` `chat/model/appearance.rs` (`set_bar`, `quoted`). Tests: `chat/model/tests/look_and_inspect.rs` (`a_script_or_text_segment_split_at_its_spaces_is_shown_quoted`).

## Python client

`statusbar_config.py` refuses the first word that is no segment: `/statusbar set under script:date +%H:%M:%S` answers `Unknown segment: +%H:%M:%S. Built-in segments: ...`, naming the second half of the command as if it were a segment of its own.

## Rust client

The same refusal, and when the word follows a `script:` or `text:` segment, a second line shows the segment as it is written whole: `A script: or text: segment with spaces is written in quotes: "script:date +%H:%M:%S"` (its first word and the words after it up to one that reads as a segment). An unknown word after any other segment is refused as before.

## Why

The word refused is the user's command, cut at a space; the line says how to write it.
