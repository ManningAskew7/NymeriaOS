//! The Nymeria terminal client.
//!
//! Milestone 2: the interactive chat session, `nym list` and the one-shot
//! `nym -m`. `nym demo` is still the scripted engine session of milestone
//! 0.

use std::process::ExitCode;

mod app;
mod args;
mod attach_io;
mod catalog_cache;
mod chat;
mod config;
mod connect;
mod demo;
mod export;
mod export_mode;
mod files;
mod list;
mod local_signin;
mod login;
mod look;
mod nearby;
mod oneshot;
mod pump;
mod signals;
mod stdio;
#[cfg(test)]
mod test_dir;
mod threads;
mod turn_io;
mod utc;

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
