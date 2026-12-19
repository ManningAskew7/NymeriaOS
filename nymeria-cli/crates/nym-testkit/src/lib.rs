//! Test harnesses for the terminal client.
//!
//! [`emu::Emu`] is a headless terminal emulator with scrollback that reflows
//! on resize. Engine tests feed it the exact bytes the client would write and
//! assert on what a user would see, scroll back to, and copy.
//! [`pty::PtySession`] runs the real binary on a pseudo terminal and mirrors
//! its output into such an emulator.

pub mod backend;
pub mod emu;
pub mod pty;
