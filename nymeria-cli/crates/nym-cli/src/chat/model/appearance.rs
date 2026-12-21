//! The look commands, `/theme`, `/toolicon` and `/statusbar`, as the Python
//! client runs them (`commands/theme.py`, `toolicon.py`, `statusbar.py`):
//! the same subcommands, arguments, checks and messages. A change is
//! checked here and saved by the loop ([`Effect::Customize`]): `cli.json`
//! is read again, only the changed section is rewritten, and the change
//! applies once it is saved ([`Chat::customized`]). A refused write changes
//! nothing.
//!
//! One difference (D98): `show` lists what the session uses, which is what
//! the file held at launch plus the changes made here. A `script:` segment
//! is taken as typed: only this command and `cli.json` add one, never an
//! agent (`cli_config`); the loop runs it (`chat/script_io.rs`).

use std::time::Duration;

use nym_core::state::CommandLevel;
use nym_render::status::{Bar, SegmentRef};
use nym_render::theme::{
    self, DEFAULT_TOOL_ICON, THEME_SLOTS, TOOL_ICON_SUGGESTIONS, hex_color, theme_slot,
};

use super::{Chat, Effect};
use crate::look::{Appearance, AppearanceEdit};

const THEME_USAGE: &str = "Usage: /theme show | /theme preset default | \
                           /theme set <slot> <#RRGGBB> | /theme reset [slot]";
const TOOLICON_USAGE: &str =
    "Usage: /toolicon [show] | /toolicon <glyph> | /toolicon set <glyph> | /toolicon reset";
const STATUSBAR_USAGE: &str = "Usage: /statusbar show | /statusbar set <top|under|turn> \
                               <segment...> | /statusbar reset [top|under|turn]";
const STATUSBAR_SET_USAGE: &str = "Usage: /statusbar set <top|under|turn> <segment...> \
                                   (e.g. /statusbar set under context tps \"text:hi\"; \
                                   /statusbar set turn off hides the summary line)";

/// A subcommand's checked change, or the error that answers it.
type Checked = Result<(AppearanceEdit, String), String>;

impl Chat {
    /// `/theme [show | preset default | set <slot> <#RRGGBB> | reset [slot]]`.
    pub(super) fn theme_command(&mut self, args: &str, text: &str, _now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let checked = match split_subcommand(&words, &["show", "preset", "set", "reset"]) {
            None if words.is_empty() => return self.show_theme(text),
            Some(("show", [])) => return self.show_theme(text),
            Some(("show", _)) => Err("Usage: /theme show".to_owned()),
            Some(("preset", [name])) if name.to_lowercase() == "default" => Ok((
                AppearanceEdit::ResetColors,
                "Theme preset default applied.".to_owned(),
            )),
            Some(("preset", [name])) => Err(format!(
                "Unknown theme preset: {name}. Available presets: default"
            )),
            Some(("preset", _)) => Err("Usage: /theme preset default".to_owned()),
            Some(("set", [slot, color])) => set_color(slot, color),
            Some(("set", _)) => Err("Usage: /theme set <slot> <#RRGGBB>".to_owned()),
            Some(("reset", [])) => Ok((
                AppearanceEdit::ResetColors,
                "Reset all theme overrides.".to_owned(),
            )),
            Some(("reset", [slot])) => theme_slot(slot).map(|slot| {
                (
                    AppearanceEdit::ResetColor(slot),
                    format!("Reset {slot} to {}.", theme::default_color(slot)),
                )
            }),
            Some(("reset", _)) => Err("Usage: /theme reset [slot]".to_owned()),
            _ => Err(THEME_USAGE.to_owned()),
        };
        self.customize(text, checked)
    }

