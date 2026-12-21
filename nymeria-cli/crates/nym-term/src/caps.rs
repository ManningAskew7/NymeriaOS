//! What this terminal can do, decided once from the environment.
//!
//! No terminal is queried here, so nothing can block the first paint. Every
//! capability fails toward the conservative answer when the terminal is not
//! recognized.

/// The operating system the client runs on, as far as the terminal is
/// concerned: on Windows the keys come from console input records, which
/// carry no paste events.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Platform {
    Unix,
    Mac,
    /// Written blind: type-checked, never run (D140).
    Windows,
}

impl Platform {
    /// The platform this binary was built for.
    pub const CURRENT: Self = if cfg!(windows) {
        Self::Windows
    } else if cfg!(target_os = "macos") {
        Self::Mac
    } else {
        Self::Unix
    };
}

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
    /// What becomes of a clipboard write (OSC 52).
    pub clipboard: Clipboard,
    pub reflow: Reflow,
    /// The clear-scrollback sequence (`CSI 3 J`) is honored. When false a
    /// replay clears the screen only, and a resize never replays on its own.
    pub clears_scrollback: bool,
    /// Running inside tmux or Zellij.
    pub multiplexer: bool,
    /// Running over SSH.
    pub remote: bool,
    /// Pastes arrive as plain keys, so keys faster than typing are taken
    /// as one (`nym_core::composer::PasteBursts`, D139).
    pub paste_bursts: bool,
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
            clipboard: Clipboard::Unknown,
            reflow: Reflow::Truncates,
            clears_scrollback: false,
            multiplexer: false,
            remote: false,
            paste_bursts: false,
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
            clipboard: Clipboard::Accepts,
            reflow: Reflow::Rewraps,
            clears_scrollback: true,
            multiplexer: false,
            remote: false,
            paste_bursts: false,
        }
    }

    /// Builds the capabilities from environment variables, on the platform
    /// this binary was built for.
    ///
    /// `env` looks a variable up; passing a closure keeps this function pure.
    #[must_use]
    pub fn detect(env: impl Fn(&str) -> Option<String>) -> Self {
        Self::detect_on(Platform::CURRENT, env)
    }

    /// [`Self::detect`] for a given platform, so each platform's answers can
    /// be tested anywhere.
    #[must_use]
    pub fn detect_on(platform: Platform, env: impl Fn(&str) -> Option<String>) -> Self {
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
        info.color = detect_color(&get, &term, color_brand, platform);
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
        // A refusal needs both signs: a tmux over SSH also calls itself
        // `screen`, and a terminal started from inside screen inherits STY.
        let gnu_screen = term.starts_with("screen") && get("STY").is_some() && !tmux;
        info.clipboard = if get("NYM_CLIPBOARD").as_deref() == Some("osc52") {
            // The user's word that the terminal takes them; tmux still needs
            // its own route.
            if tmux {
                Clipboard::Tmux
            } else {
                Clipboard::Accepts
            }
        } else if term == "dumb" {
            Clipboard::Refused("TERM is dumb")
        } else if tmux {
            Clipboard::Tmux
        } else if gnu_screen {
            Clipboard::Refused("GNU screen drops clipboard writes")
        } else if multiplexer {
            Clipboard::Unknown
        } else {
            match brand {
                // They accept one without the user switching it on first.
                // iTerm2 ships it off, and xterm's depends on its settings.
                Brand::Kitty
                | Brand::Ghostty
                | Brand::WezTerm
                | Brand::Alacritty
                | Brand::WindowsTerminal
                | Brand::VsCode => Clipboard::Accepts,
                // VTE_VERSION is inherited by any terminal opened from a VTE
                // shell; VTE itself only ever sets this TERM.
                Brand::Vte if term == "xterm-256color" && get("XTERM_VERSION").is_none() => {
                    Clipboard::Refused(
                        "GNOME Terminal and the other VTE terminals do not take clipboard writes",
                    )
                }
                Brand::AppleTerminal => {
                    Clipboard::Refused("Apple Terminal does not take clipboard writes")
                }
                _ => Clipboard::Unknown,
            }
        };
        info.reflow = if modern || multiplexer || brand == Brand::AppleTerminal {
            Reflow::Rewraps
        } else {
            Reflow::Truncates
        };
        // Assumed unless the terminal is known not to. Over SSH none of the
        // brand variables arrive, so "unknown" is usually a modern terminal,
        // and nearly all of them honor the sequence. The exceptions matter:
        // a replay on a terminal that keeps its scrollback prints the
        // transcript a second time, so here either sign of GNU screen is
        // enough: a wrong guess only costs a replay.
        let maybe_screen = (term.starts_with("screen") || get("STY").is_some()) && !tmux;
        info.clears_scrollback = !zellij && !maybe_screen && term != "dumb";
        // Where no paste event arrives: console input records on Windows,
        // and the Linux console, which ignores bracketed paste. Elsewhere a
        // terminal that ignores it too can be named with NYM_PASTE_BURST.
        info.paste_bursts = match get("NYM_PASTE_BURST").as_deref() {
            Some("on") => true,
            Some("off") => false,
            _ => platform == Platform::Windows || term == "linux",
        };
        info
    }
}

