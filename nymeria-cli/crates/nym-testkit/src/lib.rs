//! Test harnesses for the terminal client.
//!
//! [`emu::Emu`] is a headless terminal emulator with scrollback that reflows
//! on resize. Engine tests feed it the exact bytes the client would write and
//! assert on what a user would see, scroll back to, and copy.
//! [`pty::PtySession`] runs the real binary on a pseudo terminal and mirrors
//! its output into such an emulator. [`backend::MockBackend`] answers the
//! client's requests; [`payloads`] builds what it sends for the feed, a
//! thread's status and history, and a turn's attach stream. [`corpus`] reads
//! the recorded turns, catalogs and forms every client is held to.
//! [`script::executable`] writes a stand-in for a program the client starts.

pub mod backend;
pub mod corpus;
pub mod emu;
pub mod payloads;
pub mod pty;
#[cfg(unix)]
pub mod script;
