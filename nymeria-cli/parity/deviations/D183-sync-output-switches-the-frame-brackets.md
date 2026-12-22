# D183: `NYMERIA_CLI_SYNC_OUTPUT` switches the frame brackets, with no probe

- **Area:** Terminal
- **Status:** implemented
- **State:** Milestone 7. `nym-term` `caps.rs` (`TerminalInfo::detect_on`, `is_off`). Tests: `caps.rs` (`synchronized_output_can_be_switched_off`).

## Python client

`capabilities.py` (`synchronized_output_override`, lines 411 to 428): `1`, `true`, `yes`, `on` force synchronized output on, `0`, `false`, `no`, `off` force it off, and `auto` (or anything else) decides by itself: inside tmux, GNU screen or Zellij yes, without asking (they send a burst of writes on as one update), elsewhere by a DECRQM 2026 probe. The question comes up only for a session with the pinned footer (`app.py` lines 352 to 368): the answer decides whether that footer may repaint while idle (frames that are not atomic flash).

## Rust client

The same spellings, any case: `0`, `false`, `no`, `off` leave the synchronized-update brackets (DEC mode 2026) off every frame (the closing one is still written once on the way out, where it does nothing); `1`, `true`, `yes`, `on`, `auto`, unset and anything else leave them on. There is no probe (TH08): frames are always bracketed unless switched off, and nothing repaints at rest whatever the setting (SB09).

## Why

A query at startup could block the first paint and answers late or never on some terminals (PLAN 4.3). With no idle repaints there is nothing for the probe to decide; the variable stays the user's way to switch the brackets off on a terminal that mishandles them.
