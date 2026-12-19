//! Transcript entries to rows. See `PLAN` sections 4.4 and 4.5.
//!
//! Everything here is pure: rows are a function of the source, the width,
//! the [`Theme`], the [`RenderCaps`] and (for code) a [`Highlighter`].

pub mod highlight;
pub mod markdown;
pub mod overview;
mod plain;
pub mod status;
pub mod theme;
pub mod transcript;
pub mod welcome;

#[cfg(feature = "syntect")]
pub use highlight::SyntectHighlighter;
pub use highlight::{Highlighter, LineHighlighter, PlainCode};
pub use markdown::{MarkdownStream, RenderCtx};
pub use overview::OverviewSections;
pub use status::{BarCtx, StatusInput, status_bar, turn_summary};
pub use theme::{RenderCaps, Theme};
pub use transcript::{Frame, TranscriptCtx, TranscriptOptions, TranscriptView, render_transcript};
pub use welcome::{WelcomeInfo, welcome_panel};
