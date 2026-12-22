# D196: what comes back or is said while the editor has the terminal waits for its end

- **Area:** Input
- **Status:** implemented
- **State:** Milestone 7 review fixes. `nym-cli` `chat/model/away.rs`, `chat/model.rs` (`edited`, `hand_back`), `chat/model/bar.rs` (`show_notice`). Tests: `chat/model/tests/refused.rs` (`a_message_refused_while_the_editor_has_the_draft_goes_below_the_edited_text`, `what_a_stop_hands_back_while_the_editor_has_the_draft_goes_below_the_edited_text`, `what_was_said_while_the_editor_had_the_terminal_is_said_when_it_is_back`, `only_the_newest_notices_are_said_after_a_long_absence_and_the_editors_failure_first`).

## Python client

The composer's buffer still takes text while the external editor runs, and the editor's text then replaces the whole buffer (prompt_toolkit `Buffer.open_in_editor`): a refused message or a queued one that came back meanwhile is gone, with nothing said. A status notice counts its time from when it was set (`repl_runtime.py` `set_status_notice`), so one set while the editor is open is usually over before anyone sees it.

## Rust client

- What comes back to the draft while the editor has it (a refused message, messages a stop or a failed turn hands back) waits, and joins the editor's text below a `---` line. An editor closed on an empty draft leaves just what came back; one that failed leaves the draft, with what came back below it.
- Notices said while the editor or the transcript's pager has the terminal are said again when it is back, one after another, each for its full time. The newest five are kept, a repeated one once, and the editor's own failure comes first.

## Why

Both hold what the user typed or needs to know, and the user cannot see the screen at that moment. Writing in an editor takes minutes, so this is the usual case there, not a rare one.
