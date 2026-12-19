//! Pure building blocks shared by every crate of the terminal client.
//!
//! Nothing in this crate performs I/O. `text` owns the one width function the
//! whole client uses, `row` owns the styled row type that `nym-render`
//! produces and `nym-term` writes.

pub mod composer;
pub mod row;
pub mod text;
