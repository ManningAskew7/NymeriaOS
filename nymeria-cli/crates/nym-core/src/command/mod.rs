//! Slash commands without I/O: the catalog the backend serves, how a typed
//! line is routed, what the slash panel lists, and which lines may carry a
//! secret.
//!
//! - [`Catalog`]: `GET /commands` read leniently, with the lookups of a
//!   typed command word. [`Catalog::default`] is "no catalog yet".
//! - [`route`]: stop, a command this client owns, a chat-stream command, a
//!   chat message, or a line forwarded exactly as typed.
//! - [`SlashPanel`]: the rows under the draft, the selection, Tab, Enter and
//!   Escape; [`usage_hint`] is the ghost text after an exact spelling.
//! - [`may_carry_secret`]: the history rule.
//! - [`OWNED`]: the commands this client runs itself; [`split_words`]
//!   reads their arguments.
//!
//! Catalog text is server text: it is cleaned once, when the catalog is
//! built (control sequences removed, line breaks made spaces). A renderer
//! still cuts it to the width it has.

mod catalog;
mod entities;
mod owned;
mod panel;
mod route;
mod secret;
mod words;

pub use catalog::{
    Catalog, Command, ExecutionKind, ListedAlias, MAX_CATALOG_ENTRIES, OnEnter, Row, Tier,
};
pub use owned::{OWNED, Owned, OwnedCommand, OwnedSubcommand};
pub use panel::{Enter, MAX_ROWS, PanelView, SlashPanel, usage_hint, window_start};
pub use route::{Route, route};
pub use secret::may_carry_secret;
pub use words::split_words;
