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

/// The slots `/theme set` takes, with their default colors: the Python
/// client's `SUPPORTED_THEME_SLOTS` and `DEFAULT_THEME_VALUES`, in its
/// order, so `cli.json` overrides mean the same in both clients. Three are
/// accepted and drawn by neither client (`status_bg`, `code_block_border`,
/// `input_bg`); `tag_form` and `tag_args` are this client's alone and not
/// settable, since the Python client drops unknown slots when it saves.
pub const THEME_SLOTS: [(&str, &str); 23] = [
    ("status_fg", "#E8EAED"),
    ("status_bg", "#121620"),
    ("status_accent", "#BBDDFB"),
    ("spinner", "#D8C8FF"),
    ("prompt", "#BBDDFB"),
    ("prompt_busy", "#F7C8E0"),
    ("prompt_error", "#FCA5A5"),
    ("user_text", "#E8EAED"),
    ("assistant_header", "#BBDDFB"),
    ("separator", "#6B7280"),
    ("thinking", "#AFCBFF"),
    ("tool", "#D8C8FF"),
    ("tool_icon", "#FFFFFF"),
    ("error", "#FCA5A5"),
    ("success", "#A9DCB4"),
    ("warning", "#F5D08C"),
    ("artifact", "#9CCFFB"),
    ("diagnostic", "#AAB4C3"),
    ("code_inline", "#E7D6FF"),
    ("heading", "#FFFFFF"),
    ("code_block_border", "#3A4251"),
    ("input_border", "#3A4251"),
    ("input_bg", "#151A24"),
];

/// The tool-row icon when `cli.json` sets none (`DEFAULT_TOOL_ICON`).
pub const DEFAULT_TOOL_ICON: &str = "❖";
/// Glyphs `/toolicon` suggests, as the Python client lists them.
pub const TOOL_ICON_SUGGESTIONS: [&str; 5] = ["❖", "❈", "✦", "⊛", "✣"];

impl Theme {
    /// The default theme with `overrides` (slot name to `#RRGGBB`) applied.
    /// Entries that do not name a slot or a color are skipped, as the
    /// Python client skips them when it loads the file.
    #[must_use]
    pub fn with_overrides<'a>(overrides: impl IntoIterator<Item = (&'a str, &'a str)>) -> Self {
        let mut theme = Self::default();
        for (slot, color) in overrides {
            let (Ok(slot), Ok(color)) = (theme_slot(slot), hex_color(color)) else {
                continue;
            };
            if let (Some(field), Some(rgb)) = (theme.slot_mut(slot), parse_rgb(&color)) {
                *field = rgb;
            }
        }
        theme
    }

    /// The field a slot colors; `None` for the slots nothing draws.
    fn slot_mut(&mut self, slot: &str) -> Option<&mut Color> {
        Some(match slot {
            "status_fg" => &mut self.status_fg,
            "status_accent" => &mut self.status_accent,
            "spinner" => &mut self.spinner,
            "prompt" => &mut self.prompt,
            "prompt_busy" => &mut self.prompt_busy,
            "prompt_error" => &mut self.prompt_error,
            "user_text" => &mut self.user_text,
            "assistant_header" => &mut self.assistant_header,
            "separator" => &mut self.separator,
            "thinking" => &mut self.thinking,
            "tool" => &mut self.tool,
            "tool_icon" => &mut self.tool_icon,
            "error" => &mut self.error,
            "success" => &mut self.success,
            "warning" => &mut self.warning,
            "artifact" => &mut self.artifact,
            "diagnostic" => &mut self.diagnostic,
            "code_inline" => &mut self.code_inline,
            "heading" => &mut self.heading,
            "input_border" => &mut self.input_border,
            _ => return None,
        })
    }
}

/// The default color of a slot `theme_slot` accepted.
#[must_use]
pub fn default_color(slot: &str) -> &'static str {
    THEME_SLOTS
        .iter()
        .find(|(name, _)| *name == slot)
        .map_or("", |(_, color)| color)
}

/// A slot name as typed, in any case and with space around it, as the
/// Python client's `normalize_theme_slot` reads it.
///
/// # Errors
/// An unknown slot, with the Python client's message.
pub fn theme_slot(raw: &str) -> Result<&'static str, String> {
    let name = crate::status::py_strip(raw).to_lowercase();
    THEME_SLOTS
        .iter()
        .find(|(slot, _)| *slot == name)
        .map(|(slot, _)| *slot)
        .ok_or_else(|| {
            let names: Vec<&str> = THEME_SLOTS.iter().map(|(slot, _)| *slot).collect();
            format!(
                "Unknown theme slot: {raw}. Supported slots: {}",
                names.join(", ")
            )
        })
}

/// A `#RRGGBB` color as typed, upper-cased, as the Python client's
/// `normalize_hex_color` reads it.
///
/// # Errors
/// Anything else, with the Python client's message.
pub fn hex_color(raw: &str) -> Result<String, String> {
    let text = crate::status::py_strip(raw);
    let digits = text.strip_prefix('#').unwrap_or_default();
    if digits.len() == 6 && digits.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        Ok(text.to_ascii_uppercase())
    } else {
        Err(format!("Invalid color {}. Use #RRGGBB.", py_repr(raw)))
    }
}