/// The terminal program the environment names, for a diagnostic; `None`
/// when it names none this crate knows. Inside a multiplexer this is the
/// terminal its server was started from, which may be gone.
#[must_use]
pub fn program_name(env: impl Fn(&str) -> Option<String>) -> Option<&'static str> {
    let get = |name: &str| env(name).filter(|value| !value.is_empty());
    let term = get("TERM").unwrap_or_default();
    match Brand::detect(&get, &term) {
        Brand::Kitty => Some("kitty"),
        Brand::Ghostty => Some("Ghostty"),
        Brand::WezTerm => Some("WezTerm"),
        Brand::Iterm => Some("iTerm2"),
        Brand::Alacritty => Some("Alacritty"),
        Brand::Vte => Some("a VTE terminal (GNOME Terminal and others)"),
        Brand::WindowsTerminal => Some("Windows Terminal"),
        Brand::VsCode => Some("the VS Code terminal"),
        Brand::Konsole => Some("Konsole"),
        Brand::AppleTerminal => Some("Apple Terminal"),
        Brand::Xterm => Some("xterm"),
        Brand::Unknown => None,
    }
}

/// What becomes of a clipboard write (OSC 52), as far as the environment
/// tells. Over SSH the brand variables do not arrive, so a remote session
/// is usually [`Clipboard::Unknown`]: the write still travels back to the
/// terminal the user sits at.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Clipboard {
    /// The terminal is known to take it.
    Accepts,
    /// Inside tmux, which takes it only with `set-clipboard on`, and passes
    /// it on to the outer terminal wrapped only with `allow-passthrough on`:
    /// it is sent both ways.
    Tmux,
    /// Nothing is known: it is sent without a promise.
    Unknown,
    /// Known to be dropped (or shown as text): it is not sent. The reason,
    /// for the user.
    Refused(&'static str),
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

fn detect_color(
    get: &impl Fn(&str) -> Option<String>,
    term: &str,
    brand: Brand,
    platform: Platform,
) -> ColorDepth {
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
    // Written blind (D140): Windows Terminal is a brand below; the console
    // of Windows 10 and later takes 24-bit color once virtual terminal
    // processing is on, as the input library switches it on, and sets no
    // variable of its own.
    if platform == Platform::Windows {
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
        detect_on(Platform::Unix, vars)
    }

    fn detect_on(platform: Platform, vars: &[(&str, &str)]) -> TerminalInfo {
        TerminalInfo::detect_on(platform, |name| {
            vars.iter()
                .find(|(key, _)| *key == name)
                .map(|(_, value)| (*value).to_string())
        })
    }

    #[test]
    fn the_program_is_named_from_the_environment() {
        let named = |vars: &[(&str, &str)]| {
            program_name(|name| {
                vars.iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_string())
            })
        };
        assert_eq!(named(&[("TERM", "xterm-kitty")]), Some("kitty"));
        assert_eq!(
            named(&[("TERM_PROGRAM", "WezTerm"), ("TERM", "xterm-256color")]),
            Some("WezTerm")
        );
        assert_eq!(named(&[("WT_SESSION", "x")]), Some("Windows Terminal"));
        assert_eq!(named(&[("TERM", "xterm-256color")]), None);
        assert_eq!(
            named(&[("TERM_PROGRAM", "")]),
            None,
            "a blank one names none"
        );
    }

    #[test]
    fn unknown_terminal_gets_the_conservative_answers() {
        let info = detect(&[("TERM", "xterm")]);
        assert_eq!(info.color, ColorDepth::Ansi16);
        assert!(!info.hyperlinks);
        assert_eq!(info.clipboard, Clipboard::Unknown);
        assert_eq!(info.reflow, Reflow::Truncates);
    }

    #[test]
    fn scrollback_clearing_is_assumed_except_where_known_missing() {
        assert!(detect(&[("TERM", "xterm-256color")]).clears_scrollback);
        assert!(!detect(&[("TERM", "screen-256color")]).clears_scrollback);
        assert!(
            !detect(&[("STY", "1234.pts-0.host"), ("TERM", "xterm")]).clears_scrollback,
            "a hint of GNU screen is enough to keep the scrollback: a wrong guess only costs a \
             replay"
        );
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
        assert!(kitty.hyperlinks && kitty.clears_scrollback);
        assert_eq!(kitty.clipboard, Clipboard::Accepts);
        assert_eq!(kitty.reflow, Reflow::Rewraps);
        assert_eq!(kitty.color, ColorDepth::TrueColor);

        let code = detect(&[("TERM_PROGRAM", "vscode")]);
        assert!(code.hyperlinks && code.clears_scrollback);

        let alacritty = detect(&[("TERM", "alacritty")]);
        assert!(alacritty.hyperlinks);
        assert_eq!(alacritty.clipboard, Clipboard::Accepts);

        let iterm = detect(&[("TERM_PROGRAM", "iTerm.app")]);
        assert!(iterm.hyperlinks);
        assert_eq!(
            iterm.clipboard,
            Clipboard::Unknown,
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
        assert!(!stale.hyperlinks);
        assert_eq!(stale.clipboard, Clipboard::Tmux, "tmux decides, not kitty");
        assert_eq!(stale.reflow, Reflow::Rewraps, "tmux re-wraps its own panes");

        let zellij = detect(&[("ZELLIJ", "0"), ("KITTY_WINDOW_ID", "1")]);
        assert!(zellij.multiplexer);
        assert!(!zellij.hyperlinks && !zellij.clears_scrollback);
        assert_eq!(zellij.clipboard, Clipboard::Unknown);
    }

    #[test]
    fn the_clipboard_route_is_decided_from_the_environment() {
        let refused =
            |vars: &[(&str, &str)]| matches!(detect(vars).clipboard, Clipboard::Refused(_));
        let route = |vars: &[(&str, &str)]| detect(vars).clipboard;
        assert!(refused(&[("TERM", "dumb")]));
        assert_eq!(
            route(&[("STY", "1234.pts-0.host"), ("TERM", "screen-256color")]),
            Clipboard::Refused("GNU screen drops clipboard writes"),
            "GNU screen on this machine"
        );
        assert_eq!(
            route(&[("TERM", "screen-256color"), ("SSH_TTY", "/dev/pts/1")]),
            Clipboard::Unknown,
            "over SSH from a local tmux, which calls itself screen: the write reaches it"
        );
        assert_eq!(
            route(&[("STY", "1234.pts-0.host"), ("TERM", "xterm")]),
            Clipboard::Unknown,
            "an xterm started from inside screen inherits STY"
        );
        assert!(refused(&[
            ("VTE_VERSION", "7600"),
            ("TERM", "xterm-256color")
        ]));
        assert_eq!(
            route(&[
                ("VTE_VERSION", "7600"),
                ("XTERM_VERSION", "XTerm(390)"),
                ("TERM", "xterm-256color")
            ]),
            Clipboard::Unknown,
            "an xterm opened from a GNOME Terminal shell inherits VTE_VERSION"
        );
        assert_eq!(
            route(&[("VTE_VERSION", "7600"), ("TERM", "st-256color")]),
            Clipboard::Unknown,
            "so does any terminal without a variable of its own"
        );
        assert!(refused(&[("TERM_PROGRAM", "Apple_Terminal")]));
        // The user's word wins over a refusal; tmux keeps its own route.
        for vars in [
            &[("VTE_VERSION", "7600"), ("TERM", "xterm-256color")][..],
            &[("STY", "1234.pts-0.host"), ("TERM", "screen")][..],
            &[("TERM_PROGRAM", "Apple_Terminal")][..],
            &[("TERM", "dumb")][..],
        ] {
            let mut vars = vars.to_vec();
            vars.push(("NYM_CLIPBOARD", "osc52"));
            assert_eq!(route(&vars), Clipboard::Accepts, "{vars:?}");
        }
        assert_eq!(
            route(&[("TMUX", "/tmp/t,1,0"), ("NYM_CLIPBOARD", "osc52")]),
            Clipboard::Tmux
        );
        assert_eq!(
            route(&[("TERM", "xterm"), ("NYM_CLIPBOARD", "yes")]),
            Clipboard::Unknown,
            "another value is no setting"
        );
        assert_eq!(
            detect(&[("TMUX", "/tmp/t,1,0"), ("TERM", "screen-256color")]).clipboard,
            Clipboard::Tmux,
            "tmux calls itself screen"
        );
        assert_eq!(
            detect(&[("TERM", "dumb"), ("TMUX", "/tmp/t,1,0")]).clipboard,
            Clipboard::Refused("TERM is dumb")
        );
        assert_eq!(
            detect(&[("TERM_PROGRAM", "WezTerm"), ("SSH_TTY", "/dev/pts/1")]).clipboard,
            Clipboard::Accepts
        );
        assert_eq!(
            detect(&[("TERM", "xterm-256color"), ("SSH_TTY", "/dev/pts/1")]).clipboard,
            Clipboard::Unknown,
            "over SSH nothing names the terminal"
        );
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
    fn windows_consoles_get_24_bit_color_and_the_color_variables_still_rule() {
        let windows = |vars: &[(&str, &str)]| detect_on(Platform::Windows, vars).color;
        assert_eq!(windows(&[]), ColorDepth::TrueColor, "the default console");
        assert_eq!(windows(&[("WT_SESSION", "1d9e")]), ColorDepth::TrueColor);
        assert_eq!(windows(&[("NO_COLOR", "1")]), ColorDepth::None);
        assert_eq!(windows(&[("FORCE_COLOR", "1")]), ColorDepth::Ansi16);
        assert_eq!(windows(&[("FORCE_COLOR", "2")]), ColorDepth::Ansi256);
        assert_eq!(windows(&[("TERM", "dumb")]), ColorDepth::None);
        assert_eq!(
            detect_on(Platform::Unix, &[]).color,
            ColorDepth::Ansi16,
            "the same environment elsewhere stays conservative"
        );
        assert_eq!(
            detect_on(Platform::Unix, &[("WT_SESSION", "1d9e")]).color,
            ColorDepth::TrueColor,
            "Windows Terminal reached through WSL"
        );
    }

    #[test]
    fn paste_bursts_are_on_where_no_paste_event_arrives_and_can_be_named() {
        let bursts = |platform, vars: &[(&str, &str)]| detect_on(platform, vars).paste_bursts;
        assert!(bursts(Platform::Windows, &[]));
        assert!(bursts(Platform::Windows, &[("WT_SESSION", "1d9e")]));
        assert!(
            bursts(Platform::Unix, &[("TERM", "linux")]),
            "the Linux console"
        );
        assert!(!bursts(Platform::Unix, &[("TERM", "xterm-256color")]));
        assert!(!bursts(
            Platform::Mac,
            &[("TERM_PROGRAM", "Apple_Terminal")]
        ));
        assert!(bursts(
            Platform::Unix,
            &[("TERM", "xterm"), ("NYM_PASTE_BURST", "on")]
        ));
        assert!(!bursts(Platform::Windows, &[("NYM_PASTE_BURST", "off")]));
        assert!(
            bursts(Platform::Windows, &[("NYM_PASTE_BURST", "yes")]),
            "another value is no setting"
        );
        assert!(!TerminalInfo::conservative().paste_bursts);
    }

    #[test]
    fn synchronized_output_can_be_switched_off() {
        assert!(detect(&[]).synchronized_output);
        assert!(!detect(&[("NYMERIA_CLI_SYNC_OUTPUT", "0")]).synchronized_output);
    }
}
