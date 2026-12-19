//! The terminal engine of the Nymeria terminal client.
//!
//! The client renders into the terminal's own scrollback: finished rows are
//! printed once and from then on belong to the terminal, while a small "live
//! region" at the bottom (streaming tail, status bar, composer, panels) is
//! repainted in place. There is no alternate screen and no mouse capture, so
//! the terminal's scrolling, selection, search and copy keep working.
//!
//! [`engine::Engine`] turns "commit these rows, show these live rows" into the
//! bytes for one frame. It is pure (no I/O), so every byte it emits can be fed
//! to an emulator in tests. [`caps::TerminalInfo`] holds the per-terminal
//! decisions, built once from the environment.

pub mod caps;
pub mod encode;
pub mod engine;
pub mod io;
pub mod modes;
