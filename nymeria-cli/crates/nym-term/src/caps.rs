//! What this terminal can do, decided once from the environment.
//!
//! No terminal is queried here, so nothing can block the first paint. Every
//! capability fails toward the conservative answer when the terminal is not
//! recognized.

/// How many colors the terminal shows.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum ColorDepth {
    /// No color at all; attributes such as bold are still used.
    None,
    /// The 16 ANSI colors.
    Ansi16,
    /// The 256 indexed colors.
    Ansi256,
    /// 24-bit color.
    TrueColor,
}

/// What a terminal does with rows that are wider than a narrowed window.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reflow {
    /// Rows are re-wrapped to the new width (most modern terminals).
    Rewraps,
    /// Rows are cut at the new width and keep their row count (xterm).
    Truncates,
}

/// The terminal's capabilities. Injected into pure functions so that every
/// per-terminal decision can be unit tested.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TerminalInfo {
    pub color: ColorDepth,
    /// False selects ASCII glyphs.
    pub unicode: bool,
    /// OSC 8 hyperlinks.
    pub hyperlinks: bool,
    /// Wrap frames in synchronized-update brackets (DEC mode 2026).
    pub synchronized_output: bool,
    /// The terminal passes OSC 52 clipboard writes to the local clipboard.
    pub osc52_clipboard: bool,
    pub reflow: Reflow,
    /// The clear-scrollback sequence (`CSI 3 J`) is honored. When false a
    /// replay clears the screen only, and a resize never replays on its own.
    pub clears_scrollback: bool,
    /// Running inside tmux or Zellij.
    pub multiplexer: bool,
    /// Running over SSH.
    pub remote: bool,
}

impl TerminalInfo {
    /// The answer for a terminal nothing is known about.
    #[must_use]
    pub const fn conservative() -> Self {
        Self {
            color: ColorDepth::Ansi16,
            unicode: true,
            hyperlinks: false,
            synchronized_output: true,
            osc52_clipboard: false,
            reflow: Reflow::Truncates,
            clears_scrollback: false,
            multiplexer: false,
            remote: false,
        }
    }

    /// A capable terminal, for tests.
    #[must_use]
    pub const fn modern() -> Self {
        Self {
            color: ColorDepth::TrueColor,
            unicode: true,
            hyperlinks: true,
            synchronized_output: true,
            osc52_clipboard: true,
            reflow: Reflow::Rewraps,
            clears_scrollback: true,
            multiplexer: false,
            remote: false,
        }
    }

    /// Builds the capabilities from environment variables.
    ///
    /// `env` looks a variable up; passing a closure keeps this function pure.
    #[must_use]
    pub fn detect(env: impl Fn(&str) -> Option<String>) -> Self {
        let get = |name: &str| env(name).filter(|value| !value.is_empty());
        let term = get("TERM").unwrap_or_default();
        let brand = Brand::detect(&get, &term);
        let tmux = get("TMUX").is_some();
        let zellij = get("ZELLIJ").is_some();
        let multiplexer = tmux || zellij;
        let remote = get("SSH_CONNECTION").is_some() || get("SSH_TTY").is_some();

        let mut info = Self::conservative();
        info.multiplexer = multiplexer;
        info.remote = remote;
        // A brand inherited into a multiplexer says nothing about the colors
        // the multiplexer passes through.
        let color_brand = if multiplexer { Brand::Unknown } else { brand };
        info.color = detect_color(&get, &term, color_brand);
        info.unicode = detect_unicode(&get);
        info.synchronized_output = get("NYMERIA_CLI_SYNC_OUTPUT").as_deref() != Some("0");

        // Inside a multiplexer the brand variables describe whichever terminal
        // the multiplexer's server was started from, which may be long gone,
        // and the multiplexer sits between the client and the real terminal
        // anyway. So the extras that depend on the brand stay off there.
        let modern = !multiplexer
            && matches!(
                brand,
                Brand::Kitty
                    | Brand::Ghostty
                    | Brand::WezTerm
                    | Brand::Iterm
                    | Brand::Alacritty
                    | Brand::Vte
                    | Brand::WindowsTerminal
                    | Brand::VsCode
                    | Brand::Konsole
            );
        info.hyperlinks = modern;
        // Terminals that accept a clipboard write without the user switching
        // it on first. iTerm2 and VTE ship it off; tmux drops it by default.
        info.osc52_clipboard = modern
            && matches!(
                brand,
                Brand::Kitty
                    | Brand::Ghostty
                    | Brand::WezTerm
                    | Brand::Alacritty
                    | Brand::WindowsTerminal
                    | Brand::VsCode
            );
        info.reflow = if modern || multiplexer || brand == Brand::AppleTerminal {
            Reflow::Rewraps
        } else {
            Reflow::Truncates
        };
        // Assumed unless the terminal is known not to. Over SSH none of the
        // brand variables arrive, so "unknown" is usually a modern terminal,
        // and nearly all of them honor the sequence. The exceptions matter:
        // a replay on a terminal that keeps its scrollback prints the
        // transcript a second time.
        let gnu_screen = term.starts_with("screen") && !tmux;
        info.clears_scrollback = !zellij && !gnu_screen && term != "dumb";
        info
    }
}

