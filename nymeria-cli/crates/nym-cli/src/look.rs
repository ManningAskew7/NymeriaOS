//! How things are drawn on this terminal: what it can show (from the
//! environment), adjusted by the flags that override it ([`Look`]); and what
//! the user chose (`cli.json`: colors, the tool icon, the status bars),
//! with the changes the look commands make to it ([`Appearance`],
//! [`AppearanceEdit`]).

use std::collections::BTreeMap;

use nym_render::status::{Bar, SegmentRef};
use nym_render::theme::{self, DEFAULT_TOOL_ICON};
use nym_render::{RenderCaps, StatusBarLayout, Theme};
use nym_term::caps::{ColorDepth, TerminalInfo};
use serde_json::{Map, Value};

use crate::args::{Args, Color};

#[derive(Clone, Debug)]
pub struct Look {
    pub info: TerminalInfo,
    pub caps: RenderCaps,
    /// The spinner and the other animation run: neither `--no-animation`
    /// nor `NYMERIA_CLI_ANIMATION` switched them off.
    pub animation: bool,
}

/// The `cli.json` keys of the user's look, as the Python client names them.
pub const THEME_KEY: &str = "theme";
pub const TOOL_ICON_KEY: &str = "tool_icon";
pub const STATUS_BAR_KEY: &str = "status_bar";

/// What the user chose for the look, as `cli.json` holds it. Each part is
/// read as the Python client reads it, so a choice made in one client shows
/// in the other.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Appearance {
    /// Color overrides, slot to upper-case `#RRGGBB`; a slot at its
    /// default color is not one.
    pub colors: BTreeMap<String, String>,
    /// The tool-row icon; `None` is the default.
    pub tool_icon: Option<String>,
    pub layout: StatusBarLayout,
}

impl Appearance {
    /// The look parts of a `cli.json` object. What the Python client would
    /// drop is dropped: an unknown slot, a color that is not `#RRGGBB`, an
    /// icon that is not one one-cell glyph, a malformed segment.
    pub fn from_document(document: &Map<String, Value>) -> Self {
        let mut colors = BTreeMap::new();
        if let Some(Value::Object(section)) = document.get(THEME_KEY) {
            for (slot, color) in section {
                let (Ok(slot), Some(Ok(color))) = (
                    theme::theme_slot(slot),
                    color.as_str().map(theme::hex_color),
                ) else {
                    continue;
                };
                if color != theme::default_color(slot) {
                    colors.insert(slot.to_owned(), color);
                }
            }
        }
        Self {
            colors,
            tool_icon: match document.get(TOOL_ICON_KEY) {
                Some(Value::String(icon)) => theme::tool_icon(icon).ok(),
                // Python reads it as `str(value or "")`, so 1 to 9 are digits
                // and 0 is no icon.
                Some(Value::Number(number)) if number.as_u64() != Some(0) => {
                    theme::tool_icon(&number.to_string()).ok()
                }
                _ => None,
            }
            .filter(|icon| icon != DEFAULT_TOOL_ICON),
            layout: document
                .get(STATUS_BAR_KEY)
                .map_or_else(StatusBarLayout::default, StatusBarLayout::from_section),
        }
    }

    pub fn theme(&self) -> Theme {
        Theme::with_overrides(
            self.colors
                .iter()
                .map(|(slot, color)| (slot.as_str(), color.as_str())),
        )
    }

    pub fn icon(&self) -> &str {
        self.tool_icon.as_deref().unwrap_or(DEFAULT_TOOL_ICON)
    }

    /// The value `key`'s section is saved as, the Python client's shape;
    /// `None` removes the key (nothing differs from the default).
    pub fn section(&self, key: &str) -> Option<Value> {
        match key {
            THEME_KEY => (!self.colors.is_empty()).then(|| {
                Value::Object(
                    self.colors
                        .iter()
                        .map(|(slot, color)| (slot.clone(), Value::from(color.as_str())))
                        .collect(),
                )
            }),
            TOOL_ICON_KEY => self.tool_icon.as_deref().map(Value::from),
            _ => self.layout.to_section(),
        }
    }
}

