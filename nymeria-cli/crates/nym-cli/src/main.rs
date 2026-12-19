//! The Nymeria terminal client.
//!
//! Milestone 1: `nym list`, the one-shot `nym -m`, and the read-only view
//! of a thread. `nym demo` is still the scripted engine session of
//! milestone 0.

use std::process::ExitCode;

mod app;
mod args;
mod config;
mod connect;
mod demo;
mod list;
mod local_signin;
mod look;
mod oneshot;
mod pump;
mod signals;
mod stdio;
mod threads;
mod viewer;

fn main() -> ExitCode {
    let arguments = match args::Args::from_command_line() {
        Ok(arguments) => arguments,
        Err(error) => {
            // Help and version go to stdout and succeed; a usage error goes
            // to stderr with exit code 2. The parser renders both.
            let _ = error.print();
            return ExitCode::from(u8::try_from(error.exit_code()).unwrap_or(2));
        }
    };
    match arguments.command {
        Some(args::Command::Demo) => demo::run(),
        _ => app::run(&arguments),
    }
}
