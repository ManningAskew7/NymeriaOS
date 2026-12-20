//! Rows to bytes: colors, attributes, hyperlinks and clipping.
//!
//! Every encoded row starts in the default style and ends in the default
//! style, so a row can be written anywhere and a line break after it never
//! carries a background color onto the next line.

use std::fmt::Write as _;

use nym_core::row::{Attrs, Color, Row, Span, Style};
use nym_core::text;

use crate::caps::{Clipboard, ColorDepth, TerminalInfo};

/// Resets colors and attributes.
pub const SGR_RESET: &str = "\x1b[0m";
/// Opens a hyperlink; the target follows, then [`LINK_END`].
const LINK_START: &str = "\x1b]8;;";
/// String terminator.
const LINK_END: &str = "\x1b\\";

/// A row as bytes, with what is known about the space it takes.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Encoded {
    /// The bytes to write. They start and end in the default style.
    pub text: String,
    /// A lower bound on the columns the terminal counts as occupied: up to
    /// the last cell that is not a blank in the default style, with every
    /// multi-character cluster (an emoji sequence, a letter with combining
    /// marks) counted as one column, because terminals disagree on those.
    ///
    /// The engine uses it to estimate how many rows a line takes after the
    /// window narrows. A bound that is too low leaves a stale row behind; one
    /// that is too high would erase committed text, so it must never be that.
    pub extent: usize,
}

/// Encodes a row. With `max_width` the row is clipped to that many columns on
/// a grapheme boundary, which is how a live row is kept to one physical row.
#[must_use]
pub fn encode_row(row: &Row, max_width: Option<usize>, info: &TerminalInfo) -> Encoded {
    let mut out = String::new();
    let mut remaining = max_width;
    let mut style = Style::default();
    let mut link: Option<&str> = None;
    // Columns written so far (lower bound), and the same up to the last cell
    // a terminal would not trim when it re-wraps.
    let mut written = 0;
    let mut extent = 0;

    for span in &row.spans {
        let mut piece = clean(&span.text);
        if let Some(room) = remaining {
            let (fitting, used) = text::prefix_fitting(&piece, room);
            if fitting.len() < piece.len() {
                piece = fitting.to_string().into();
            }
            remaining = Some(room - used);
        }
        if piece.is_empty() {
            continue;
        }

        let wanted_link = span_link(span, info);
        if wanted_link != link {
            if link.is_some() {
                out.push_str(LINK_START);
                out.push_str(LINK_END);
            }
            if let Some(target) = wanted_link {
                out.push_str(LINK_START);
                out.push_str(target);
                out.push_str(LINK_END);
            }
            link = wanted_link;
        }
        if span.style != style {
            push_sgr(&mut out, span.style, info.color);
            style = span.style;
        }
        out.push_str(&piece);

        // A blank only counts as content when its style makes it visible.
        let visible_blank = span.style.bg != Color::Default
            || span.style.attrs.contains(Attrs::REVERSE)
            || span.style.attrs.contains(Attrs::UNDERLINE)
            || span.style.attrs.contains(Attrs::STRIKE);
        for grapheme in text::graphemes(&piece) {
            let cells = text::grapheme_width(grapheme);
            written += if grapheme.chars().nth(1).is_some() {
                cells.min(1)
            } else {
                cells
            };
            if grapheme != " " || visible_blank {
                extent = written;
            }
        }
    }

    if link.is_some() {
        out.push_str(LINK_START);
        out.push_str(LINK_END);
    }
    if !style.is_plain() {
        out.push_str(SGR_RESET);
    }
    Encoded { text: out, extent }
}

/// The hyperlink target to emit for a span, if any.
fn span_link<'a>(span: &'a Span, info: &TerminalInfo) -> Option<&'a str> {
    let target = span.link.as_deref()?;
    (info.hyperlinks && text::is_safe_link_target(target)).then_some(target)
}

