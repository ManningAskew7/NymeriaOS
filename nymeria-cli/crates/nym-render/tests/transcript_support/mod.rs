//! Helpers for the transcript, status bar and welcome tests: a theme whose
//! slots are told apart in snapshots, a row annotation that names them, and
//! the shared corpus at the repo root (`conformance/cli/`) replayed through
//! `nym-core`'s session the way its own corpus test replays it.
#![allow(dead_code)]

use std::fmt::Write as _;
use std::path::{Path, PathBuf};
use std::time::Duration;

use nym_core::row::{Attrs, Color, Row, Span};
use nym_core::state::Session;
use nym_core::text;
use nym_core::turn::{Ending, StreamEnd, TurnStream};
use nym_render::{PlainCode, RenderCaps, RenderCtx, Theme, TranscriptCtx, TranscriptOptions};
use serde_json::Value;

/// Every slot its own color, so an annotation can name it.
pub fn theme() -> Theme {
    let slot = Color::Indexed;
    Theme {
        heading: slot(100),
        separator: slot(101),
        code_inline: slot(102),
        diagnostic: slot(103),
        thinking: slot(104),
        artifact: slot(105),
        status_fg: slot(106),
        status_accent: slot(107),
        spinner: slot(108),
        prompt: slot(109),
        prompt_busy: slot(110),
        prompt_error: slot(117),
        user_text: slot(111),
        assistant_header: slot(112),
        tool: slot(113),
        tool_icon: slot(114),
        error: slot(115),
        success: slot(118),
        warning: slot(119),
        tag_form: slot(120),
        tag_args: slot(121),
        input_border: slot(116),
    }
}

const SLOTS: [&str; 22] = [
    "heading", "sep", "code", "diag", "thinking", "artifact", "status", "accent", "spinner",
    "prompt", "busy", "user", "header", "tool", "icon", "error", "border", "perror", "success",
    "warning", "form", "args",
];

fn color_name(color: Color) -> String {
    match color {
        Color::Indexed(index @ 100..=121) => SLOTS[usize::from(index - 100)].to_owned(),
        // The welcome panel's fixed colors (Rich `white`, `grey37`, `grey70`).
        Color::Indexed(7) => "white".to_owned(),
        Color::Indexed(59) => "grey37".to_owned(),
        Color::Indexed(249) => "grey70".to_owned(),
        Color::Indexed(index) => format!("i{index}"),
        Color::Rgb(r, g, b) => format!("#{r:02x}{g:02x}{b:02x}"),
        Color::Default => String::new(),
    }
}

fn style_tag(span: &Span) -> Option<String> {
    let mut parts = Vec::new();
    if span.style.fg != Color::Default {
        parts.push(color_name(span.style.fg));
    }
    for (attr, name) in [
        (Attrs::BOLD, "b"),
        (Attrs::ITALIC, "i"),
        (Attrs::STRIKE, "s"),
        (Attrs::UNDERLINE, "u"),
        (Attrs::DIM, "d"),
    ] {
        if span.style.attrs.contains(attr) {
            parts.push(name.to_owned());
        }
    }
    if span.style.bg != Color::Default {
        parts.push(format!("on {}", color_name(span.style.bg)));
    }
    if let Some(link) = &span.link {
        parts.push(format!("->{link}"));
    }
    (!parts.is_empty()).then(|| parts.join(","))
}

/// Rows as reviewable text: `|` starts a row that ends in a line break, `~`
/// one that soft-wraps into the next. Styled runs show as `[style:text]`
/// (slot names from [`theme`], `on <slot>` for a background); whitespace-only
/// runs are left plain unless a background shows them.
pub fn annotate(rows: &[Row]) -> String {
    let mut out = String::new();
    for row in rows {
        out.push(if row.soft_wrap { '~' } else { '|' });
        for span in &row.spans {
            match style_tag(span) {
                Some(tag) if !span.text.trim().is_empty() || span.style.bg != Color::Default => {
                    let _ = write!(out, "[{tag}:{}]", span.text);
                }
                _ => out.push_str(&span.text),
            }
        }
        out.push('\n');
    }
    out
}

pub fn texts(rows: &[Row]) -> Vec<String> {
    rows.iter().map(Row::text).collect()
}

pub const UNICODE: RenderCaps = RenderCaps {
    unicode: true,
    hyperlinks: false,
    color: true,
};
pub const ASCII: RenderCaps = RenderCaps {
    unicode: false,
    hyperlinks: false,
    color: true,
};

pub fn render_ctx(width: usize, theme: &Theme, caps: RenderCaps) -> RenderCtx<'_> {
    RenderCtx {
        width,
        theme,
        caps,
        highlighter: &PlainCode,
    }
}

pub fn transcript_ctx<'a>(
    width: usize,
    theme: &'a Theme,
    caps: RenderCaps,
    options: &'a TranscriptOptions,
    now: Option<Duration>,
) -> TranscriptCtx<'a> {
    TranscriptCtx {
        render: render_ctx(width, theme, caps),
        options,
        now,
    }
}

