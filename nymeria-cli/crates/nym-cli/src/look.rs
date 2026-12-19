//! How things are drawn on this terminal: what it can show (from the
//! environment), adjusted by the flags that override it.

use nym_render::{RenderCaps, Theme};
use nym_term::caps::{ColorDepth, TerminalInfo};

use crate::args::{Args, Color};

#[derive(Clone, Debug)]
pub struct Look {
    pub info: TerminalInfo,
    pub theme: Theme,
    pub caps: RenderCaps,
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
            },
            theme: Theme::default(),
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
}
