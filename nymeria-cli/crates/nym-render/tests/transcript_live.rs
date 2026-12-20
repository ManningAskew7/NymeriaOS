//! EB19, row half: what a live session prints equals what rendering the
//! same entries from data gives, at every width tested; and a thread
//! resumed from its stored history renders the same rows, apart from
//! exactly what the corpus README says history cannot give back.
//!
//! Every fixture of the shared corpus (`conformance/cli/streams/`) is
//! replayed through `nym-core`'s session, a frame taken after every payload
//! with its rows committed as the terminal would print them.

mod transcript_support;

use std::time::Duration;

use nym_core::history::session_from_history;
use nym_core::row::Row;
use nym_core::state::{AssistantMessage, Entry, MessageStatus, Phase, Session, Step};
use nym_render::{RenderCtx, TranscriptCtx, TranscriptOptions, TranscriptView, render_transcript};
use transcript_support::{
    ASCII, UNICODE, annotate, fixtures, replay, texts, theme, transcript_ctx,
};

const WIDTHS: [usize; 8] = [1, 9, 20, 40, 63, 80, 120, 200];

fn assert_rows(actual: &[Row], expected: &[Row], what: &str) {
    if actual != expected {
        panic!(
            "{what}\n--- live ---\n{}--- from data ---\n{}",
            annotate(actual),
            annotate(expected)
        );
    }
}

/// The rows a live session printed for `fixture` (committed rows in order,
/// then the live region as the last frame left it), checking after every
/// frame that printed rows plus the live region equal the data render of
/// the entries at that moment.
fn live_rows(
    fixture: &transcript_support::Fixture,
    width: usize,
    caps: nym_render::RenderCaps,
    options: &TranscriptOptions,
) -> (Vec<Row>, Session) {
    let theme = theme();
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    let mut live: Vec<Row> = Vec::new();
    let mut frames = 0;
    let session = replay(fixture, |session, now| {
        let ctx = transcript_ctx(width, &theme, caps, options, Some(now));
        let settled = session.settled_len();
        let frame = view.frame(&session.transcript, settled, &ctx);
        printed.extend(frame.committed);
        live = frame.live;
        frames += 1;
        let shown: Vec<Row> = printed.iter().chain(&live).cloned().collect();
        assert_rows(
            &shown,
            &render_transcript(&session.transcript, settled, &ctx),
            &format!(
                "{} at width {width} ({caps:?}, verbose {}), frame {frames}",
                fixture.id, options.verbose
            ),
        );
    });
    printed.extend(live);
    (printed, session)
}

#[test]
fn every_frame_of_every_fixture_equals_the_render_from_data() {
    for fixture in fixtures() {
        for width in WIDTHS {
            for caps in [UNICODE, ASCII] {
                for verbose in [false, true] {
                    let options = TranscriptOptions {
                        verbose,
                        ..TranscriptOptions::default()
                    };
                    live_rows(&fixture, width, caps, &options);
                }
            }
        }
    }
}

#[test]
fn a_settled_transcript_leaves_nothing_in_the_live_region() {
    // Once the reducer settled every entry, everything was printed into
    // scrollback and the live region is empty.
    let theme = theme();
    let options = TranscriptOptions::default();
    for fixture in fixtures() {
        let mut view = TranscriptView::new();
        let mut last = None;
        let session = replay(&fixture, |session, now| {
            let ctx = transcript_ctx(80, &theme, UNICODE, &options, Some(now));
            last = Some(
                view.frame(&session.transcript, session.settled_len(), &ctx)
                    .live,
            );
        });
        if session.settled_len() == session.transcript.len() {
            assert_eq!(
                last.as_deref(),
                Some(&[][..]),
                "{}: rows left provisional after the turn settled",
                fixture.id
            );
        }
    }
}

fn history_rows(
    fixture: &transcript_support::Fixture,
    width: usize,
    caps: nym_render::RenderCaps,
) -> Vec<Row> {
    let theme = theme();
    let options = TranscriptOptions::default();
    let history = fixture.history.as_ref().expect("a history");
    let session = session_from_history(history, Some(&fixture.thread_id));
    let ctx = transcript_ctx(width, &theme, caps, &options, None);
    render_transcript(&session.transcript, session.settled_len(), &ctx)
}

