# D86: small differences of the form engine

- **Area:** Forms
- **Status:** implemented
- **State:** Built and tested in `nym-core` `form/` (`adapt.rs`, `mod.rs`) and `hints.rs`; fixtures `conformance/cli/forms/fixtures/deviation-case-folding.json`, `deviation-duplicate-labels.json`, `deviation-non-text-values.json`, `deviation-draft-line-break.json`, held by `nym-core/tests/form_fixtures.rs`, `nym-core/tests/hints.rs` and `Nymeria/tests/test_cli_form_fixtures.py`. The session wires it (`nym-cli` `chat/model/panels.rs`); `nym-cli` `chat/model/tests/commands.rs` (`every_recorded_form_session_typed_into_the_session_sends_its_line`) runs the same sessions as keys.

## Python client

- Where a form or a state hint should hold text, any other JSON value is read through `str()`: an option id `42` becomes the option `42`, a thread id `42` switches to the thread `42`, a list becomes its Python spelling.
- Enter finds the tab to submit by its label, first match: with two tabs of one label, Enter on the second sends the first tab's command with the second tab's selection in it.
- The filter folds case with `str.casefold`, so `STRASSE` finds `Hauptstraße`.
- Stepping to a tab whose kept text has a line break inside it puts that tab's list cursor on the first row: the cursor is held to the rows the kept text leaves with the line break still in it, which is none, before the composer's text (line breaks dropped) filters the list again.

## Rust client

- Only a JSON string is text. Anything else where text belongs reads as absent: such an option, field, tab or form is dropped by the same rules as a missing value, and such a hint is ignored.
- Enter submits the tab on screen, with its own command.
- The filter folds case by Unicode lowercasing, which leaves apart a few letters full case folding joins (the sharp s and `ss`, the final sigma and sigma, some ligatures). Letters with a lowercase form, which covers every model, tool and command name, match as in Python.
- A kept text is read without its line breaks from the moment the tab is entered; the cursor moves only when that filter leaves fewer rows than its place.

## Why

The server sends text in every one of these places, so the first two arise only from a malformed or hand-made payload, where reading a number as an id or sending another tab's command is a guess, and dropping or keeping to the screen is the safe reading. Full case folding needs a Unicode table the standard library does not carry; lowercasing differs only for letters no command, model or tool name uses. The last one removes a window in which the cursor depends on a character the filter never sees.
