//! Theme slots and terminal capabilities that rendering depends on.
//!
//! Rendering is a pure function of (source, width, theme, capabilities), so
//! both live here as plain values the caller builds once and passes in.

use nym_core::row::Color;

/// The theme slots markdown rendering reads, named as in the Python client's
/// `theme.py` (inventory section 7.1) so the full 23-slot theme can grow
/// around them without renaming. Defaults are today's colors.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Theme {
    /// Headings (h1 to h3 add bold) and table header cells.
    pub heading: Color,
    /// Rules, list bullets and numbers, the table rule, the code label.
    pub separator: Color,
    /// Inline code spans.
    pub code_inline: Color,
    /// Code blocks that are not highlighted (no language, or unknown).
    pub diagnostic: Color,
    /// Block quotes (text and the quote bar).
    pub thinking: Color,
    /// Links and the URL shown after a link.
    pub artifact: Color,
}

impl Default for Theme {
    fn default() -> Self {
        Self {
            heading: hex(0xFF_FF_FF),
            separator: hex(0x6B_72_80),
            code_inline: hex(0xE7_D6_FF),
            diagnostic: hex(0xAA_B4_C3),
            thinking: hex(0xAF_CB_FF),
            artifact: hex(0x9C_CF_FB),
        }
    }
}

const fn hex(rgb: u32) -> Color {
    Color::Rgb((rgb >> 16) as u8, (rgb >> 8) as u8, rgb as u8)
}

/// What the terminal can show, decided once from the environment by the
/// terminal engine.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RenderCaps {
    /// Unicode glyphs (`•`, `─`, `▌`); ASCII stand-ins when false.
    pub unicode: bool,
    /// OSC 8 hyperlinks. When false, or for a target that is not `http`,
    /// `https` or `mailto`, a link shows its URL as text after the link text.
    pub hyperlinks: bool,
}

impl Default for RenderCaps {
    fn default() -> Self {
        Self {
            unicode: true,
            hyperlinks: false,
        }
    }
}

/// Glyphs that differ between Unicode and ASCII terminals.
pub(crate) struct Glyphs {
    pub bullet: &'static str,
    pub rule: char,
    pub quote: &'static str,
}

impl RenderCaps {
    pub(crate) const fn glyphs(self) -> Glyphs {
        if self.unicode {
            Glyphs {
                bullet: "•",
                rule: '─',
                quote: "▌",
            }
        } else {
            Glyphs {
                bullet: "-",
                rule: '-',
                quote: "|",
            }
        }
    }
}
