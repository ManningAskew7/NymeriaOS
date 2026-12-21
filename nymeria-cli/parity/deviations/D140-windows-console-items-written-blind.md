# D140: Windows console items, written blind

- **Area:** Platform
- **Status:** implemented
- **State:** Milestone 6, lane PW. Never run: type-checked for `x86_64-pc-windows-gnu` only, with the pure parts tested on Linux. `nym-term` `caps.rs` (`Platform`, `TerminalInfo::detect_on`: color and paste bursts), `modes.rs` (`Modes::for_platform`), `nym-cli` `signals.rs` (the console control events), `chat/clipboard_io.rs` (`clip.exe`), `chat/mod.rs` and `demo.rs` (the modes per platform). Tests: `caps.rs` (`windows_consoles_get_24_bit_color_and_the_color_variables_still_rule`, `paste_bursts_are_on_where_no_paste_event_arrives_and_can_be_named`), `modes.rs` (`unix_writes_every_mode_and_windows_leaves_out_what_its_input_cannot_answer`), `signals.rs` (`console_events_exit_as_the_signals_they_stand_for`), `chat/clipboard_io.rs` (`clip_exe_reads_utf16_after_a_byte_order_mark`).

## Python client

prompt_toolkit's own Windows console support.

## Rust client

Written from the documentation and the libraries' source, never run on Windows:

- **Color:** on Windows the console gets 24-bit color (Windows Terminal by `WT_SESSION`, the console of Windows 10 and later with virtual terminal processing, which the input library switches on). `NO_COLOR`, `FORCE_COLOR`, `TERM=dumb` and `COLORTERM` keep their meaning.
- **Ending:** Ctrl+C (2), Ctrl+Break (3, the console's quit: ignored while another program has the console, as SIGQUIT is), closing the window and logging off (1), and shutdown (15) leave through the same restoring exit path as a Unix signal, exit status 128 plus the number. tokio's handler holds the close, logoff and shutdown events until the process ends, so the restore runs first.
- **Modes:** keys come from console input records, which carry neither a bracketed paste nor a kitty key report, so neither is switched on (nor off at the end); the title push stays. On Unix the bytes written are unchanged.
- **Paste:** the burst detector (D139) is on.
- **Clipboard:** `/copy` on this machine may use `clip.exe`, fed UTF-16 after a byte order mark (D27).

"Never run" covers all of the above and the console module of `io.rs`: none has been seen working on Windows; the cross-platform logic around them is tested on Linux.

## Why

Windows is a target of the release builds, and the parts that depend on its console are written now so the first run there starts from working code rather than none.
