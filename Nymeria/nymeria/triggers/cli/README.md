# cli/

> **Retired (2026-12-26): this terminal client is unmaintained.** It still
> starts and works with the backend it ships with, but it gets no new
> features and no bug fixes, and new server features may not show in it.
> `nym`, the new terminal client, replaces it.

Interactive terminal CLI for Nymeria (`nymeria cli`).

What may still change here: a security fix, whatever keeps the package
importing and its tests green when shared code moves, and the parts other
things use. Those are `transport/local_login.py` and `token_helper.py`
(`nymeria cli-token`, the local sign-in for other terminal clients),
`completion.py` (`nymeria completion`), and the reducer and one-shot renderer
the shared corpus in `conformance/cli/` is generated from.

## Start here

`app.py`  -  CLI application entry point and main loop.

## Contents

- `app.py`  -  main CLI app
- `capabilities.py`  -  terminal detection and renderer policy: explicit `--renderer` beats the `TERM`/CI heuristics, tty facts beat both; a Windows console with no `TERM` is asked directly (VT enable); `scroll_region_safe` gates the pinned footer (`WT_SESSION` on Windows); `replace_unencodable_output` keeps the REPL's streams from raising on text they cannot encode
- `follow_footer.py`  -  pinned-footer / scroll-region engine behind the Rich REPL
- `commands/`  -  slash command handlers (context, memory, model, system, threads, tools; the todo family is backend-owned since #143)
- `rendering/`  -  terminal output formatting
- `transport/`  -  communication layer
- `state/`  -  CLI session state; `thread_is_draft` is true while the session only holds a reserved thread id, which nothing has written to
- `input.py`, `completion.py`  -  input handling and tab completion; `input.py` joins the two surrogate halves a Windows console delivers for one emoji, as they are inserted and again at submission (neither half can be sent or printed)
- `autonomous.py`  -  autonomous mode support
- `steering.py`  -  messages sent while a turn runs: handed to the backend so the turn absorbs them at its next tool boundary, tracked until they show in the transcript or return to the composer
- `theme.py`  -  terminal color theme
- `terminal_title.py`  -  names the terminal window or tab after the open thread and restores the old title on exit (console API on Windows, xterm title sequences elsewhere); titles are stripped of control characters first
- `header.py`  -  the welcome panel's and status bar's facts: the open thread's (`GET /threads/{id}/overview`), or while there is none yet the account's (`GET /overview`). A launch only reads; `app.py::_start_draft_thread` registers the thread right before its first message
- `lifecycle.py`  -  startup/shutdown
