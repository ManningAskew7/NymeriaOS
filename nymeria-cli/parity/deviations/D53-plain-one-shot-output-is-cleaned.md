# D53: plain one-shot output is cleaned

- **Area:** One-shot
- **Status:** implemented
- **State:** Milestone 1. `nym-core` `oneshot.rs` (`OneShotPlain`); tests `nym-core/tests/oneshot.rs` (`plain_output_is_cleaned_where_json_output_is_raw`), `properties.rs` (`plain_one_shot_output_is_clean_and_ends_its_line`).

## Python client

Plain `nymeria cli -m` writes server text to stdout and stderr as received: reply text, reasoning, tool names, result previews and error text can carry escape sequences, carriage returns and bidirectional overrides straight to the terminal.

## Rust client

Everything the plain format writes passes through the same cleaning as the rest of the client's output (D54: control sequences removed whole, every line break a line feed, other control characters, bidirectional overrides and invisible format characters removed). `--format json` stays raw: JSON escaping keeps control characters inert and a script gets what the server sent.

## Why

Plain output usually lands on a terminal, and server text (a tool result above all) is not trusted to be safe there (EB20).
