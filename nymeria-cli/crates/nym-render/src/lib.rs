//! Transcript entries to rows. See `PLAN` sections 4.4 and 4.5.
//!
//! Everything here is pure: rows are a function of the source, the width,
//! the [`Theme`], the [`RenderCaps`] and (for code) a [`Highlighter`].

mod command_output;
pub mod composer;
pub mod footer;
pub mod form_panel;
pub mod highlight;
pub mod markdown;
pub mod overview;
mod plain;
pub mod queued_panel;
pub mod slash_panel;
pub mod status;
pub mod theme;
pub mod transcript;
pub mod welcome;

pub use composer::{ComposerRows, PromptState, composer_rows, composer_text_width};
pub use footer::{
    FooterCtx, FooterParts, LiveRegion, composer_max_rows, footer_rows, live_region, panel_room,
};
pub use form_panel::{
    FormBody, FormFilter, FormList, FormOptionView, FormText, FormView, form_panel_rows,
};
#[cfg(feature = "syntect")]
pub use highlight::SyntectHighlighter;
pub use highlight::{Highlighter, LineHighlighter, PlainCode};
pub use markdown::{MarkdownStream, RenderCtx};
pub use overview::OverviewSections;
pub use queued_panel::{queued_panel_height, queued_panel_rows};
pub use slash_panel::{
    Ghost, MarkerKind, SlashPanelView, SlashRow, marker_word, slash_panel_rows, usage_hint_ghost,
};
pub use status::{
    BarCtx, LayoutChange, StatusBarLayout, StatusInput, cli_config_command, cli_config_save_failed,
    status_bar, turn_summary,
};
pub use theme::{RenderCaps, Theme};
pub use transcript::{Frame, TranscriptCtx, TranscriptOptions, TranscriptView, render_transcript};
pub use welcome::{WelcomeInfo, welcome_panel};
