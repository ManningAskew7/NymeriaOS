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
    /// Running inside tmux, Zellij or (as far as the environment tells)
    /// GNU screen.
    pub multiplexer: bool,
    /// Running over SSH.
    pub remote: bool,
    /// Pastes arrive as plain keys, so keys faster than typing are taken
    /// as one (`nym_core::composer::PasteBursts`, D139).
    pub paste_bursts: bool,
    /// The window title can be set, and the old one is put back from the
    /// terminal's title stack. The Linux console and Emacs's term print the
    /// sequences as text; Windows is left alone (D184).
    pub title: bool,
    /// The spinner and the other animation run (`NYMERIA_CLI_ANIMATION`
    /// switches them off; so does `--no-animation`).
    pub animation: bool,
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
            title: false,
            animation: true,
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
            title: true,
            animation: true,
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
        // Either sign of GNU screen counts: sudo drops STY, and its TERM can
        // be configured. A terminal started from inside screen inherits STY
        // too; a wrong guess only costs extras and a replay.
        let screen = (term.starts_with("screen") || get("STY").is_some()) && !tmux;
        let multiplexer = tmux || zellij || screen;
        let remote = get("SSH_CONNECTION").is_some() || get("SSH_TTY").is_some();

        let mut info = Self::conservative();
        info.multiplexer = multiplexer;
        info.remote = remote;
        // A brand inherited into a multiplexer says nothing about the colors
        // the multiplexer passes through.
        let color_brand = if multiplexer { Brand::Unknown } else { brand };
        info.color = detect_color(&get, &term, color_brand, screen, platform);
        info.unicode = detect_unicode(&get);
        // `on`, `auto` and anything else leave the brackets on: this client
        // has no probe to run (TH08), and a typo must not switch them off.
        info.synchronized_output =
            !switch(&env, "NYMERIA_CLI_SYNC_OUTPUT").is_some_and(|value| is_off(&value));
        info.animation = !switch(&env, "NYMERIA_CLI_ANIMATION").is_some_and(|value| is_off(&value));
        let family = term.split('-').next().unwrap_or_default();
        info.title = platform != Platform::Windows && !matches!(family, "dumb" | "linux" | "eterm");

        // Inside a multiplexer the brand variables describe whichever terminal
        // the multiplexer's server was started from, which may be long gone,
        // and the multiplexer sits between the client and the real terminal
        // anyway. So the extras that depend on the brand stay off there.
        let modern = matches!(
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
        info.hyperlinks = modern && !multiplexer;
        // A refusal needs both signs: a tmux over SSH also calls itself
        // `screen`, and a terminal started from inside screen inherits STY.
        let surely_screen = term.starts_with("screen") && get("STY").is_some();
        info.clipboard = if switch(&env, "NYM_CLIPBOARD").as_deref() == Some("osc52") {
            // The user's word that the terminal takes them; tmux still needs
            // its own route.
            if tmux {
                Clipboard::Tmux
            } else {
                Clipboard::Accepts
            }
        } else if tmux {
            Clipboard::Tmux
        } else if surely_screen {
            Clipboard::Refused("GNU screen drops clipboard writes")
        } else if zellij {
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
        // Where only a sign of GNU screen speaks for it the cautious answer
        // stays: the terminal may be an xterm, which cuts rows.
        info.reflow = if modern || tmux || zellij || brand == Brand::AppleTerminal {
            Reflow::Rewraps
        } else {
            Reflow::Truncates
        };
        // Assumed unless the terminal is known not to. Over SSH none of the
        // brand variables arrive, so "unknown" is usually a modern terminal,
        // and nearly all of them honor the sequence. The exceptions matter:
        // a replay on a terminal that keeps its scrollback prints the
        // transcript a second time.
        info.clears_scrollback = !zellij && !screen;
        // Where no paste event arrives: console input records on Windows,
        // and the Linux console, which ignores bracketed paste. Elsewhere a
        // terminal that ignores it too can be named with NYM_PASTE_BURST.
        info.paste_bursts = match switch(&env, "NYM_PASTE_BURST").as_deref() {
            Some("on") => true,
            Some("off") => false,
            _ => platform == Platform::Windows || term == "linux",
        };
        info
    }
}

/// Why a terminal cannot draw the interactive session.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Unusable {
    /// `TERM` is `dumb`: it shows escape sequences as text.
    Dumb,
    /// `TERM` is empty or not set, so nothing says what the terminal takes.
    Unset,
}

/// Why this terminal cannot draw the interactive session, or `None` when
/// it can. An unset `TERM` says nothing on Windows, where no shell sets it.
#[must_use]
pub fn unusable(platform: Platform, env: impl Fn(&str) -> Option<String>) -> Option<Unusable> {
    let term = env("TERM").unwrap_or_default();
    match term.trim() {
        term if term.eq_ignore_ascii_case("dumb") => Some(Unusable::Dumb),
        "" if platform != Platform::Windows => Some(Unusable::Unset),
        _ => None,
    }
}

