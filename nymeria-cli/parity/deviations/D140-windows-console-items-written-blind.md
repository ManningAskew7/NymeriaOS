# D140: Windows console items, written blind

- **Area:** Platform
- **Status:** implemented
- **State:** Milestone 6, lane PW and its review fixes. Never run: type-checked for `x86_64-pc-windows-gnu` only, with the pure parts tested on Linux. `nym-term` `caps.rs` (`Platform`, `TerminalInfo::detect_on`: color and paste bursts), `modes.rs` (`Modes::for_terminal`), `io.rs` (`convert`: the Shift of a typed character), `nym-cli` `signals.rs` (the console control events), `chat/clipboard_io.rs` (`clip.exe`), `chat/mod.rs` and `demo.rs` (the modes per platform), `nym-core` `composer/burst.rs` (a CRLF typed as two keys). Tests: `caps.rs` (`windows_consoles_get_24_bit_color_and_the_color_variables_still_rule`, `paste_bursts_are_on_where_no_paste_event_arrives_and_can_be_named`), `modes.rs` (`unix_writes_every_mode_and_windows_leaves_out_what_its_input_cannot_answer`), `io.rs` (`a_character_from_the_windows_console_has_its_shift_in_it_already`), `signals.rs` (`console_events_exit_as_the_signals_they_stand_for`), `chat/clipboard_io.rs` (`clip_exe_reads_utf16_after_a_byte_order_mark`, `clip_exe_is_fed_utf16_after_a_byte_order_mark`), `composer/burst.rs` (`a_crlf_typed_as_two_keys_inside_a_paste_is_one_line_break`).

## Python client

prompt_toolkit's own Windows console support.

## Rust client

Written from the documentation and the libraries' source, never run on Windows:

- **Color:** on Windows the console gets 24-bit color (Windows Terminal by `WT_SESSION`, the console of Windows 10 and later with virtual terminal processing, which the input library switches on). `NO_COLOR`, `FORCE_COLOR` and `COLORTERM` keep their meaning, and `TERM=dumb` is refused as elsewhere (D182).
- **Ending:** Ctrl+C (2), Ctrl+Break (3, the console's quit: ignored while another program has the console, as SIGQUIT is) and closing the window (1) leave through the same restoring exit path as a Unix signal, exit status 128 plus the number. tokio's handler holds the close event until the process ends, so the restore runs first. Windows sends the logoff and shutdown events to services only: an interactive console program is ended at logoff without one, so they are not listened for.
- **Modes:** keys come from console input records, which carry neither a bracketed paste nor a kitty key report, so neither is switched on (nor off at the end); nor is the window title (D184). On Unix the bytes written are unchanged.
- **Shift:** a console record names the character Shift made (`<`), a kitty key report the key without it, so on Windows the Shift of a character that is not a letter is dropped. Without that, Alt+< on a US keyboard would read as the German Alt+> (D185).
- **Paste:** the burst detector (D139) is on. A guess, since how the console types a pasted CRLF is unknown: inside a paste an Enter followed at once by Ctrl+J or Ctrl+Enter is one line break, so the line breaks of a CRLF paste do not double if it arrives as two keys.
- **Clipboard:** `/copy` on this machine may use `clip.exe`, fed UTF-16 after a byte order mark, with the variables a Windows program needs to start (D27). Whether `clip.exe` keeps the byte order mark out of the clipboard is unknown.

"Never run" covers all of the above and the console module of `io.rs`: none has been seen working on Windows; the cross-platform logic around them is tested on Linux (the CRLF rule in `composer/burst.rs`, `a_crlf_typed_as_two_keys_inside_a_paste_is_one_line_break`; the bytes `clip.exe` is fed, through a stand-in of that name, `chat/clipboard_io.rs` `clip_exe_is_fed_utf16_after_a_byte_order_mark`).

## Why

Windows is a target of the release builds, and the parts that depend on its console are written now so the first run there starts from working code rather than none.
