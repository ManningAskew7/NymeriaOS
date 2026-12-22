# D128: a script segment's line is cleaned, and its command dies with its process group on every way out

- **Area:** Status bar
- **Status:** implemented
- **State:** Milestone 5, lane C. `nym-core` `script.rs` (`Snapshot`, `segment_text`), `nym-cli` `chat/script_io.rs` (the runner), `chat/screen.rs` (`script_snapshot`, the lines the bars read; its thread id and `busy` since milestone 5, lane B, test `the_script_snapshot_names_the_thread_to_be_created_and_a_watched_turn_as_busy`), `chat/mod.rs` (the loop's part), `chat/model/appearance.rs` (`/statusbar set` takes the segment), `nym-render` `status/layout.rs` (`script_commands`), `status.rs` (the segment drawn). Tests: `script.rs` (`s2_the_segment_is_the_first_line_that_is_not_blank`, `s2_control_and_escape_sequences_are_removed_before_the_cut`), `chat/script_io.rs` (each run, the timeout, a failure, the loop never held, the runner's end, a panic on either thread), `nym-render/tests/status_layout.rs` (`every_script_command_of_the_three_bars_runs_once_in_first_seen_order`, `a_script_segment_shows_its_commands_last_line_cleaned_and_nothing_before_one`), `chat/model/tests/look_and_inspect.rs` (`a_typed_script_segment_is_saved_with_the_whole_rest_as_its_command`), `tests/script_pty.rs` (typed, pushed, hung, every way out, and the summary line), `nym-core/tests/settled.rs` (`a_turn_keeps_what_the_script_segments_showed_when_it_ended`).

## Python client

- `script_segments.py`: the command runs through the shell with a JSON snapshot on standard input; the first line of what it printed (16 KiB read at most), stripped and cut to 200 characters, is the segment, escape sequences and control characters included. A run is killed after 4 seconds; runs repeat every 5.
- On POSIX the command has a session of its own and its group is killed on a timeout and when the runner's task is cancelled (a normal exit cancels it). `SIGTERM` and `SIGHUP` end the client at once (it installs no handler for them), leaving the command and what it started running.
- Windows: a command of several lines runs from a temporary batch file (`windows_shell.prepare_cmd_launch`).
- The snapshot is `json.dumps` with non-ASCII escaped; a new thread's id is the one it will be created under.

## Rust client

- The first line is taken where Python takes it (the breaks of `str.splitlines`, vertical tab, form feed, the separators `0x1c` to `0x1e`, NEL and the Unicode line and paragraph separators included) and stripped; then it is cleaned as server text is (`text::sanitize`: escape sequences removed whole, other control characters dropped, a tab read as a space) and only then cut to 200 characters, so no escape sequence reaches the bar and none counts toward the 200. The bar cleans it again when drawing.
- The command runs in a process group of its own (`process_group(0)`) and the whole group is killed with `SIGKILL` on a timeout, when the session ends however it ends (quit, Ctrl+D, a handled signal), and by a panic on any thread. A command that ended by itself is never signalled afterwards, so what it left in the background stays, as in Python.
- Windows (type-checked only, never run): a one-line command runs through `cmd /C` with no window, and one of several lines shows nothing; a timeout or the session's end kills the command alone, and a panic kills nothing.
- The snapshot has Python's keys, order and separators, and a new thread's id is the one it will be created under, as in Python; non-ASCII text is written as UTF-8. `busy` is true while any turn is drawn, one this client did not start included (D06); Python's is its own turn's only.
- In the end-of-turn summary line a `script:` segment shows the line on hand when the turn ended, as in Python. It is kept with the turn (`nym-core` `state/mod.rs` `Session::set_scripts`, `TurnSummary::scripts`), so a replay prints what was shown then, and the command is never run again for it.

## Why

The segment is drawn inside the footer this client redraws: an escape sequence from a script would move the cursor or recolor rows the engine owns, so it gets the cleaning server text gets. A status command must never outlive the client that started it, whatever ended that client.