fn parse_rgb(color: &str) -> Option<Color> {
    let rgb = u32::from_str_radix(color.strip_prefix('#')?, 16).ok()?;
    Some(hex(rgb))
}

/// A tool-row icon as typed: one character, one cell wide, as the Python
/// client's `normalize_tool_icon` reads it. A control or invisible
/// character, which Python counts as no cell wide, is refused too (the
/// width table here counts a control character as one).
///
/// # Errors
/// A blank or any other text, with the Python client's messages.
pub fn tool_icon(raw: &str) -> Result<String, String> {
    let text = crate::status::py_strip(raw);
    if text.is_empty() {
        return Err("Tool icon cannot be empty.".to_owned());
    }
    let mut chars = text.chars();
    let single = chars
        .next()
        .filter(|glyph| chars.next().is_none() && !nym_core::text::is_unsafe_char(*glyph));
    if single.is_some() && nym_core::text::width(text) == 1 {
        Ok(text.to_owned())
    } else {
        Err(format!(
            "Invalid tool icon {}. Use a single one-cell glyph, e.g. {}.",
            py_repr(raw),
            TOOL_ICON_SUGGESTIONS.join(" ")
        ))
    }
}

/// Python's `repr()` of a string, for the messages that quote what was
/// typed: single quotes unless the text has one and no double quote,
/// backslashes and that quote escaped, control characters as escapes.
fn py_repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::from(quote);
    for character in text.chars() {
        match character {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            _ if character == quote => {
                out.push('\\');
                out.push(character);
            }
            _ if character.is_control() => {
                out.push_str(&format!("\\x{:02x}", u32::from(character)));
            }
            _ => out.push(character),
        }
    }
    out.push(quote);
    out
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
    /// Colors show. When false, what only a color would mark is marked with
    /// a character too.
    pub color: bool,
}

impl Default for RenderCaps {
    fn default() -> Self {
        Self {
            unicode: true,
            hyperlinks: false,
            color: true,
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_drawn_slot_defaults_to_the_python_clients_color() {
        let theme = Theme::default();
        let mut probe = theme.clone();
        let mut drawn = 0;
        for (slot, color) in THEME_SLOTS {
            if let Some(field) = probe.slot_mut(slot) {
                assert_eq!(Some(*field), parse_rgb(color), "{slot}");
                drawn += 1;
            }
        }
        assert_eq!(drawn, 20, "all but status_bg, code_block_border, input_bg");
        assert_eq!(Theme::with_overrides([]), theme);
    }

    #[test]
    fn overrides_color_their_slot_and_bad_entries_are_skipped() {
        let theme = Theme::with_overrides([
            ("prompt", "#ff0000"),
            ("  TOOL ", "#00FF00"),
            ("accent", "#0000FF"),
            ("error", "red"),
            ("status_bg", "#010203"),
        ]);
        assert_eq!(theme.prompt, Color::Rgb(255, 0, 0));
        assert_eq!(theme.tool, Color::Rgb(0, 255, 0));
        let expected = Theme {
            prompt: Color::Rgb(255, 0, 0),
            tool: Color::Rgb(0, 255, 0),
            ..Theme::default()
        };
        assert_eq!(theme, expected, "nothing else changed");
    }

    #[test]
    fn slots_and_colors_read_as_the_python_client_reads_them() {
        assert_eq!(theme_slot(" Prompt_Busy "), Ok("prompt_busy"));
        let unknown = theme_slot("accent").unwrap_err();
        assert!(
            unknown
                .starts_with("Unknown theme slot: accent. Supported slots: status_fg, status_bg,"),
            "{unknown}"
        );
        assert!(unknown.ends_with("input_border, input_bg"), "{unknown}");
        assert_eq!(hex_color(" #a1B2c3 "), Ok("#A1B2C3".to_owned()));
        for bad in ["#fff", "a1b2c3", "#a1b2c3d", "#g1b2c3", "", "#ａ1b2c3"] {
            assert!(hex_color(bad).is_err(), "{bad}");
        }
        assert_eq!(
            hex_color("#fff").unwrap_err(),
            "Invalid color '#fff'. Use #RRGGBB."
        );
        assert_eq!(
            hex_color("it's").unwrap_err(),
            "Invalid color \"it's\". Use #RRGGBB."
        );
    }

    #[test]
    fn a_tool_icon_is_one_character_one_cell_wide() {
        assert_eq!(tool_icon(" ✦ "), Ok("✦".to_owned()));
        assert_eq!(tool_icon("*"), Ok("*".to_owned()));
        assert_eq!(tool_icon("  ").unwrap_err(), "Tool icon cannot be empty.");
        for bad in ["ab", "🦀", "\u{7}", "e\u{301}", "\u{200b}"] {
            assert!(tool_icon(bad).is_err(), "{bad:?}");
        }
        assert_eq!(
            tool_icon("ab").unwrap_err(),
            "Invalid tool icon 'ab'. Use a single one-cell glyph, e.g. ❖ ❈ ✦ ⊛ ✣."
        );
        assert_eq!(
            tool_icon("\u{7}").unwrap_err(),
            "Invalid tool icon '\\x07'. Use a single one-cell glyph, e.g. ❖ ❈ ✦ ⊛ ✣."
        );
    }
}
