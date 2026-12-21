# D27: copy over ssh

- **Area:** Clipboard
- **Status:** implemented
- **State:** Milestone 3b, lane A: `/copy` through the terminal (OSC 52). `nym-term` `caps.rs` (`Clipboard`, decided from the environment only), `encode.rs` (`clipboard_write`), `nym-cli` `chat/model/inspect.rs` (`copy`, `COPY_LIMIT`), `chat/screen.rs` (the write rides the next frame). Milestone 6, lane PW and its review fixes: the native route, `chat/clipboard_io.rs` (`Native`, `Order`, `environment`, `copy`), `chat/model.rs` (`Terminal::native_first`), `chat/model/inspect.rs` (`copy_done`), `chat/model/doctor.rs` (the clipboard row). Tests: `caps.rs` (`the_clipboard_route_is_decided_from_the_environment`), `encode.rs` (`a_clipboard_write_follows_its_route`), `chat/model/tests/own.rs` (`copy_*`, `a_refused_copy_names_the_setting_that_sends_it_anyway`, and from `copy_goes_to_a_clipboard_program_where_the_terminal_is_not_known_to_take_it` to `a_second_copy_waits_for_the_program_of_the_first`), `chat/model/tests/lane.rs` (`doctor_terminal_says_how_pastes_arrive_and_the_route_copy_takes`), `chat/clipboard_io.rs` (stand-in programs on a PATH of the test's own: the text, the environment, the output, the wait), `chat/screen.rs` (`a_copy_goes_out_with_the_next_frame_and_leaves_nothing_on_screen`), `tests/own_pty.rs` (`copy_puts_the_reply_on_the_terminals_clipboard_and_says_how_much`), `tests/paste_pty.rs` (`copy_on_this_machine_goes_through_a_clipboard_program`, `copy_over_ssh_goes_through_the_terminal_and_starts_no_program`). `clip.exe` is written blind (D140).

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

On this machine (no SSH variables), where the terminal is unknown or refuses OSC 52, `/copy` first gives the text to a clipboard program, the first found on PATH among those that can reach a clipboard from here: `wl-copy` when `WAYLAND_DISPLAY` is set, then `xclip -selection clipboard` and `xsel --clipboard --input` when `DISPLAY` is set; `pbcopy` on macOS; `clip.exe` on Windows (fed UTF-16). It runs off the loop, directly (never through a shell), with the text on its standard input, its output dropped (the X and Wayland programs leave a process behind that keeps the selection), and at most 3 seconds, finding it included, after which it is ended and reaped. It gets only the variables it needs, as the Python client's allow-list gives them: `PATH`, `HOME`, the locale (`LANG`, `LC_ALL`, `LC_CTYPE`), `TMPDIR`, the displays (`DISPLAY`, `XAUTHORITY`, `WAYLAND_DISPLAY`, `XDG_RUNTIME_DIR`), macOS's `__CF_USER_TEXT_ENCODING`, and what a Windows program needs to start (`SystemRoot`, `ComSpec`, `PATHEXT`, the profile and temporary directories); no token or `NYMERIA_*` variable reaches it. The answer names it: `Copied response to the clipboard with xclip (N chars)`, with no size bound. When none is found or it fails, the answer says so and the terminal's route follows as above (a warning when the write is sent, an error when the terminal refuses it). Over SSH a program is never used, even when asked for: it would fill the remote machine's clipboard. Nor inside GNU screen (`STY` set), unless asked for: the session may have been attached from another machine since it started, and its environment still names the display it started with. `NYM_CLIPBOARD=native` tries the program first whatever the terminal takes; `NYM_CLIPBOARD=terminal` never starts one (the test suite sets it, so no test reaches the machine's clipboard). `/doctor terminal` names the route in the order it is tried, and why no program is tried when a setting or GNU screen says so.

## Why

The point of a terminal client used over SSH is that the clipboard that matters is the local one. On this machine the two clipboards are one, and a program reaches it where the terminal does not.