/// The value of an environment variable that switches something, as every
/// one of them is read: without the white space around it, in lower case.
/// `None` when it is not set or blank.
#[must_use]
pub fn switch(env: impl Fn(&str) -> Option<String>, name: &str) -> Option<String> {
    env(name)
        .map(|value| value.trim().to_ascii_lowercase())
        .filter(|value| !value.is_empty())
}

/// A [`switch`]'s value that switches something off, in the spellings the
/// Python client takes.
fn is_off(value: &str) -> bool {
    matches!(value, "0" | "false" | "no" | "off")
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
    screen: bool,
    platform: Platform,
) -> ColorDepth {
    // NO_COLOR wins over everything, as its convention requires.
    if get("NO_COLOR").is_some() {
        return ColorDepth::None;
    }
    // `CLICOLOR_FORCE` is not read: it asks for color where there would be
    // none, and only NO_COLOR and FORCE_COLOR, which outrank it, answer
    // "none" here (D161).
    if let Some(force) = switch(get, "FORCE_COLOR") {
        return match force.as_str() {
            "0" | "false" => ColorDepth::None,
            "1" | "true" => ColorDepth::Ansi16,
            "2" => ColorDepth::Ansi256,
            _ => ColorDepth::TrueColor,
        };
    }
    // GNU screen inherits the variable from the terminal around it and drops
    // the colors it promises.
    let colorterm = get("COLORTERM").unwrap_or_default();
    if (colorterm == "truecolor" || colorterm == "24bit") && !screen {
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
            detect(&[("FORCE_COLOR", "1"), ("TERM", "xterm-256color")]).color,
            ColorDepth::Ansi16,
            "the user's word on the depth, lower than the terminal's too"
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
    fn every_switch_is_read_without_its_case_or_the_space_around_it() {
        for off in ["Off", " OFF ", "off"] {
            assert!(
                !detect_on(Platform::Windows, &[("NYM_PASTE_BURST", off)]).paste_bursts,
                "{off:?}"
            );
            assert!(!detect(&[("NYMERIA_CLI_ANIMATION", off)]).animation);
            assert!(!detect(&[("NYMERIA_CLI_SYNC_OUTPUT", off)]).synchronized_output);
        }
        assert!(detect(&[("TERM", "xterm"), ("NYM_PASTE_BURST", " On")]).paste_bursts);
        for osc52 in ["OSC52", " osc52\t", "Osc52"] {
            assert_eq!(
                detect(&[("TERM_PROGRAM", "Apple_Terminal"), ("NYM_CLIPBOARD", osc52)]).clipboard,
                Clipboard::Accepts,
                "{osc52:?}"
            );
        }
        let forced = |value| detect(&[("COLORTERM", "truecolor"), ("FORCE_COLOR", value)]).color;
        assert_eq!(forced("False"), ColorDepth::None);
        assert_eq!(forced(" TRUE "), ColorDepth::Ansi16);
        assert_eq!(forced("always"), ColorDepth::TrueColor, "no value it knows");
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
    fn gnu_screen_is_a_multiplexer_whichever_way_it_shows() {
        // Screen passes on neither a link nor a 24-bit color, whatever the
        // terminal it was started from could do. It shows by its own TERM
        // (sudo drops STY) or by STY (its TERM can be configured).
        for screen in [
            &[("STY", "1234.pts-0.host"), ("TERM", "screen-256color")][..],
            &[("STY", "1234.pts-0.host"), ("TERM", "xterm-256color")][..],
            &[("TERM", "screen-256color")][..],
        ] {
            for terminal in [
                ("KITTY_WINDOW_ID", "1"),
                ("VTE_VERSION", "7600"),
                ("COLORTERM", "truecolor"),
                ("COLORTERM", "24bit"),
            ] {
                let mut vars = screen.to_vec();
                vars.push(terminal);
                let info = detect(&vars);
                assert!(info.multiplexer, "{vars:?}");
                assert!(!info.hyperlinks, "{vars:?}");
                assert_eq!(info.color, ColorDepth::Ansi256, "{vars:?}");
            }
        }
        let plain = [
            ("STY", "1234.pts-0.host"),
            ("TERM", "screen"),
            ("COLORTERM", "truecolor"),
        ];
        assert_eq!(
            detect(&plain).color,
            ColorDepth::Ansi16,
            "its TERM names no more"
        );
        let mut forced = plain.to_vec();
        forced.push(("FORCE_COLOR", "3"));
        assert_eq!(
            detect(&forced).color,
            ColorDepth::TrueColor,
            "the user's word: screen 5 can be set to pass 24-bit color"
        );
        assert_eq!(
            detect(&[
                ("TMUX", "/tmp/t,1,0"),
                ("TERM", "screen-256color"),
                ("COLORTERM", "truecolor")
            ])
            .color,
            ColorDepth::TrueColor,
            "tmux calls itself screen, and fits 24-bit color to the terminal outside"
        );
        assert_eq!(
            detect(&[("STY", "1234.pts-0.host"), ("KITTY_WINDOW_ID", "1")]).reflow,
            Reflow::Rewraps,
            "both re-wrap"
        );
        assert_eq!(
            detect(&[("STY", "1234.pts-0.host"), ("TERM", "xterm")]).reflow,
            Reflow::Truncates,
            "an xterm started from inside screen cuts rows"
        );
    }

    #[test]
    fn the_clipboard_route_is_decided_from_the_environment() {
        let refused =
            |vars: &[(&str, &str)]| matches!(detect(vars).clipboard, Clipboard::Refused(_));
        let route = |vars: &[(&str, &str)]| detect(vars).clipboard;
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
        for off in ["0", "off", "false", "no", "OFF", " No "] {
            assert!(
                !detect(&[("NYMERIA_CLI_SYNC_OUTPUT", off)]).synchronized_output,
                "{off:?}"
            );
        }
        for on in ["1", "on", "true", "yes", "auto", "", "sometimes"] {
            assert!(
                detect(&[("NYMERIA_CLI_SYNC_OUTPUT", on)]).synchronized_output,
                "{on:?}: on, auto and a typo leave the brackets on"
            );
        }
    }

    #[test]
    fn animation_can_be_switched_off_from_the_environment() {
        assert!(detect(&[]).animation);
        for off in ["0", "false", "no", "off", "Off"] {
            assert!(
                !detect(&[("NYMERIA_CLI_ANIMATION", off)]).animation,
                "{off:?}"
            );
        }
        for on in ["1", "yes", "on", ""] {
            assert!(detect(&[("NYMERIA_CLI_ANIMATION", on)]).animation, "{on:?}");
        }
    }

    #[test]
    fn clicolor_force_never_changes_the_depth_the_terminal_names() {
        for value in ["0", "1", "2", "3", "yes"] {
            let forced = |vars: &[(&str, &str)]| {
                let mut vars = vars.to_vec();
                vars.push(("CLICOLOR_FORCE", value));
                detect(&vars).color
            };
            assert_eq!(
                forced(&[("COLORTERM", "truecolor")]),
                ColorDepth::TrueColor,
                "{value}: it asks for color, not for less of it"
            );
            assert_eq!(
                forced(&[("TERM", "xterm-256color")]),
                ColorDepth::Ansi256,
                "{value}"
            );
            assert_eq!(forced(&[("TERM", "xterm")]), ColorDepth::Ansi16, "{value}");
            assert_eq!(
                forced(&[("NO_COLOR", "1"), ("COLORTERM", "truecolor")]),
                ColorDepth::None,
                "{value}: NO_COLOR still wins"
            );
            assert_eq!(
                forced(&[("FORCE_COLOR", "0"), ("COLORTERM", "truecolor")]),
                ColorDepth::None,
                "{value}: so does FORCE_COLOR"
            );
        }
    }

    #[test]
    fn the_title_is_set_where_the_terminal_takes_it() {
        assert!(detect(&[("TERM", "xterm-256color")]).title);
        assert!(detect(&[("TERM", "screen")]).title);
        for titleless in [
            "linux",
            "linux-16color",
            "eterm",
            "eterm-color",
            "dumb-emacs-ansi",
        ] {
            assert!(!detect(&[("TERM", titleless)]).title, "{titleless:?}");
        }
        assert!(
            !detect_on(
                Platform::Windows,
                &[("WT_SESSION", "1d9e"), ("TERM", "xterm-256color")]
            )
            .title,
            "the console's own title is never read back, so it is left alone"
        );
    }

    #[test]
    fn a_dumb_or_unset_term_cannot_draw_the_session() {
        let unusable = |platform, vars: &[(&str, &str)]| {
            unusable(platform, |name| {
                vars.iter()
                    .find(|(key, _)| *key == name)
                    .map(|(_, value)| (*value).to_string())
            })
        };
        assert_eq!(
            unusable(Platform::Unix, &[("TERM", "dumb")]),
            Some(Unusable::Dumb)
        );
        assert_eq!(
            unusable(Platform::Mac, &[("TERM", "DUMB ")]),
            Some(Unusable::Dumb)
        );
        assert_eq!(
            unusable(Platform::Unix, &[("TERM", "")]),
            Some(Unusable::Unset)
        );
        assert_eq!(unusable(Platform::Unix, &[]), Some(Unusable::Unset));
        assert_eq!(unusable(Platform::Unix, &[("TERM", "xterm")]), None);
        assert_eq!(
            unusable(Platform::Windows, &[]),
            None,
            "no shell there sets it"
        );
        assert_eq!(
            unusable(Platform::Windows, &[("TERM", "dumb")]),
            Some(Unusable::Dumb)
        );
    }
}