/// The terminal program, as far as the environment reveals it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Brand {
    Kitty,
    Ghostty,
    WezTerm,
    Iterm,
    Alacritty,
    Vte,
    WindowsTerminal,
    VsCode,
    Konsole,
    AppleTerminal,
    Xterm,
    Unknown,
}

impl Brand {
    fn detect(get: &impl Fn(&str) -> Option<String>, term: &str) -> Self {
        let program = get("TERM_PROGRAM").unwrap_or_default();
        match program.as_str() {
            "vscode" => return Self::VsCode,
            "iTerm.app" => return Self::Iterm,
            "WezTerm" => return Self::WezTerm,
            "ghostty" => return Self::Ghostty,
            "Apple_Terminal" => return Self::AppleTerminal,
            _ => {}
        }
        if get("KITTY_WINDOW_ID").is_some() || term == "xterm-kitty" {
            Self::Kitty
        } else if get("GHOSTTY_RESOURCES_DIR").is_some() || term == "xterm-ghostty" {
            Self::Ghostty
        } else if get("WEZTERM_PANE").is_some() || term == "wezterm" {
            Self::WezTerm
        } else if get("WT_SESSION").is_some() {
            Self::WindowsTerminal
        } else if get("ALACRITTY_WINDOW_ID").is_some() || term.starts_with("alacritty") {
            Self::Alacritty
        } else if get("KONSOLE_VERSION").is_some() {
            Self::Konsole
        } else if get("VTE_VERSION").is_some() {
            Self::Vte
        } else if get("XTERM_VERSION").is_some() {
            Self::Xterm
        } else {
            Self::Unknown
        }
    }
}

fn detect_color(get: &impl Fn(&str) -> Option<String>, term: &str, brand: Brand) -> ColorDepth {
    // NO_COLOR wins over everything, as its convention requires.
    if get("NO_COLOR").is_some() {
        return ColorDepth::None;
    }
    if let Some(force) = get("FORCE_COLOR") {
        return match force.as_str() {
            "0" | "false" => ColorDepth::None,
            "1" | "true" => ColorDepth::Ansi16,
            "2" => ColorDepth::Ansi256,
            _ => ColorDepth::TrueColor,
        };
    }
    if term == "dumb" {
        return ColorDepth::None;
    }
    let colorterm = get("COLORTERM").unwrap_or_default();
    if colorterm == "truecolor" || colorterm == "24bit" {
        return ColorDepth::TrueColor;
    }
    if !matches!(brand, Brand::Unknown | Brand::Xterm | Brand::AppleTerminal) {
        return ColorDepth::TrueColor;
    }
    if term.contains("256color") || brand == Brand::AppleTerminal {
        return ColorDepth::Ansi256;
    }
    ColorDepth::Ansi16
}

