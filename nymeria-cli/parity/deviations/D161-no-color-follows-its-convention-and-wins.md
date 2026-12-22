# D161: `NO_COLOR` follows no-color.org and wins over `FORCE_COLOR`

- **Area:** Launch
- **Status:** implemented
- **State:** `nym-term` `caps.rs` (`TerminalInfo::detect_on`, which treats an empty variable as unset, and `detect_color`). Tests: `caps.rs` (`no_color_beats_every_other_color_signal`, `force_color_levels_follow_the_convention`, `color_depth_follows_colorterm_term_and_force_color`, `clicolor_force_never_changes_the_depth_the_terminal_names`). Animation is left to `--no-animation` and `NYMERIA_CLI_ANIMATION`.

## Python client

`capabilities.py` counts `NO_COLOR` whenever the name is present, even with an empty value (`"NO_COLOR" in env`, line 147). A truthy `FORCE_COLOR` or `CLICOLOR_FORCE` beats it: the forced branch of `_detect_color_depth` runs before the `NO_COLOR` check (lines 636 to 644). `NO_COLOR` also stops the spinner unless color is forced or `--color always` is given (`color_policy_disables_animation`, lines 192 to 200). `FORCE_COLOR=0` or `false` only means "not forced": color still comes from `TERM`. `yes` and `on` give 16 colors, and any other truthy value the terminal's own depth (or 16). `CLICOLOR_FORCE` is read the same way where `FORCE_COLOR` is not set, so `CLICOLOR_FORCE=1` lowers a 24-bit terminal to 16 colors.

## Rust client

- An empty `NO_COLOR` counts as unset, and a set one turns color off whatever `FORCE_COLOR` or `COLORTERM` say. Only `--color always` brings 16 colors back.
- `NO_COLOR` does not touch the spinner.
- `FORCE_COLOR` reads as its convention writes it: `0` or `false` turns color off, `1` or `true` gives 16 colors, `2` gives 256, `3` (and any other value) 24-bit.
- `CLICOLOR_FORCE` never changes anything, so it is not read. It asks for color where there would be none; here only `NO_COLOR` and `FORCE_COLOR=0` give none, and both are the user's word too and win over it. It names no depth, so it does not lower the one the terminal reports.

## Why

no-color.org says the variable counts only when it is set to a non-empty value, and that it is the user's word against every other color signal. Color and motion are separate choices: `--no-animation` and `NYMERIA_CLI_ANIMATION` are the switches for motion.