    /// `/toolicon [show | <glyph> | set <glyph> | reset]`.
    pub(super) fn toolicon(&mut self, args: &str, text: &str, _now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let checked = match split_subcommand(&words, &["show", "set", "reset"]) {
            None if words.is_empty() => return self.show_tool_icon(text),
            Some(("show", [])) => return self.show_tool_icon(text),
            Some(("show", _)) => Err("Usage: /toolicon show".to_owned()),
            Some(("set", [glyph])) => set_tool_icon(glyph),
            Some(("set", _)) => Err("Usage: /toolicon set <glyph>".to_owned()),
            Some(("reset", [])) => Ok((
                AppearanceEdit::ResetToolIcon,
                format!("Reset tool icon to {DEFAULT_TOOL_ICON}."),
            )),
            Some(("reset", _)) => Err("Usage: /toolicon reset".to_owned()),
            // A bare glyph sets it.
            None if words.len() == 1 => set_tool_icon(&words[0]),
            _ => Err(TOOLICON_USAGE.to_owned()),
        };
        self.customize(text, checked)
    }

    /// `/statusbar [show | set <bar> <segment...> | reset [bar]]`.
    pub(super) fn statusbar(&mut self, args: &str, text: &str, _now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let checked = match split_subcommand(&words, &["show", "set", "reset"]) {
            None if words.is_empty() => return self.show_status_bars(text),
            Some(("show", [])) => return self.show_status_bars(text),
            Some(("show", _)) => Err("Usage: /statusbar show".to_owned()),
            Some(("set", [bar, refs @ ..])) if !refs.is_empty() => set_bar(bar, refs),
            Some(("set", _)) => Err(STATUSBAR_SET_USAGE.to_owned()),
            Some(("reset", [])) => Ok((
                AppearanceEdit::ResetBars,
                "Reset all status bars to defaults.".to_owned(),
            )),
            Some(("reset", [bar])) => Bar::parse(bar).map(|bar| {
                let done = match bar {
                    Bar::Top => "Reset the top bar to the default segments.",
                    Bar::Turn => "Reset the turn summary line to the default segments.",
                    Bar::Under => "Hid the under-prompt bar.",
                };
                (AppearanceEdit::ResetBar(bar), done.to_owned())
            }),
            Some(("reset", _)) => Err("Usage: /statusbar reset [top|under|turn]".to_owned()),
            _ => Err(STATUSBAR_USAGE.to_owned()),
        };
        self.customize(text, checked)
    }

    /// A checked change goes to the loop to save; an error is the answer.
    fn customize(&mut self, text: &str, checked: Checked) -> Vec<Effect> {
        match checked {
            Ok((edit, done)) => {
                let mut effects = self.accept(text);
                effects.push(Effect::Customize {
                    line: text.trim().to_owned(),
                    edit,
                    done,
                });
                effects
            }
            Err(error) => self.answer(text, error, CommandLevel::Error),
        }
    }

    /// The loop saved a look change (`Ok`: the look as saved, or as this
    /// session holds it with nowhere to save), or could not (`Err`: why;
    /// nothing changes). `line` and `done` are the [`Effect::Customize`]'s.
    pub fn customized(&mut self, line: &str, done: &str, saved: Result<Appearance, String>) {
        match saved {
            Ok(appearance) => {
                self.set_appearance(appearance);
                let output = match &self.config_path {
                    Some(path) => format!("{done} Saved {path}."),
                    None => format!(
                        "{done} Not saved: there is no home directory to keep cli.json in, so \
                         it lasts for this session."
                    ),
                };
                self.show_answer(line, output, CommandLevel::Success);
            }
            Err(reason) => self.show_answer(
                line,
                format!("Nothing changed: {reason}."),
                CommandLevel::Error,
            ),
        }
    }

    fn config_line(&self) -> String {
        match &self.config_path {
            Some(path) => format!("Config: {path}"),
            None => "Config: none (no home directory, so changes last for this session)".to_owned(),
        }
    }

    fn show_theme(&mut self, text: &str) -> Vec<Effect> {
        let mut rows = vec!["CLI Theme".to_owned()];
        for (slot, default) in THEME_SLOTS {
            let (color, marker) = match self.colors.get(slot) {
                Some(color) => (color.as_str(), "custom"),
                None => (default, "default"),
            };
            rows.push(format!("  {slot:<17} {color}  {marker}"));
        }
        let output = format!("{}\n\n{}", rows.join("\n"), self.config_line());
        self.answer(text, output, CommandLevel::Info)
    }

