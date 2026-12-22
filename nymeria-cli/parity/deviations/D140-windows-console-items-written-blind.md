# D140: Windows console items, written blind

- **Area:** Platform
- **Status:** implemented
- **State:** Milestone 6, lane PW and its review fixes. First run on Windows 11 on 2026-12-22, which found the output, Alt code and slow batch faults below. `io.rs` (`Output`, `AltCodes`, `BATCH_TIME`), `nym-cli` `tests/windows_console.rs` (the real binary in a console). `nym-term` `caps.rs` (`Platform`, `TerminalInfo::detect_on`: color and paste bursts), `modes.rs` (`Modes::for_terminal`), `io.rs` (`convert`: the Shift of a typed character), `nym-cli` `signals.rs` (the console control events), `chat/clipboard_io.rs` (`clip.exe`), `chat/mod.rs` and `demo.rs` (the modes per platform), `nym-core` `composer/burst.rs` (a CRLF typed as two keys). Tests: `caps.rs` (`windows_consoles_get_24_bit_color_and_the_color_variables_still_rule`, `paste_bursts_are_on_where_no_paste_event_arrives_and_can_be_named`), `modes.rs` (`unix_writes_every_mode_and_windows_leaves_out_what_its_input_cannot_answer`), `io.rs` (`a_character_from_the_windows_console_has_its_shift_in_it_already`), `signals.rs` (`console_events_exit_as_the_signals_they_stand_for`), `chat/clipboard_io.rs` (`clip_exe_reads_utf16_after_a_byte_order_mark`, `clip_exe_is_fed_utf16_after_a_byte_order_mark`), `composer/burst.rs` (`a_crlf_typed_as_two_keys_inside_a_paste_is_one_line_break`).

## Python client

prompt_toolkit's own Windows console support.

## Rust client

Written from the documentation and the libraries' source. Seen working in a Windows 11 console (`tests/windows_console.rs`): output, modes, pastes, Ctrl+C with no turn running, resizing, leaving.

- **Output:** frames go to the console as Unicode text (`WriteConsoleW`), not as bytes to its handle: those are read in the console's code page (437 on most machines), which drew every character beyond ASCII as three others. The code page is left alone, since the shell shares it.
- **Symbols no key makes:** the console types a pasted dash, curly quote or arrow as an Alt code, which the input library reports as a key release. A release of a character beyond ASCII with no key down is taken as typed. Limit: an ASCII character the layout has no key for is still lost.
- **Slow input:** the console takes tens of microseconds a key, so a batch of input also ends after half of `KEY_GAP`. A thousand keys in one batch took longer than `QUIET`, and a long paste came out as several.
- **Timers:** the system timers behind tokio tick every 16 ms, which made the 8 ms a typed key is held (D139) 17 to 35. The session's deadlines are waited out on a thread, whose timer is finer; and a frame that changes nothing is not written, since the console draws at most every 16 ms and the next one waited for it (`nym-cli` `timer.rs`, `nym-term` `engine.rs`, `a_typed_key_is_on_screen_well_before_the_next_one`).
- **`localhost`:** Windows gives `::1` first and lets a connection to a port nothing listens on hang, so every launch at a backend on 127.0.0.1 waited 300 ms for the next address. `localhost` is tried on 127.0.0.1 first there, then on `::1` (`nym-protocol` `client.rs`, `localhost_is_reached_at_once_where_the_backend_listens_on_ipv4_only`).
- **Color:** on Windows the console gets 24-bit color (Windows Terminal by `WT_SESSION`, the console of Windows 10 and later with virtual terminal processing, which the input library switches on). `NO_COLOR`, `FORCE_COLOR` and `COLORTERM` keep their meaning, and `TERM=dumb` is refused as elsewhere (D182).
- **Ending:** Ctrl+C (2), Ctrl+Break (3, the console's quit: ignored while another program has the console, as SIGQUIT is) and closing the window (1) leave through the same restoring exit path as a Unix signal, exit status 128 plus the number. tokio's handler holds the close event until the process ends, so the restore runs first. Windows sends the logoff and shutdown events to services only: an interactive console program is ended at logoff without one, so they are not listened for.
- **Modes:** keys come from console input records, which carry neither a bracketed paste nor a kitty key report, so neither is switched on (nor off at the end). The window title is set (D184). On Unix the bytes written are unchanged.
- **Shift:** a console record names the character Shift made (`<`), a kitty key report the key without it, so on Windows the Shift of a character that is not a letter is dropped. Without that, Alt+< on a US keyboard would read as the German Alt+> (D185).
- **Paste:** the burst detector (D139) is on. A guess, since how the console types a pasted CRLF is unknown: inside a paste an Enter followed at once by Ctrl+J or Ctrl+Enter is one line break, so the line breaks of a CRLF paste do not double if it arrives as two keys.
- **Clipboard:** `/copy` on this machine may use `clip.exe`, fed UTF-16 after a byte order mark, with the variables a Windows program needs to start (D27). Whether `clip.exe` keeps the byte order mark out of the clipboard is unknown.

Not seen working on Windows yet: Ctrl+C during a turn, Ctrl+Break, closing the window, `clip.exe`, the editor and the pager, and a pasted CRLF that arrives as two keys. The cross-platform logic around them is tested on Linux (the CRLF rule in `composer/burst.rs`, `a_crlf_typed_as_two_keys_inside_a_paste_is_one_line_break`; the bytes `clip.exe` is fed, through a stand-in of that name, `chat/clipboard_io.rs` `clip_exe_is_fed_utf16_after_a_byte_order_mark`).

## Why

Windows is a target of the release builds, and the parts that depend on its console are written now so the first run there starts from working code rather than none.
