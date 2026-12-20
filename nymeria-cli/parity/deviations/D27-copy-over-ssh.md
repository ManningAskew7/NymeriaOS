# D27: copy over ssh

- **Area:** Clipboard
- **Status:** implemented
- **State:** Milestone 3b, lane A: `/copy` through the terminal (OSC 52). `nym-term` `caps.rs` (`Clipboard`, decided from the environment only), `encode.rs` (`clipboard_write`), `nym-cli` `chat/model/inspect.rs` (`copy`, `COPY_LIMIT`), `chat/screen.rs` (the write rides the next frame). Tests: `caps.rs` (`the_clipboard_route_is_decided_from_the_environment`), `encode.rs` (`a_clipboard_write_follows_its_route`), `chat/model/tests/own.rs` (`copy_*`, `a_refused_copy_names_the_setting_that_sends_it_anyway`), `chat/screen.rs` (`a_copy_goes_out_with_the_next_frame_and_leaves_nothing_on_screen`), `tests/own_pty.rs` (`copy_puts_the_reply_on_the_terminals_clipboard_and_says_how_much`). The native clipboard tools are an open gap (milestone 6).

## Python client

`/copy` runs a clipboard tool of the machine the client runs on (`pbcopy`, `xclip`, `xsel`, `wl-copy`), so over SSH it copies on the remote machine, or fails there.

## Rust client

`/copy` (same arguments, selection and messages) sends the text through the terminal with OSC 52, so it lands on the clipboard of the machine the terminal runs on, also over SSH. The route is decided from the environment only:

- a terminal known to take it (kitty, Ghostty, WezTerm, Alacritty, Windows Terminal, VS Code): the plain write, `Copied <what> to clipboard (N chars)`;
- inside tmux: the plain write and a passthrough-wrapped one, and the answer says tmux needs `set-clipboard on` (or `allow-passthrough on`);
- an unknown terminal: the write, and the answer says it may not have arrived;
- `TERM=dumb`, GNU screen, Apple Terminal and VTE terminals (GNOME Terminal and its kin), which do not take it: nothing is written, and an error says why and to select the text in scrollback instead.

A refusal needs a sure sign, since a wrong one costs a working `/copy` while a write that is not taken costs nothing: GNU screen is `TERM=screen*` with `STY` set (a tmux over SSH also calls itself `screen`, and a terminal started inside screen inherits `STY`), and a VTE terminal is `VTE_VERSION` with `TERM=xterm-256color` and no `XTERM_VERSION` (any terminal opened from a VTE shell inherits `VTE_VERSION`). Anything less is an unknown terminal. `NYM_CLIPBOARD=osc52` says the terminal takes it, whatever the environment suggests (inside tmux the tmux route stays); a refusal names that setting. The scrollback rule is decided apart and stays cautious: either sign of GNU screen keeps a replay from clearing scrollback.

The text is bounded (75,000 bytes, whose base64 form is at most 100,000 bytes); a longer one is refused with its size. The answer never repeats the text.

## Why

The point of a terminal client used over SSH is that the clipboard that matters is the local one.
