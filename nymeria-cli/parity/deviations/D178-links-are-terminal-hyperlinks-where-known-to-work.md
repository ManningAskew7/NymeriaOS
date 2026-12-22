# D178: links are terminal hyperlinks on terminals known to take them

- **Area:** Rendering
- **Status:** implemented
- **State:** Milestone 1. `nym-term` `caps.rs` (`TerminalInfo::detect_on`: `hyperlinks` on for kitty, Ghostty, WezTerm, iTerm2, Alacritty, VTE terminals, Windows Terminal, VS Code and Konsole, never inside tmux, Zellij or GNU screen), `encode.rs` (the OSC 8 span), `nym-render` `markdown/inline.rs` (a target is linked only when it is a safe one, `text::is_safe_link_target`). Tests: `nym-term/src/caps.rs` (`known_brands_get_links_clipboard_and_reflow`, `unknown_terminal_gets_the_conservative_answers`, `multiplexers_are_detected_and_zellij_turns_extras_off`, `gnu_screen_is_a_multiplexer_whichever_way_it_shows`), `nym-term/src/encode.rs` (`hyperlinks_wrap_the_span_and_close_before_the_row_ends`), `nym-render/tests/snapshots.rs` (`ascii_glyphs_and_terminal_hyperlinks`), `nym-cli/tests/terminal_pty.rs` (`a_link_shows_its_address_where_gnu_screen_would_drop_the_link`). Planned in PLAN.md 4.3.

## Python client

Rich's `Markdown` is built with `hyperlinks=False` (`rendering/rich_markdown.py` line 183), so a link is never a terminal hyperlink: it is drawn as `text (address)` everywhere.

## Rust client

On a terminal known to take OSC 8 hyperlinks, a link to a safe target (`http`, `https`, `mailto`) is drawn as its text, clickable, with no address after it; each row closes the link before it ends. Elsewhere (an unknown terminal, any multiplexer, a target such as `file:` or `javascript:`) the link is drawn as `text (address)`, as in Python. The multiplexers are tmux, Zellij and GNU screen, the last told by either of its signs (a `TERM` that starts with `screen`, or `STY`): it drops the hyperlink sequence, so the address would be nowhere.

## Why

Where the terminal can open a link, the text alone reads better and the address does not wrap the row; where it cannot, or the client cannot tell, the address stays visible. Unsafe targets are never made clickable.