fn fixture(id: &str) -> transcript_support::Fixture {
    fixtures()
        .into_iter()
        .find(|fixture| fixture.id == id)
        .unwrap_or_else(|| panic!("no fixture {id}"))
}

/// The live rows with the end-of-turn summary (a blank row and the
/// summary line) taken off the end; history keeps no summary.
fn without_summary(mut rows: Vec<Row>, caps: nym_render::RenderCaps) -> Vec<Row> {
    let glyph = if caps.unicode { "❋" } else { "*" };
    let summary = rows.pop().expect("a summary row");
    assert!(
        summary.text().starts_with(glyph),
        "the live turn ends in its summary line: {:?}",
        summary.text()
    );
    assert_eq!(
        rows.pop(),
        Some(Row::blank()),
        "a blank row before the summary"
    );
    rows
}

#[test]
fn a_resumed_plain_reply_shows_what_the_live_session_printed() {
    let fixture = fixture("resume-plain-reply");
    for width in WIDTHS {
        for caps in [UNICODE, ASCII] {
            let (live, _) = live_rows(&fixture, width, caps, &TranscriptOptions::default());
            assert_rows(
                &history_rows(&fixture, width, caps),
                &without_summary(live, caps),
                &format!("resume-plain-reply at width {width}"),
            );
        }
    }
}

#[test]
fn a_resumed_tool_turn_differs_only_in_the_stored_tool_duration() {
    // The corpus README: the stored duration is 119 ms against the 117 ms
    // streamed. Nothing else may differ.
    let fixture = fixture("resume-thinking-tool");
    for width in WIDTHS {
        for caps in [UNICODE, ASCII] {
            for verbose in [false, true] {
                let options = TranscriptOptions {
                    verbose,
                    ..TranscriptOptions::default()
                };
                let (live, _) = live_rows(&fixture, width, caps, &options);
                let live = without_summary(live, caps);
                let theme = theme();
                let history = fixture.history.as_ref().expect("a history");
                let session = session_from_history(history, Some(&fixture.thread_id));
                let ctx = transcript_ctx(width, &theme, caps, &options, None);
                let resumed = render_transcript(&session.transcript, session.settled_len(), &ctx);
                let what = format!("resume-thinking-tool at width {width}, verbose {verbose}");
                assert_eq!(resumed.len(), live.len(), "{what}: row counts differ");
                let differing: Vec<usize> = (0..live.len())
                    .filter(|&index| resumed[index] != live[index])
                    .collect();
                let streamed_duration_shown = live.iter().any(|row| row.text().contains("117ms"));
                assert_eq!(
                    differing.len(),
                    usize::from(streamed_duration_shown),
                    "{what}: rows {differing:?} differ\n{}\n{}",
                    annotate(&live),
                    annotate(&resumed)
                );
                for index in differing {
                    let mut stored = resumed[index].clone();
                    for span in &mut stored.spans {
                        span.text = span.text.replace("119ms", "117ms");
                    }
                    assert_eq!(
                        stored, live[index],
                        "{what}: row {index} differs beyond the duration"
                    );
                }
            }
        }
    }
}

#[test]
fn a_resumed_stopped_turn_lacks_only_the_partial_reply_and_the_stop() {
    // The corpus README: history keeps the user's message and nothing of a
    // stopped reply; the live session showed the partial reply and the stop.
    let fixture = fixture("resume-stopped");
    for width in WIDTHS {
        for caps in [UNICODE, ASCII] {
            let (live, session) = live_rows(&fixture, width, caps, &TranscriptOptions::default());
            let resumed = history_rows(&fixture, width, caps);
            let what = format!("resume-stopped at width {width}");
            assert_eq!(
                live[..resumed.len()],
                resumed[..],
                "{what}: the user echo differs"
            );
            let kinds: Vec<&str> = session.transcript[1..]
                .iter()
                .map(|entry| match entry {
                    Entry::Assistant(_) => "reply",
                    Entry::Notice(_) => "notice",
                    Entry::TurnSummary(_) => "summary",
                    Entry::User(_) => "user",
                    Entry::Command(_) => "command",
                })
                .collect();
            assert_eq!(kinds, ["reply", "notice", "summary"], "{what}");
            let rest: Vec<String> = live[resumed.len()..].iter().map(Row::text).collect();
            if width >= 20 {
                assert!(
                    rest.iter().any(|row| row.contains("one")),
                    "{what}: the partial reply shows live: {rest:?}"
                );
                assert!(
                    rest.iter().any(|row| row.contains("Stopped")),
                    "{what}: the stop shows live: {rest:?}"
                );
                assert!(
                    rest.last().is_some_and(|row| row.contains("stopped after")),
                    "{what}: the summary says the turn stopped: {rest:?}"
                );
            }
        }
    }
}

