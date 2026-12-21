# D170: inside a form, the editor key and path completion do nothing

- **Area:** Forms
- **Status:** implemented (no test)
- **State:** Milestone 3. `nym-cli` `chat/model/panels.rs` (`form_key`: a `KeyOutcome::OpenEditor` or `KeyOutcome::Complete` from the composer is dropped while a form is open). Read in code; no test presses Ctrl+X Ctrl+E or Tab in a one-step form.

## Python client

- Ctrl+X Ctrl+E has no form filter (`input.py` lines 838 to 840): in a form it opens `$VISUAL` or `$EDITOR` on the step's value, a secret step's value included, which prompt_toolkit writes to a temporary file.
- Tab steps between tabs only when the form has more than one (`form_tab_enabled`, `repl_runtime.py` line 1219; the binding at `input.py` lines 770 to 784). In a one-step form Tab falls through to the completer, which completes an `@path` typed in the step's value.

## Rust client

In a form, Ctrl+X Ctrl+E and a Tab that would complete a path do nothing; Tab and Shift+Tab still step between the tabs of a form that has several. The editor and `@path` completion work as before once the form is closed.

## Why

A step's value is a command argument, often a secret: handing it to an editor puts it in a file on disk. `@path` names a file to attach to a chat message, and a step's value is never read for attachments, so completing one there helps nothing.