/// Drops every character that must not reach the terminal: all control
/// characters (a row holds no tab or line feed by the time it is encoded) and
/// the invisible and bidirectional characters [`text::is_unsafe_char`]
/// rejects. The renderer sanitizes text already; this is the last line of
/// defense, so that a renderer bug cannot put an escape byte or a
/// direction override from server or model text on the terminal.
fn clean(text: &str) -> std::borrow::Cow<'_, str> {
    let unsafe_char = |c: char| c.is_control() || text::is_unsafe_char(c);
    if text.chars().any(unsafe_char) {
        text.chars()
            .filter(|c| !unsafe_char(*c))
            .collect::<String>()
            .into()
    } else {
        text.into()
    }
}

/// The bytes that put `text` on the clipboard (OSC 52, the `c` selection,
/// base64), for the route the environment named: plain, or inside tmux
/// plain and then wrapped for its passthrough (every escape doubled), so
/// either of tmux's settings lets it through. `None` for a refused route.
/// Neither form moves the cursor or prints anything.
#[must_use]
pub fn clipboard_write(text: &str, route: Clipboard) -> Option<String> {
    let sequence = format!("\x1b]52;c;{}\x07", base64(text.as_bytes()));
    match route {
        Clipboard::Accepts | Clipboard::Unknown => Some(sequence),
        Clipboard::Tmux => Some(format!(
            "{sequence}\x1bPtmux;{}\x1b\\",
            sequence.replace('\x1b', "\x1b\x1b")
        )),
        Clipboard::Refused(_) => None,
    }
}

