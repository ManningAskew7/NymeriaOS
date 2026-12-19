//! Transcript entries to rows. See `PLAN` sections 4.4 and 4.5.
//!
//! Everything here is pure: rows are a function of the source, the width,
//! the [`Theme`], the [`RenderCaps`] and (for code) a [`Highlighter`].

pub mod highlight;
pub mod markdown;
pub mod theme;

#[cfg(feature = "syntect")]
pub use highlight::SyntectHighlighter;
pub use highlight::{Highlighter, LineHighlighter, PlainCode};
pub use markdown::{MarkdownStream, RenderCtx};
pub use theme::{RenderCaps, Theme};
