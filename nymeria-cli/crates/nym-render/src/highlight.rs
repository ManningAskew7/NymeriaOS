//! Syntax highlighting behind a trait, so the renderer itself never loads
//! anything.
//!
//! The syntax set is loaded lazily, on the runtime's blocking pool, the first
//! time a code block names a language (`MarkdownStream::wants_highlighter`).
//! Until it is ready, the lines of such a block wait in the live tail instead
//! of being committed, so a reply streamed live and the same reply replayed
//! later are highlighted the same.

use nym_core::row::Span;

/// Source of line highlighters for code blocks.
pub trait Highlighter {
    /// True once syntax definitions are available. A highlighter that never
    /// becomes ready holds back every code block that names a language, so
    /// an implementation whose load failed must report ready and highlight
    /// nothing (as [`PlainCode`] does).
    fn ready(&self) -> bool;

    /// A highlighter for one code block in `lang` (the first word of the
    /// fence's info string), or `None` when the language is unknown and the
    /// block is shown unhighlighted. Only called once `ready()` is true.
    fn start(&self, lang: &str) -> Option<Box<dyn LineHighlighter>>;
}

/// Highlights the lines of one code block, in order, carrying parser state
/// from line to line.
pub trait LineHighlighter {
    /// The styled spans of `line` (given without its line feed). The span
    /// texts joined must equal `line`.
    fn line(&mut self, line: &str) -> Vec<Span>;
}

/// No highlighting: always ready, every block unhighlighted.
#[derive(Clone, Copy, Debug, Default)]
pub struct PlainCode;

impl Highlighter for PlainCode {
    fn ready(&self) -> bool {
        true
    }

    fn start(&self, _lang: &str) -> Option<Box<dyn LineHighlighter>> {
        None
    }
}

#[cfg(feature = "syntect")]
pub use syntect_backend::{SyntectHighlighter, load_syntaxes};

#[cfg(feature = "syntect")]
mod syntect_backend {
    use std::panic::UnwindSafe;
    use std::sync::OnceLock;

    use nym_core::row::{Attrs, Color, Span, Style};
    use syntect::easy::HighlightLines;
    use syntect::highlighting::{FontStyle, Theme};
    use syntect::parsing::SyntaxSet;
    use two_face::theme::EmbeddedThemeName;

    use super::{Highlighter, LineHighlighter};

    pub(super) struct Assets {
        syntaxes: SyntaxSet,
        theme: Theme,
    }

    /// The outcome of the load: the assets, or `None` when it failed.
    /// Loaded once per process and never freed, which is what lets a line
    /// highlighter borrow it for `'static` and live in the stream's cache.
    pub(super) type Slot = OnceLock<Option<Assets>>;

    static ASSETS: Slot = OnceLock::new();

    /// Loads the syntax definitions (syntect's set plus bat's extras via
    /// `two-face`) and the Nord theme, today's code theme. Blocking and
    /// CPU-bound (decompression and deserialization, no file I/O): run it on
    /// a blocking pool. Calling it again is cheap.
    pub fn load_syntaxes() {
        load_into(&ASSETS, || Assets {
            syntaxes: two_face::syntax::extra_newlines(),
            theme: two_face::theme::extra()
                .get(EmbeddedThemeName::Nord)
                .clone(),
        });
    }

    /// Runs `load` once. A load that panics leaves the slot failed rather
    /// than empty, so the highlighter reports ready and highlights nothing
    /// instead of holding code blocks back for good. (A process panic hook
    /// that exits on any panic, as `nym-term` installs, ends the process
    /// before this matters.)
    pub(super) fn load_into(slot: &Slot, load: impl FnOnce() -> Assets + UnwindSafe) {
        slot.get_or_init(|| std::panic::catch_unwind(load).ok());
    }

    /// Whether the load has finished, successfully or not.
    pub(super) fn ready_in(slot: &Slot) -> bool {
        slot.get().is_some()
    }

    pub(super) fn start_in(slot: &'static Slot, lang: &str) -> Option<Box<dyn LineHighlighter>> {
        let assets = slot.get()?.as_ref()?;
        let syntax = assets.syntaxes.find_syntax_by_token(lang)?;
        Some(Box::new(SyntectLines {
            lines: HighlightLines::new(syntax, &assets.theme),
            syntaxes: &assets.syntaxes,
        }))
    }

    /// The syntect-backed highlighter: ready once [`load_syntaxes`] has run.
    #[derive(Clone, Copy, Debug, Default)]
    pub struct SyntectHighlighter;

    impl Highlighter for SyntectHighlighter {
        fn ready(&self) -> bool {
            ready_in(&ASSETS)
        }

        fn start(&self, lang: &str) -> Option<Box<dyn LineHighlighter>> {
            start_in(&ASSETS, lang)
        }
    }

    struct SyntectLines {
        lines: HighlightLines<'static>,
        syntaxes: &'static SyntaxSet,
    }

    impl LineHighlighter for SyntectLines {
        fn line(&mut self, line: &str) -> Vec<Span> {
            // The `newlines` syntax set expects each line with its line feed.
            let with_feed = format!("{line}\n");
            let Ok(regions) = self.lines.highlight_line(&with_feed, self.syntaxes) else {
                return vec![Span::plain(line)];
            };
            regions
                .into_iter()
                .filter_map(|(style, text)| {
                    let text = text.strip_suffix('\n').unwrap_or(text);
                    (!text.is_empty()).then(|| Span::styled(text, convert(style)))
                })
                .collect()
        }
    }

    /// Foreground and font style only: the background stays the terminal's,
    /// as today (`background_color="default"`).
    fn convert(style: syntect::highlighting::Style) -> Style {
        let fg = style.foreground;
        let mut attrs = Attrs::NONE;
        if style.font_style.contains(FontStyle::BOLD) {
            attrs = attrs | Attrs::BOLD;
        }
        if style.font_style.contains(FontStyle::ITALIC) {
            attrs = attrs | Attrs::ITALIC;
        }
        if style.font_style.contains(FontStyle::UNDERLINE) {
            attrs = attrs | Attrs::UNDERLINE;
        }
        Style::fg(Color::Rgb(fg.r, fg.g, fg.b)).attr(attrs)
    }
}

#[cfg(all(test, feature = "syntect"))]
mod tests {
    use std::sync::OnceLock;

    use super::syntect_backend::{Slot, load_into, ready_in, start_in};

    #[test]
    fn a_failed_load_is_ready_and_highlights_nothing() {
        // A load that panics must still end the wait: otherwise every block
        // that names a language would hold its stream unfinished forever.
        static FAILED: Slot = OnceLock::new();
        let outcome =
            std::panic::catch_unwind(|| load_into(&FAILED, || panic!("corrupt syntax dump")));
        assert!(outcome.is_ok(), "the load's panic escaped");
        assert!(ready_in(&FAILED));
        assert!(start_in(&FAILED, "rust").is_none());
    }
}