fn detect_unicode(get: &impl Fn(&str) -> Option<String>) -> bool {
    // The first of these that is set decides, as in the C library.
    let locale = ["LC_ALL", "LC_CTYPE", "LANG"]
        .iter()
        .find_map(|name| get(name));
    match locale {
        Some(value) => {
            let lower = value.to_ascii_lowercase();
            lower.contains("utf-8") || lower.contains("utf8")
        }
        // No locale at all: Windows and bare containers. Modern terminals
        // there show Unicode, and `--ascii` remains the override.
        None => true,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn detect(vars: &[(&str, &str)]) -> TerminalInfo {
        TerminalInfo::detect(|name| {
            vars.iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| (*value).to_string())
        })
    }

    #[test]
    fn unknown_terminal_gets_the_conservative_answers() {
        let info = detect(&[("TERM", "xterm")]);
        assert_eq!(info.color, ColorDepth::Ansi16);
        assert!(!info.hyperlinks && !info.osc52_clipboard);
        assert_eq!(info.reflow, Reflow::Truncates);
    }

    #[test]
    fn scrollback_clearing_is_assumed_except_where_known_missing() {
        assert!(detect(&[("TERM", "xterm-256color")]).clears_scrollback);
        assert!(!detect(&[("TERM", "screen-256color")]).clears_scrollback);
        assert!(
            detect(&[("TERM", "screen-256color"), ("TMUX", "/tmp/t,1,0")]).clears_scrollback,
            "tmux also calls itself screen, and does clear"
        );
        assert!(!detect(&[("TERM", "dumb")]).clears_scrollback);
        assert!(!detect(&[("ZELLIJ", "0"), ("TERM", "xterm-256color")]).clears_scrollback);
    }

    #[test]
    fn no_color_beats_every_other_color_signal() {
        let info = detect(&[
            ("NO_COLOR", "1"),
            ("COLORTERM", "truecolor"),
            ("FORCE_COLOR", "3"),
        ]);
        assert_eq!(info.color, ColorDepth::None);
        assert_eq!(detect(&[("TERM", "dumb")]).color, ColorDepth::None);
        assert_eq!(
            detect(&[("NO_COLOR", ""), ("COLORTERM", "truecolor")]).color,
            ColorDepth::TrueColor,
            "an empty NO_COLOR does not count as set"
        );
    }

    #[test]
    fn color_depth_follows_colorterm_term_and_force_color() {
        assert_eq!(
            detect(&[("COLORTERM", "truecolor")]).color,
            ColorDepth::TrueColor
        );
        assert_eq!(
            detect(&[("TERM", "xterm-256color")]).color,
            ColorDepth::Ansi256
        );
        assert_eq!(
            detect(&[("FORCE_COLOR", "1"), ("TERM", "dumb")]).color,
            ColorDepth::Ansi16
        );
        assert_eq!(
            detect(&[("FORCE_COLOR", "0"), ("COLORTERM", "24bit")]).color,
            ColorDepth::None
        );
    }

    #[test]
    fn force_color_levels_follow_the_convention() {
        assert_eq!(detect(&[("FORCE_COLOR", "true")]).color, ColorDepth::Ansi16);
        assert_eq!(detect(&[("FORCE_COLOR", "2")]).color, ColorDepth::Ansi256);
        assert_eq!(detect(&[("FORCE_COLOR", "3")]).color, ColorDepth::TrueColor);
    }

    #[test]
    fn known_brands_get_links_clipboard_and_reflow() {
        let kitty = detect(&[("KITTY_WINDOW_ID", "1"), ("TERM", "xterm-kitty")]);
        assert!(kitty.hyperlinks && kitty.osc52_clipboard && kitty.clears_scrollback);
        assert_eq!(kitty.reflow, Reflow::Rewraps);
        assert_eq!(kitty.color, ColorDepth::TrueColor);

        let code = detect(&[("TERM_PROGRAM", "vscode")]);
        assert!(code.hyperlinks && code.clears_scrollback);

        let alacritty = detect(&[("TERM", "alacritty")]);
        assert!(alacritty.hyperlinks && alacritty.osc52_clipboard);

        let iterm = detect(&[("TERM_PROGRAM", "iTerm.app")]);
        assert!(iterm.hyperlinks);
        assert!(
            !iterm.osc52_clipboard,
            "iTerm2 ships clipboard access switched off"
        );

        assert!(detect(&[("TERM", "wezterm")]).hyperlinks);
    }

    #[test]
    fn multiplexers_are_detected_and_zellij_turns_extras_off() {
        let tmux = detect(&[
            ("TMUX", "/tmp/tmux-1000/default,1,0"),
            ("TERM", "tmux-256color"),
        ]);
        assert!(tmux.multiplexer && tmux.clears_scrollback);
        assert_eq!(tmux.reflow, Reflow::Rewraps);

        // A tmux server started from kitty still has kitty's variables, even
        // when it is attached from another terminal later.
        let stale = detect(&[("TMUX", "/tmp/t,1,0"), ("KITTY_WINDOW_ID", "1")]);
        assert!(!stale.hyperlinks && !stale.osc52_clipboard);
        assert_eq!(stale.reflow, Reflow::Rewraps, "tmux re-wraps its own panes");

        let zellij = detect(&[("ZELLIJ", "0"), ("KITTY_WINDOW_ID", "1")]);
        assert!(zellij.multiplexer);
        assert!(!zellij.hyperlinks && !zellij.osc52_clipboard && !zellij.clears_scrollback);
    }

    #[test]
    fn locale_decides_unicode_and_ssh_marks_remote() {
        assert!(detect(&[("LANG", "en_AU.UTF-8")]).unicode);
        assert!(!detect(&[("LANG", "C")]).unicode);
        assert!(!detect(&[("LC_ALL", "POSIX"), ("LANG", "en_US.UTF-8")]).unicode);
        assert!(detect(&[]).unicode);
        assert!(detect(&[("SSH_CONNECTION", "1.2.3.4 5 6.7.8.9 22")]).remote);
        assert!(!detect(&[]).remote);
    }

    #[test]
    fn synchronized_output_can_be_switched_off() {
        assert!(detect(&[]).synchronized_output);
        assert!(!detect(&[("NYMERIA_CLI_SYNC_OUTPUT", "0")]).synchronized_output);
    }
}
