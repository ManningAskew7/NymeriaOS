//! Theme slots and terminal capabilities that rendering depends on.
//!
//! Rendering is a pure function of (source, width, theme, capabilities), so
//! both live here as plain values the caller builds once and passes in.

use nym_core::row::Color;

/// The theme slots rendering reads, named as in the Python client's
/// `theme.py` (inventory section 7.1) so the full 23-slot theme can grow
/// around them without renaming. Defaults are today's colors.
///
/// Beyond markdown, the transcript and status bars reuse the first six
/// slots as the Python client does: `diagnostic` for tool details, notices
/// and the turn summary line, `thinking` for reasoning, `artifact` for
/// artifact labels and turn markers, `separator` between status segments.
/// The slash and form panels use the status slots as the Python client's
/// `slash-panel` and `form-panel` styles do (`repl_runtime.py`
/// `_repl_prompt_style_dict`), plus two of their own for the tags that say
/// a command opens a form or needs arguments. Slots the Python client
/// accepts but draws nothing with (`status_bg`, `input_bg`,
/// `code_block_border`) are left out.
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
    /// Status bar text, panel rows.
    pub status_fg: Color,
    /// Status bar activity label, reasoning label and plain notices; panel
    /// command names, the form title, the active tab and a form step's
    /// prompt.
    pub status_accent: Color,
    /// The status bar spinner.
    pub spinner: Color,
    /// The `›` that opens the user echo.
    pub prompt: Color,
    /// Status bar warnings and context use from 80 percent.
    pub prompt_busy: Color,
    /// The prompt glyph after a refused submit.
    pub prompt_error: Color,
    /// The text of the user echo.
    pub user_text: Color,
    /// The line naming where a dispatched turn ran.
    pub assistant_header: Color,
    /// Tool names.
    pub tool: Color,
    /// The tool row marker.
    pub tool_icon: Color,
    /// Errors: the error step, a failed tool, status bar errors, context use
    /// from 95 percent, a command's error glyph and line.
    pub error: Color,
    /// A command's success glyph.
    pub success: Color,
    /// A command's warning glyph and line.
    pub warning: Color,
    /// The tag of a slash panel row whose command opens a form.
    pub tag_form: Color,
    /// The tag of a slash panel row whose command needs arguments typed.
    pub tag_args: Color,
    /// The rules around the user echo and the composer; the background of
    /// a panel's selected row and active tab.
    pub input_border: Color,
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
            status_fg: hex(0xE8_EA_ED),
            status_accent: hex(0xBB_DD_FB),
            spinner: hex(0xD8_C8_FF),
            prompt: hex(0xBB_DD_FB),
            prompt_busy: hex(0xF7_C8_E0),
            prompt_error: hex(0xFC_A5_A5),
            user_text: hex(0xE8_EA_ED),
            assistant_header: hex(0xBB_DD_FB),
            tool: hex(0xD8_C8_FF),
            tool_icon: hex(0xFF_FF_FF),
            error: hex(0xFC_A5_A5),
            success: hex(0xA9_DC_B4),
            warning: hex(0xF5_D0_8C),
            tag_form: hex(0xC4_B5_FD),
            tag_args: hex(0xFD_BA_74),
            input_border: hex(0x3A_42_51),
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
