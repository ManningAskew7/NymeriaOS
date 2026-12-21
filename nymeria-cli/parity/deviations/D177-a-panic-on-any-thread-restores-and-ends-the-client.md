# D177: a panic on any thread restores the terminal and ends the client with 101

- **Area:** Lifecycle
- **Status:** implemented
- **State:** Milestone 0. `nym-term` `io.rs` (`install_panic_hook`: the terminal is restored, the report printed, then `std::process::exit(101)`). Tests: `nym-cli/tests/demo_pty.rs` (`a_panic_restores_the_terminal_before_the_report_is_printed`, `a_panic_on_a_worker_thread_ends_the_client_with_the_terminal_restored`).

## Python client

- An uncaught exception in the main flow unwinds through prompt_toolkit's cleanup and the client's, then Python prints the traceback and exits 1.
- An exception in a background task reaches the event loop's handler (`_loop_exception_handler`, `repl_runtime.py` lines 2705 to 2721), which hands it to prompt_toolkit: the traceback is printed over the transcript, the client waits for Enter ("Press ENTER to continue..."), and the session goes on.

## Rust client

A panic, on the session's thread or any other, restores the terminal first (raw mode off, every mode it turned on undone), then prints the panic report on standard error and ends the client with status 101, the Rust convention for a panic.

## Why

A panic means the client's own state can no longer be trusted (a lock poisoned, an invariant broken): going on risks a wrong screen or a message sent twice. Ending at once with the terminal usable, and a status that says what happened, is the safe outcome; the resume hint is lost, but the thread is on the server.