/// How the app replays a resumed thread: one fresh view, one frame over
/// the loaded history, its committed rows printed. Everything is settled,
/// so nothing is left in the live region.
#[test]
fn a_resumed_history_is_committed_whole_in_its_first_frame() {
    let theme = theme();
    let options = TranscriptOptions::default();
    for fixture in fixtures() {
        let Some(history) = fixture.history.as_ref() else {
            continue;
        };
        let session = session_from_history(history, Some(&fixture.thread_id));
        assert_eq!(session.settled_len(), session.transcript.len());
        for width in WIDTHS {
            let ctx = transcript_ctx(width, &theme, UNICODE, &options, None);
            let frame =
                TranscriptView::new().frame(&session.transcript, session.settled_len(), &ctx);
            assert!(
                frame.live.is_empty() && !frame.wants_highlighter,
                "{} at {width}: {:?}",
                fixture.id,
                frame.live
            );
            assert_rows(
                &frame.committed,
                &render_transcript(&session.transcript, session.settled_len(), &ctx),
                &fixture.id,
            );
        }
    }
}

/// The one exception: a code block that names a language waits for the
/// highlighter, settled or not, so a history holding one keeps its code
/// lines (and what follows) live until the highlighter is ready. The next frame then
/// commits the rest.
#[test]
fn a_settled_code_block_waits_for_the_highlighter() {
    struct Loading(std::cell::Cell<bool>);
    impl nym_render::Highlighter for Loading {
        fn ready(&self) -> bool {
            !self.0.get()
        }
        fn start(&self, _lang: &str) -> Option<Box<dyn nym_render::LineHighlighter>> {
            None
        }
    }
    let mut reply = AssistantMessage::new(Phase::Typing, Duration::ZERO);
    reply.status = MessageStatus::Complete;
    reply.steps = vec![Step::Text(
        "Run this:\n\n```rust\nfn main() {}\n```\n\nThen rebuild.".to_owned(),
    )];
    let entries = [Entry::Assistant(reply)];
    let theme = theme();
    let options = TranscriptOptions::default();
    let highlighter = Loading(std::cell::Cell::new(true));
    let ctx = TranscriptCtx {
        render: RenderCtx {
            width: 40,
            theme: &theme,
            caps: UNICODE,
            highlighter: &highlighter,
        },
        options: &options,
        now: None,
    };
    let mut view = TranscriptView::new();
    let first = view.frame(&entries, entries.len(), &ctx);
    assert_eq!(texts(&first.committed), ["  Run this:", "", "rust"]);
    assert!(first.wants_highlighter);
    assert_eq!(
        texts(&first.live),
        ["fn main() {}", "", "  Then rebuild."],
        "the code waits, and what follows it"
    );
    highlighter.0.set(false);
    let second = view.frame(&entries, entries.len(), &ctx);
    assert!(second.live.is_empty() && !second.wants_highlighter);
    let mut printed = first.committed;
    printed.extend(second.committed);
    assert_rows(
        &printed,
        &render_transcript(&entries, entries.len(), &ctx),
        "after the highlighter loaded",
    );
}

#[test]
fn two_replies_in_a_row_have_a_blank_row_between() {
    // A stored thread can hold two assistant messages in a row; the second
    // opens with a blank row, as every reply does after anything but a
    // resting point, whatever its first block.
    let history = serde_json::json!({"thread_id": "thread-1", "messages": [
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "First."},
        {"role": "assistant", "content": "Second."},
    ]});
    let session = session_from_history(&history, Some("thread-1"));
    let theme = theme();
    let options = TranscriptOptions::default();
    let ctx = transcript_ctx(40, &theme, UNICODE, &options, None);
    let rows = texts(&render_transcript(
        &session.transcript,
        session.settled_len(),
        &ctx,
    ));
    assert_eq!(rows[4..], ["  First.", "", "  Second."], "{rows:#?}");
}