/// One change a look command makes, checked already: slots, colors, the
/// icon and segments are valid.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum AppearanceEdit {
    /// A color for a slot, normalized; its default removes the override.
    SetColor {
        slot: &'static str,
        color: String,
    },
    ResetColor(&'static str),
    /// Every override goes (`/theme reset`, `/theme preset default`).
    ResetColors,
    SetToolIcon(String),
    ResetToolIcon,
    SetBar {
        bar: Bar,
        refs: Vec<SegmentRef>,
    },
    ResetBar(Bar),
    ResetBars,
}

impl AppearanceEdit {
    pub fn apply(&self, appearance: &mut Appearance) {
        match self {
            Self::SetColor { slot, color } => {
                if color == theme::default_color(slot) {
                    appearance.colors.remove(*slot);
                } else {
                    appearance.colors.insert((*slot).to_owned(), color.clone());
                }
            }
            Self::ResetColor(slot) => {
                appearance.colors.remove(*slot);
            }
            Self::ResetColors => appearance.colors.clear(),
            Self::SetToolIcon(icon) => {
                appearance.tool_icon = (icon != DEFAULT_TOOL_ICON).then(|| icon.clone());
            }
            Self::ResetToolIcon => appearance.tool_icon = None,
            Self::SetBar { bar, refs } => appearance.layout.set(*bar, refs.clone()),
            Self::ResetBar(bar) => appearance.layout.reset(*bar),
            Self::ResetBars => appearance.layout = StatusBarLayout::default(),
        }
    }

    /// The one `cli.json` key the change rewrites.
    pub const fn key(&self) -> &'static str {
        match self {
            Self::SetColor { .. } | Self::ResetColor(_) | Self::ResetColors => THEME_KEY,
            Self::SetToolIcon(_) | Self::ResetToolIcon => TOOL_ICON_KEY,
            Self::SetBar { .. } | Self::ResetBar(_) | Self::ResetBars => STATUS_BAR_KEY,
        }
    }
}

impl Look {
    /// From the process environment and the flags.
    pub fn detect(args: &Args) -> Self {
        Self::from(TerminalInfo::detect(|name| std::env::var(name).ok()), args)
    }

    fn from(mut info: TerminalInfo, args: &Args) -> Self {
        if args.ascii {
            info.unicode = false;
        }
        match args.color {
            Color::Auto => {}
            Color::Never => info.color = ColorDepth::None,
            // Asked for on a terminal that did not announce any: the 16
            // colors every color terminal has.
            Color::Always if info.color == ColorDepth::None => info.color = ColorDepth::Ansi16,
            Color::Always => {}
        }
        Self {
            caps: RenderCaps {
                unicode: info.unicode,
                hyperlinks: info.hyperlinks,
                color: info.color != ColorDepth::None,
            },
            animation: info.animation && !args.no_animation,
            info,
        }
    }
}

#[cfg(test)]
mod tests {
    use clap::Parser as _;

    use super::*;

    fn look(info: TerminalInfo, line: &[&str]) -> Look {
        let args = Args::try_parse_from(std::iter::once("nym").chain(line.iter().copied()))
            .expect("arguments");
        Look::from(info, &args)
    }

    #[test]
    fn the_flags_override_what_the_terminal_announced() {
        let modern = TerminalInfo::modern();
        let plain = look(modern.clone(), &[]);
        assert_eq!(plain.info.color, modern.color);
        assert!(plain.caps.unicode);
        assert_eq!(plain.caps.hyperlinks, modern.hyperlinks);

        let ascii = look(modern.clone(), &["--ascii"]);
        assert!(!ascii.caps.unicode && !ascii.info.unicode);

        assert_eq!(
            look(modern.clone(), &["--color", "never"]).info.color,
            ColorDepth::None
        );
        assert_eq!(
            look(modern.clone(), &["--color", "always"]).info.color,
            modern.color
        );
        let bare = TerminalInfo::conservative();
        let forced = look(
            TerminalInfo {
                color: ColorDepth::None,
                ..bare
            },
            &["--color", "always"],
        );
        assert_eq!(forced.info.color, ColorDepth::Ansi16);
    }

    #[test]
    fn animation_stops_for_the_flag_or_the_environment() {
        assert!(look(TerminalInfo::modern(), &[]).animation);
        assert!(!look(TerminalInfo::modern(), &["--no-animation"]).animation);
        let still = TerminalInfo {
            animation: false,
            ..TerminalInfo::modern()
        };
        assert!(!look(still, &[]).animation, "NYMERIA_CLI_ANIMATION=0");
    }
}
