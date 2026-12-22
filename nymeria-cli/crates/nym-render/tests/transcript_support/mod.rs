//! Helpers for the transcript, status bar and welcome tests: a theme whose
//! slots are told apart in snapshots, a row annotation that names them, and
//! the shared corpus at the repo root (`conformance/cli/`) replayed through
//! `nym-core`'s session the way its own corpus test replays it.
#![allow(dead_code, unused_imports)]

use std::time::Duration;

use nym_core::row::{Color, Row};
use nym_core::state::Session;
use nym_core::text;
use nym_core::turn::{Ending, StreamEnd, TurnStream};
use nym_render::{PlainCode, RenderCaps, RenderCtx, Theme, TranscriptCtx, TranscriptOptions};
use nym_testkit::corpus::{BASE_URL, Fixture};

#[path = "../support/rows.rs"]
mod rows;

pub use rows::texts;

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

/// [`rows::annotate`] with the slot names of [`theme`].
pub fn annotate(rows: &[Row]) -> String {
    rows::annotate(rows, color_name)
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

/// Replays `fixture` as the live client would: the user's message echoed,
/// each payload reduced, then whatever the protocol does once the body
/// ended. `step` runs after the echo and after every reduced payload, with
/// the client clock.
pub fn replay(fixture: &Fixture, mut step: impl FnMut(&Session, Duration)) -> Session {
    let thread_id = fixture.request("thread_id");
    let mut session = Session::new(Some(thread_id.to_owned()));
    let _ = session.start_turn(fixture.request("message"), Vec::new(), Duration::ZERO);
    step(&session, Duration::ZERO);
    let mut protocol = TurnStream::new(thread_id);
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
            let lost = protocol.turn_lost(BASE_URL, "chat stream ended without a terminal event");
            let _ = session.apply(&lost, clock);
        }
    }
    step(&session, clock);
    session
}