    fn show_tool_icon(&mut self, text: &str) -> Vec<Effect> {
        let icon = self.options.tool_icon.clone();
        let marker = if icon == DEFAULT_TOOL_ICON {
            "default"
        } else {
            "custom"
        };
        let output = format!(
            "Tool icon: {icon}  ({marker})\nSuggestions: {}\n\nSet with /toolicon <glyph>. {}",
            TOOL_ICON_SUGGESTIONS.join("  "),
            self.config_line()
        );
        self.answer(text, output, CommandLevel::Info)
    }

    fn show_status_bars(&mut self, text: &str) -> Vec<Effect> {
        let output = format!("{}\n\n{}", self.layout.describe(), self.config_line());
        self.answer(text, output, CommandLevel::Info)
    }
}

/// The first word as one of `names` (in any case) and the words after it;
/// `None` when it is not one, or there are no words.
fn split_subcommand<'a>(
    words: &'a [String],
    names: &[&'static str],
) -> Option<(&'static str, &'a [String])> {
    let (first, rest) = words.split_first()?;
    let first = first.to_lowercase();
    names
        .iter()
        .find(|name| **name == first)
        .map(|name| (*name, rest))
}

fn set_color(slot: &str, color: &str) -> Checked {
    let slot = theme_slot(slot)?;
    let color = hex_color(color)?;
    let done = format!("Set {slot} to {color}.");
    Ok((AppearanceEdit::SetColor { slot, color }, done))
}

fn set_tool_icon(glyph: &str) -> Checked {
    let icon = theme::tool_icon(glyph)?;
    let done = format!("Set tool icon to {icon}.");
    Ok((AppearanceEdit::SetToolIcon(icon), done))
}

/// `/statusbar set`: an `off`, `none` or `hidden` alone hides the under bar
/// or the summary line; anything else is checked ref by ref.
fn set_bar(bar: &str, raw: &[String]) -> Checked {
    let bar = Bar::parse(bar)?;
    let present: Vec<String> = raw
        .iter()
        .map(|item| item.trim().to_lowercase())
        .filter(|item| !item.is_empty())
        .collect();
    let off =
        matches!(present.as_slice(), [only] if ["off", "none", "hidden"].contains(&only.as_str()));
    if off {
        if bar == Bar::Top {
            return Err(
                "The top bar cannot be hidden; use /statusbar reset top to restore the \
                        default segments."
                    .to_owned(),
            );
        }
        let done = format!("Hid the {}.", bar.label());
        return Ok((
            AppearanceEdit::SetBar {
                bar,
                refs: Vec::new(),
            },
            done,
        ));
    }
    let mut refs = Vec::new();
    for (at, item) in raw.iter().enumerate() {
        match SegmentRef::parse(item) {
            Ok(segment) => refs.push(segment),
            // A `script:` or `text:` segment right before the word: most
            // likely one segment split at its spaces.
            Err(error)
                if matches!(
                    refs.last(),
                    Some(SegmentRef::Script(_) | SegmentRef::Text(_))
                ) =>
            {
                return Err(format!(
                    "{error}\nA script: or text: segment with spaces is written in quotes: \
                     \"{}\"",
                    quoted(raw, at)
                ));
            }
            Err(error) => return Err(error),
        }
    }
    let listed: Vec<String> = refs.iter().map(ToString::to_string).collect();
    let done = format!("Set {} to: {}.", bar.label(), listed.join(" "));
    Ok((AppearanceEdit::SetBar { bar, refs }, done))
}

/// The segment before `raw[at]` as it is written whole: its word, then the
/// words from `at` up to the next one that reads as a segment of its own.
fn quoted(raw: &[String], at: usize) -> String {
    let rest = raw[at..]
        .iter()
        .take_while(|word| SegmentRef::parse(word).is_err());
    raw[at - 1..at]
        .iter()
        .chain(rest)
        .map(String::as_str)
        .collect::<Vec<_>>()
        .join(" ")
}
