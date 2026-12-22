# D198: a signal always ends the process

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 7, close-out lane D. `nym-cli` `signals.rs` (`Guarded`, `guard`, `PATIENCE`), `chat/mod.rs` and `demo.rs` (`run`), `chat/script_io.rs` (`kill_live`), `chat/handoff.rs` (`remove_live`); `nym-term` `io.rs` (`handed_out`, `restore_or_give_up`). Tests: `signals.rs` (`a_signal_the_session_does_not_act_on_ends_the_process_after_the_patience`, `a_signal_that_was_not_for_the_session_ends_nothing_and_the_next_one_counts`), `tests/signals_pty.rs`, `tests/script_pty.rs` (`a_stuck_session_ended_by_a_signal_leaves_no_command_running`).

## Python client

Installs no handler for SIGTERM, SIGHUP or SIGQUIT: the default action ends the process at once, wherever it is, and leaves the terminal as it was (raw mode, the title). An interrupt is an exception raised in the main thread, which a call that does not return never raises.

## Rust client

SIGTERM, SIGHUP, SIGINT and SIGQUIT (on Windows Ctrl+C, Ctrl+Break and a closed window: D140) end the session by its own way out, with the terminal put back, its last lines printed and 128 plus the signal as the exit status (D16). The handlers alone would make a session whose main thread is stuck deaf to them, since the default action is gone. That can happen: a terminal closed as a key arrives can hold the terminal library in one call for good, a file on a dead network mount never answers, and the last lines on the way out wait for a terminal that has stopped taking output.

So the signals are heard on a thread of their own, which hands each one to the session and ends the process itself when it still runs 5 seconds later (the longest way out, with a pager that will not end, takes 2):

- the terminal's modes and title are put back as well as can be, for at most 2 seconds, so a terminal that takes nothing does not hold up the end;
- the status scripts still running are killed (D128) and the temporary files of the editor and the pager removed;
- the exit status is the signal's, and nothing is printed: no `Resume with` line, since what the session knew cannot be asked.

While an editor or a pager has the terminal, SIGINT and SIGQUIT are that program's and end nothing, then or later, and a stuck session that another signal ends leaves the terminal to that program: nothing is written to it.

The thread sleeps until a signal comes, so an idle session is not woken for it. `list`, `-m` and `--export` change no terminal mode and keep their own rules (D62, D194). There `list` and `-m` are still held up by a reader that has stopped reading their output: a signal ends them once it reads on or goes.

## Why

`kill` and closing the terminal have to work above all when the client does not. Without this the only way to end such a session was SIGKILL, which leaves the shell in raw mode, and a closed terminal left a process that used a whole processor until then.
