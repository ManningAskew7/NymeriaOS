# D162: without `COLORTERM`, known terminal programs get 24-bit color and any other terminal 16

- **Area:** Launch
- **Status:** implemented
- **State:** `nym-term` `caps.rs` (`Brand::detect`, `detect_color`). Tests: `caps.rs` (`color_depth_follows_colorterm_term_and_force_color`, `unknown_terminal_gets_the_conservative_answers`, `known_brands_get_links_clipboard_and_reflow`, `multiplexers_are_detected_and_zellij_turns_extras_off`).

## Python client

Without `COLORTERM=truecolor|24bit`, `_term_color_depth` (`capabilities.py` lines 680 to 710) reads `TERM` alone: `truecolor`, `24bit` or a `-direct` suffix give 24-bit, `256color` gives 256, a name holding `color`, `ansi`, `xterm`, `screen`, `tmux`, `rxvt`, `vt100`, `vt220`, `linux` or `cygwin` gives 16, and any other name none. An empty `TERM` on Linux or macOS is no color at all (`_term_is_usable`). So `TERM=alacritty` or `TERM=foot` gets no color, and the terminal program's own variables (`TERM_PROGRAM`, `KITTY_WINDOW_ID`, `VTE_VERSION`) are never read.

## Rust client

- `COLORTERM`, `FORCE_COLOR` and `TERM=dumb` decide first, as in D161.
- A terminal program known to draw 24-bit color (kitty, Ghostty, WezTerm, iTerm2, Alacritty, VTE terminals, Windows Terminal, VS Code, Konsole), recognized by its own variables or its `TERM`, gets 24-bit color. Inside tmux or Zellij these variables are not believed: they describe the terminal the multiplexer started from.
- Otherwise `256color` in `TERM` (or Apple Terminal) gives 256 colors, and any other `TERM`, an empty or unknown one included, gives 16. A `-direct` suffix is not read.

## Why

Many terminals that draw 24-bit color never set `COLORTERM` (it does not survive `ssh` or `sudo`) and keep a plain `TERM`; their own variables say what they are. Every terminal this client runs in takes the 16 basic colors, so an unknown name is not a reason to draw none. `--color never` and `NO_COLOR` remain the way out.