/// Standard base64 with padding (RFC 4648), which OSC 52 carries.
fn base64(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for chunk in bytes.chunks(3) {
        let group = chunk.iter().enumerate().fold(0_u32, |group, (at, byte)| {
            group | u32::from(*byte) << (16 - 8 * at)
        });
        for at in 0..4 {
            if at <= chunk.len() {
                out.push(char::from(ALPHABET[(group >> (18 - 6 * at)) as usize & 63]));
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// Writes the full style as one sequence, starting from a reset. Emitting the
/// whole style each time keeps the encoder free of "what was set before"
/// bugs at the cost of a few bytes.
fn push_sgr(out: &mut String, style: Style, depth: ColorDepth) {
    out.push_str("\x1b[0");
    for (attr, code) in [
        (Attrs::BOLD, 1),
        (Attrs::DIM, 2),
        (Attrs::ITALIC, 3),
        (Attrs::UNDERLINE, 4),
        (Attrs::REVERSE, 7),
        (Attrs::STRIKE, 9),
    ] {
        if style.attrs.contains(attr) {
            let _ = write!(out, ";{code}");
        }
    }
    push_color(out, style.fg, depth, false);
    push_color(out, style.bg, depth, true);
    out.push('m');
}

fn push_color(out: &mut String, color: Color, depth: ColorDepth, background: bool) {
    if depth == ColorDepth::None {
        return;
    }
    let reduced = match (color, depth) {
        (Color::Default, _) => return,
        (Color::Rgb(r, g, b), ColorDepth::Ansi256) => Color::Indexed(rgb_to_256(r, g, b)),
        (Color::Rgb(r, g, b), ColorDepth::Ansi16) => Color::Indexed(rgb_to_16(r, g, b)),
        (Color::Indexed(index), ColorDepth::Ansi16) if index >= 16 => {
            let (r, g, b) = indexed_to_rgb(index);
            Color::Indexed(rgb_to_16(r, g, b))
        }
        (other, _) => other,
    };
    match reduced {
        Color::Default => {}
        Color::Indexed(index) if index < 8 => {
            let base = if background { 40 } else { 30 };
            let _ = write!(out, ";{}", base + u16::from(index));
        }
        Color::Indexed(index) if index < 16 => {
            let base = if background { 100 } else { 90 };
            let _ = write!(out, ";{}", base + u16::from(index - 8));
        }
        Color::Indexed(index) => {
            let _ = write!(out, ";{};5;{index}", if background { 48 } else { 38 });
        }
        Color::Rgb(r, g, b) => {
            let _ = write!(out, ";{};2;{r};{g};{b}", if background { 48 } else { 38 });
        }
    }
}

/// The six intensity levels of the 256-color cube.
const CUBE: [u8; 6] = [0, 95, 135, 175, 215, 255];

/// The xterm default values of the 16 ANSI colors, used only to pick the
/// nearest one; the user's palette decides how it actually looks.
const ANSI16: [(u8, u8, u8); 16] = [
    (0, 0, 0),
    (205, 0, 0),
    (0, 205, 0),
    (205, 205, 0),
    (0, 0, 238),
    (205, 0, 205),
    (0, 205, 205),
    (229, 229, 229),
    (127, 127, 127),
    (255, 0, 0),
    (0, 255, 0),
    (255, 255, 0),
    (92, 92, 255),
    (255, 0, 255),
    (0, 255, 255),
    (255, 255, 255),
];

fn distance(a: (u8, u8, u8), b: (u8, u8, u8)) -> u32 {
    let d = |x: u8, y: u8| u32::from(x.abs_diff(y)).pow(2);
    d(a.0, b.0) + d(a.1, b.1) + d(a.2, b.2)
}

fn nearest_cube_level(value: u8) -> u8 {
    let mut best = 0;
    for (index, level) in CUBE.iter().enumerate() {
        if value.abs_diff(*level) < value.abs_diff(CUBE[best]) {
            best = index;
        }
    }
    u8::try_from(best).expect("cube index fits u8")
}

/// The nearest of the 240 fixed colors (cube and gray ramp). The first 16 are
/// skipped because the user's palette may have redefined them.
fn rgb_to_256(r: u8, g: u8, b: u8) -> u8 {
    let (cr, cg, cb) = (
        nearest_cube_level(r),
        nearest_cube_level(g),
        nearest_cube_level(b),
    );
    let cube_index = 16 + 36 * cr + 6 * cg + cb;
    let cube_color = (CUBE[cr as usize], CUBE[cg as usize], CUBE[cb as usize]);

    let average = (u16::from(r) + u16::from(g) + u16::from(b)) / 3;
    let gray_step = u8::try_from(((average.saturating_sub(8)) + 5) / 10)
        .unwrap_or(23)
        .min(23);
    let gray_value = 8 + 10 * gray_step;
    let gray_color = (gray_value, gray_value, gray_value);

    if distance((r, g, b), gray_color) < distance((r, g, b), cube_color) {
        232 + gray_step
    } else {
        cube_index
    }
}

fn rgb_to_16(r: u8, g: u8, b: u8) -> u8 {
    let mut best = 0;
    for (index, color) in ANSI16.iter().enumerate() {
        if distance((r, g, b), *color) < distance((r, g, b), ANSI16[best]) {
            best = index;
        }
    }
    u8::try_from(best).expect("ansi index fits u8")
}

fn indexed_to_rgb(index: u8) -> (u8, u8, u8) {
    match index {
        0..=15 => ANSI16[index as usize],
        16..=231 => {
            let offset = index - 16;
            (
                CUBE[(offset / 36) as usize],
                CUBE[((offset / 6) % 6) as usize],
                CUBE[(offset % 6) as usize],
            )
        }
        _ => {
            let value = 8 + 10 * (index - 232);
            (value, value, value)
        }
    }
}

#[cfg(test)]
mod tests {

    #[test]
    fn base64_matches_the_standard_vectors() {
        for (plain, encoded) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foo", "Zm9v"),
            ("foob", "Zm9vYg=="),
            ("fooba", "Zm9vYmE="),
            ("foobar", "Zm9vYmFy"),
        ] {
            assert_eq!(base64(plain.as_bytes()), encoded, "{plain}");
        }
        assert_eq!(base64(&[0xff, 0xfe, 0x00]), "//4A");
    }

    #[test]
    fn a_clipboard_write_follows_its_route() {
        let plain = "\x1b]52;c;aMOp\x07";
        assert_eq!(
            clipboard_write("hé", Clipboard::Accepts).as_deref(),
            Some(plain)
        );
        assert_eq!(
            clipboard_write("hé", Clipboard::Unknown).as_deref(),
            Some(plain)
        );
        assert_eq!(
            clipboard_write("hé", Clipboard::Tmux).as_deref(),
            Some("\x1b]52;c;aMOp\x07\x1bPtmux;\x1b\x1b]52;c;aMOp\x07\x1b\\")
        );
        assert_eq!(clipboard_write("hé", Clipboard::Refused("no")), None);
    }
    use std::sync::Arc;

    use super::*;

    fn info(depth: ColorDepth) -> TerminalInfo {
        TerminalInfo {
            color: depth,
            ..TerminalInfo::modern()
        }
    }

    fn red_bold() -> Style {
        Style::fg(Color::Rgb(255, 0, 0)).attr(Attrs::BOLD)
    }

    #[test]
    fn plain_text_is_written_as_is() {
        assert_eq!(
            encode_row(&Row::plain("hello"), None, &info(ColorDepth::TrueColor)).text,
            "hello"
        );
        assert_eq!(
            encode_row(&Row::blank(), None, &info(ColorDepth::TrueColor)).text,
            ""
        );
    }

    #[test]
    fn styled_row_ends_in_the_default_style() {
        let row = Row::from_spans(vec![Span::styled("hot", red_bold()), Span::plain(" cold")]);
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::TrueColor)).text,
            "\x1b[0;1;38;2;255;0;0mhot\x1b[0m cold"
        );
        let row = Row::from_spans(vec![Span::styled("hot", red_bold())]);
        assert!(
            encode_row(&row, None, &info(ColorDepth::TrueColor))
                .text
                .ends_with("hot\x1b[0m")
        );
    }

    #[test]
    fn colors_reduce_to_the_terminal_depth() {
        let row = Row::from_spans(vec![Span::styled("x", red_bold())]);
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::Ansi256)).text,
            "\x1b[0;1;38;5;196mx\x1b[0m"
        );
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::Ansi16)).text,
            "\x1b[0;1;91mx\x1b[0m"
        );
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::None)).text,
            "\x1b[0;1mx\x1b[0m",
            "without color the attribute survives"
        );
    }

    #[test]
    fn indexed_and_background_colors_use_the_right_codes() {
        let style = Style::fg(Color::Indexed(4)).on(Color::Indexed(12));
        let row = Row::from_spans(vec![Span::styled("x", style)]);
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::Ansi16)).text,
            "\x1b[0;34;104mx\x1b[0m"
        );
        let style = Style::fg(Color::Indexed(208)).on(Color::Rgb(0, 0, 0));
        let row = Row::from_spans(vec![Span::styled("x", style)]);
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::TrueColor)).text,
            "\x1b[0;38;5;208;48;2;0;0;0mx\x1b[0m"
        );
    }

    #[test]
    fn gray_maps_to_the_gray_ramp_not_the_cube() {
        assert_eq!(rgb_to_256(128, 128, 128), 244);
        assert_eq!(rgb_to_256(0, 0, 0), 16);
        assert_eq!(rgb_to_256(255, 255, 255), 231);
        assert_eq!(rgb_to_16(250, 250, 250), 15);
    }

    #[test]
    fn clipping_stops_on_a_grapheme_boundary_and_keeps_the_reset() {
        let row = Row::from_spans(vec![Span::plain("ab"), Span::styled("日本語", red_bold())]);
        assert_eq!(
            encode_row(&row, Some(5), &info(ColorDepth::Ansi16)).text,
            "ab\x1b[0;1;91m日\x1b[0m",
            "the second wide cell would need column six"
        );
        assert_eq!(
            encode_row(&row, Some(2), &info(ColorDepth::Ansi16)).text,
            "ab"
        );
        assert_eq!(
            encode_row(&row, Some(0), &info(ColorDepth::Ansi16)).text,
            ""
        );
    }

    #[test]
    fn extent_is_a_lower_bound_on_the_occupied_columns() {
        let extent = |row: &Row, max| encode_row(row, max, &info(ColorDepth::TrueColor)).extent;
        assert_eq!(extent(&Row::plain("hello"), None), 5);
        assert_eq!(
            extent(&Row::plain("ab   "), None),
            2,
            "trailing blanks may be trimmed"
        );
        assert_eq!(
            extent(&Row::plain("a  b"), None),
            4,
            "inner blanks are content"
        );
        assert_eq!(extent(&Row::blank(), None), 0);
        assert_eq!(extent(&Row::plain("日本語"), None), 6);
        assert_eq!(
            extent(&Row::plain("日本語日本語"), Some(7)),
            6,
            "what was written after clipping, not what was asked for"
        );
        assert_eq!(
            extent(&Row::plain("ab\u{263A}\u{FE0F}"), None),
            3,
            "an emoji with a variation selector may be one column on the terminal"
        );
        let highlighted = Style::default().on(Color::Indexed(4));
        let row = Row::from_spans(vec![Span::plain("x"), Span::styled("  ", highlighted)]);
        assert_eq!(
            extent(&row, None),
            3,
            "a blank with a background is visible"
        );
    }

    #[test]
    fn control_characters_never_reach_the_output() {
        let row = Row::plain("a\x1b[2Jb\x07c\r\nd\u{9b}e");
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::TrueColor)).text,
            "a[2Jbcde"
        );
    }

    #[test]
    fn invisible_and_bidi_characters_never_reach_the_output() {
        // A renderer bug must not be able to put these on the terminal: an
        // override reorders what the user reads, a tab or a line feed moves
        // the cursor off the row the engine counted.
        let row = Row::plain("a\u{202E}b\u{2066}c\u{200B}d\u{E0041}e\tf\ng");
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::TrueColor)).text,
            "abcdefg"
        );
        // Joiners and direction marks that scripts and emoji need stay.
        let kept = "\u{645}\u{6CC}\u{200C}\u{62E} \u{1F468}\u{200D}\u{1F469} x\u{200F}y";
        assert_eq!(
            encode_row(&Row::plain(kept), None, &info(ColorDepth::TrueColor)).text,
            kept
        );
    }

    #[test]
    fn hyperlinks_wrap_the_span_and_close_before_the_row_ends() {
        let link: Arc<str> = Arc::from("https://example.com");
        let row = Row::from_spans(vec![
            Span {
                text: "site".into(),
                style: Style::default(),
                link: Some(link),
            },
            Span::plain(" after"),
        ]);
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::TrueColor)).text,
            "\x1b]8;;https://example.com\x1b\\site\x1b]8;;\x1b\\ after"
        );
    }

    #[test]
    fn unsafe_or_unsupported_links_are_written_as_plain_text() {
        let unsafe_link: Arc<str> = Arc::from("file:///etc/passwd");
        let row = Row::from_spans(vec![Span {
            text: "x".into(),
            style: Style::default(),
            link: Some(unsafe_link),
        }]);
        assert_eq!(
            encode_row(&row, None, &info(ColorDepth::TrueColor)).text,
            "x"
        );

        let good: Arc<str> = Arc::from("https://example.com");
        let row = Row::from_spans(vec![Span {
            text: "x".into(),
            style: Style::default(),
            link: Some(good),
        }]);
        let no_links = TerminalInfo {
            hyperlinks: false,
            ..TerminalInfo::modern()
        };
        assert_eq!(encode_row(&row, None, &no_links).text, "x");
    }
}
