# D85: a form sends its command line without folding its spaces

- **Area:** Forms
- **Status:** implemented
- **State:** Built and tested in `nym-core` `form/mod.rs` (`Form::submit`); fixtures `conformance/cli/forms/fixtures/deviation-folded-spaces.json` and `chain-later-step.json` (session "A value with a run of spaces keeps it"), held by `nym-core/tests/form_fixtures.rs` and `Nymeria/tests/test_cli_form_fixtures.py`. The session wires it (`nym-cli` `chat/model/panels.rs`); `nym-cli` `chat/model/tests/commands.rs` (`every_recorded_form_session_typed_into_the_session_sends_its_line`) runs the same sessions as keys.

## Python client

The confirm substitutes the field values into the tab's command, then splits the result on white space and joins the words with one space before sending (`form_contract._confirm` then `backend._execute_backend_command`). A run of spaces, a tab or a line break inside a quoted value becomes one space: a text value `a  b` reaches the server as `'a b'`, and a confirm question for `/thread delete "my  old  thread"` sends `/thread delete "my old thread" --yes`, which names another thread.

## Rust client

The substituted command is sent as it is, trimmed at both ends, after one `/`: values keep their inner spacing, and the confirm question sends back exactly the line the user typed with ` --yes` after it. The values are quoted as Python quotes them (`shlex.quote` when white space is left inside a trimmed value), so the server reads each as one argument either way.

## Why

The command a form sends is a typed line like any other, and D01 sends typed lines as they are. Folding changes values the user typed (a quoted name with two spaces, a pasted value with a line break) and makes a confirmed line differ from the line that was asked about. The server reads the unfolded line with the same tokenizer, so nothing else changes.
