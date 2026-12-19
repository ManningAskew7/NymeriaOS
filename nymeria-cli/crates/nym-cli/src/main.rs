//! The Nymeria terminal client.
//!
//! Milestone 0: the binary only carries the engine demo, a scripted session
//! that exercises the real event loop, writer and terminal engine without a
//! backend. The real client starts in milestone 1.

use std::io::Write as _;
use std::process::ExitCode;

mod demo;

const VERSION: &str = env!("CARGO_PKG_VERSION");

fn main() -> ExitCode {
    let arguments: Vec<String> = std::env::args().skip(1).collect();
    let (text, code) = match arguments.first().map(String::as_str) {
        Some("--version" | "-V") => (format!("nym {VERSION}\n"), ExitCode::SUCCESS),
        Some("demo") => return demo::run(),
        _ => (
            "usage: nym --version | nym demo\n".to_string(),
            ExitCode::from(2),
        ),
    };
    let _ = std::io::stdout().write_all(text.as_bytes());
    code
}