/// The row rules every rendered row keeps (R1, EB20): never wider than the
/// width (a character wider than the terminal gets a row of its own, as
/// `nym_core::row::soft_wrap_line` lays it out), no trailing space (a
/// soft-wrapped row continues on the next, so a space at its end is inside
/// the line), nothing a terminal would act on in any span, and a
/// soft-wrapped row fills its width.
pub fn check_rows(rows: &[Row], width: usize, what: &str) {
    for (index, row) in rows.iter().enumerate() {
        let shown = row.text();
        assert!(
            row.width() <= width.max(1) || text::graphemes(&shown).count() == 1,
            "{what}: row {index} is {} wide at width {width}: {shown:?}",
            row.width()
        );
        assert!(
            row.soft_wrap || !shown.ends_with(char::is_whitespace),
            "{what}: row {index} ends in whitespace: {shown:?}"
        );
        for span in &row.spans {
            assert!(
                !span
                    .text
                    .chars()
                    .any(|c| text::is_unsafe_char(c) || c == '\n' || c == '\t'),
                "{what}: row {index} carries a control or unsafe character: {:?}",
                span.text
            );
        }
        if row.soft_wrap {
            assert!(
                row.width() + 1 >= width,
                "{what}: soft-wrapped row {index} does not fill the width: {shown:?}"
            );
        }
    }
}

// ----- the shared corpus ------------------------------------------------- //

pub struct Fixture {
    pub id: String,
    pub thread_id: String,
    pub message: String,
    pub lines: Vec<Line>,
    pub history: Option<Value>,
}

pub struct Line {
    pub delay_ms: u64,
    /// The payload bytes exactly as the server sent them.
    pub payload: String,
}

fn streams_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../conformance/cli/streams")
}

fn read_json(path: &Path) -> Value {
    let text =
        std::fs::read_to_string(path).unwrap_or_else(|error| panic!("{}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

/// `{"delay_ms":N,"data":<payload>}` with `data` last (the corpus README).
fn stream_line(text: &str) -> Line {
    let wrapper: Value =
        serde_json::from_str(text).unwrap_or_else(|error| panic!("bad line {text}: {error}"));
    let start = text.find("\"data\":").expect("a data key") + "\"data\":".len();
    Line {
        delay_ms: wrapper.get("delay_ms").and_then(Value::as_u64).unwrap_or(0),
        payload: text[start..text.len() - 1].to_owned(),
    }
}

/// Every fixture, sorted by directory name.
pub fn fixtures() -> Vec<Fixture> {
    let mut dirs: Vec<PathBuf> = std::fs::read_dir(streams_dir())
        .expect("the corpus at conformance/cli/streams")
        .map(|entry| entry.expect("a directory entry").path())
        .filter(|path| path.join("meta.json").is_file())
        .collect();
    dirs.sort();
    dirs.iter()
        .map(|dir| {
            let meta = read_json(&dir.join("meta.json"));
            let body = &meta["request"]["body"];
            let stream = std::fs::read_to_string(dir.join("stream.jsonl")).expect("stream.jsonl");
            let history = dir.join("history.json");
            Fixture {
                id: meta["id"].as_str().expect("an id").to_owned(),
                thread_id: body["thread_id"].as_str().expect("a thread id").to_owned(),
                message: body["message"].as_str().expect("a message").to_owned(),
                lines: stream
                    .split('\n')
                    .filter(|line| !line.is_empty())
                    .map(stream_line)
                    .collect(),
                history: history.is_file().then(|| read_json(&history)),
            }
        })
        .collect()
}

/// Replays `fixture` as the live client would: the user's message echoed,
/// each payload reduced, then whatever the protocol does once the body
/// ended. `step` runs after the echo and after every reduced payload, with
/// the client clock.
pub fn replay(fixture: &Fixture, mut step: impl FnMut(&Session, Duration)) -> Session {
    let mut session = Session::new(Some(fixture.thread_id.clone()));
    let _ = session.start_turn(&fixture.message, Vec::new(), Duration::ZERO);
    step(&session, Duration::ZERO);
    let mut protocol = TurnStream::new(&fixture.thread_id);
    let mut clock = Duration::ZERO;
    for line in &fixture.lines {
        clock += Duration::from_millis(line.delay_ms);
        if let Some(parsed) = protocol.accept(&line.payload) {
            let _ = session.apply(&parsed, clock);
            step(&session, clock);
        }
    }
    match protocol.finish(StreamEnd::Clean) {
        Ending::Finished => {}
        Ending::LocalDone(done) => {
            let _ = session.apply(&done, clock);
        }
        Ending::Recover { .. } => {
            let lost = protocol.turn_lost(
                "http://conformance.invalid",
                "chat stream ended without a terminal event",
            );
            let _ = session.apply(&lost, clock);
        }
    }
    step(&session, clock);
    session
}
