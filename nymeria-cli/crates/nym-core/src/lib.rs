//! Pure building blocks shared by every crate of the terminal client.
//!
//! Nothing in this crate performs I/O. `text` owns the one width function the
//! whole client uses, `row` owns the styled row type that `nym-render`
//! produces and `nym-term` writes.
//!
//! The state core: `event` parses one stream payload, `turn` applies the
//! turn protocol to a request's stream, `state` reduces events into a
//! session and its transcript, `history` builds the same transcript from a
//! thread's stored history, `oneshot` maps events to `--format json` lines,
//! and `projection` is the conformance corpus contract. `watch` decides
//! what becomes of a turn this client did not start, `anchor` finds where
//! it begins in a loaded history, and `prompt` words the prompts a turn
//! waits on and their answers. `script` is the pure half of the status
//! bar's script segments.
//!
//! The input side: `composer` is the editor under the transcript, `attach`
//! reads the `@file` tokens of a message, `command` knows the slash
//! commands and where a typed line goes, `form` is an open form's state,
//! `hints` reads what a command's result changed, and `steering` decides
//! what becomes of a message typed during a turn. `pyjson` writes JSON as
//! Python does and `pytext` has Python's rules for text and truth.

pub mod anchor;
pub mod attach;
pub mod command;
pub mod composer;
pub mod event;
pub mod form;
pub mod hints;
pub mod history;
pub mod oneshot;
pub mod projection;
pub mod prompt;
pub mod pyjson;
pub mod pytext;
pub mod row;
pub mod script;
pub mod state;
pub mod steering;
pub mod text;
pub mod turn;
pub mod watch;
