//! The session on screen: what is printed into scrollback once, and the live
//! region under it (the reply's unsettled rows, the status bar, the
//! composer), built from the model for each frame.
//!
//! Printed once, in order: the notes of the launch, the welcome panel, then
//! the transcript's rows as they become final. A replay prints the same
//! rows again at the current width (after a resize, on `/redraw`); `clear`
//! starts over from the welcome panel and hides what was settled before it.

use std::time::Duration;

use nym_core::composer::layout;
use nym_core::event::JsonMap;
use nym_core::row::Row;
use nym_core::state::{Entry, Notice, NoticeKind};
use nym_protocol::ThreadOverview;
use nym_render::composer::{PromptState, composer_rows, composer_text_width};
use nym_render::footer::{FooterCtx, FooterParts, composer_max_rows, footer_rows, live_region};
use nym_render::status::{Cwd, LastTurn, UsageFigures};
use nym_render::{
    BarCtx, OverviewSections, RenderCtx, StatusInput, SyntectHighlighter, TranscriptCtx,
    TranscriptView, WelcomeInfo, render_transcript, status_bar, welcome_panel,
};
use nym_term::engine::{Caret, Engine, Frame};

use super::model::{Chat, Phase, SPINNER_TICK};
use crate::look::Look;

/// Rows a replay prints at most.
const REPLAY_ROW_CAP: usize = 3000;

pub struct Screen {
    pub engine: Engine,
    look: Look,
    view: TranscriptView,
    /// Rows to print before the next frame's transcript rows.
    pending: Vec<Row>,
    /// The welcome panel has been printed (or queued).
    welcomed: bool,
    /// Transcript entries before this one were cleared from view.
    hidden: usize,
    /// The composer's first visible row, carried between frames so it
    /// scrolls only as far as the caret needs.
    composer_top: usize,
    /// The working directory, read once.
    cwd: Option<Cwd>,
}

/// The first row of a replay that left the oldest rows out.
const REPLAY_CUT_MARK: &str = "(earlier output is not reprinted; it is in the thread's history)";

impl Screen {
    pub fn new(engine: Engine, look: Look) -> Self {
        let cwd = std::env::current_dir().ok().map(|path| Cwd {
            path: path.to_string_lossy().into_owned(),
            home: std::env::var("HOME")
                .ok()
                .or_else(|| std::env::var("USERPROFILE").ok()),
        });
        Self {
            engine,
            look,
            view: TranscriptView::new(),
            pending: Vec::new(),
            welcomed: false,
            hidden: 0,
            composer_top: 0,
            cwd,
        }
    }

    fn width(&self) -> usize {
        usize::from(self.engine.size().columns)
    }

    /// The width the composer's text is laid out at, for the model's Up and
    /// Down.
    pub fn composer_width(&self) -> usize {
        composer_text_width(self.width())
    }

    fn transcript_ctx<'a>(&'a self, chat: &'a Chat) -> TranscriptCtx<'a> {
        TranscriptCtx {
            render: RenderCtx {
                width: self.width(),
                theme: &self.look.theme,
                caps: self.look.caps,
                highlighter: &SyntectHighlighter,
            },
            options: &chat.options,
            now: None,
        }
    }

    /// A line the client says above the transcript, in the voice of a
    /// system notice.
    fn note_rows(&self, chat: &Chat, text: &str) -> Vec<Row> {
        let note = Entry::Notice(Notice {
            kind: NoticeKind::System,
            text: text.to_owned(),
            dedupe_key: None,
            details: JsonMap::new(),
        });
        render_transcript(&[note], 1, &self.transcript_ctx(chat))
    }

    fn welcome_rows(&self, chat: &Chat) -> Vec<Row> {
        welcome_panel(&welcome(chat), self.width(), self.look.caps)
    }

    /// One frame: what became final since the last one, and the live region.
    pub fn frame(&mut self, chat: &mut Chat, now: Duration) -> Frame {
        for note in chat.take_notes() {
            let rows = self.note_rows(chat, &note);
            self.pending.extend(rows);
        }
        if chat.phase == Phase::Ready && !self.welcomed {
            self.welcomed = true;
            let rows = self.welcome_rows(chat);
            self.pending.extend(rows);
        }
        let mut commits = std::mem::take(&mut self.pending);
        let (committed, live, caret) = self.build(chat, now);
        commits.extend(committed);
        self.engine.frame(&commits, &live, caret)
    }

    /// Everything printed so far again, at the current width.
    pub fn replay(&mut self, chat: &mut Chat, now: Duration) -> Frame {
        self.pending.clear();
        let _ = chat.take_notes();
        let mut rows: Vec<Row> = chat
            .notes()
            .iter()
            .flat_map(|note| self.note_rows(chat, note))
            .collect();
        if chat.phase == Phase::Ready {
            self.welcomed = true;
            rows.extend(self.welcome_rows(chat));
        }
        self.view = TranscriptView::new();
        let (committed, live, caret) = self.build(chat, now);
        rows.extend(committed);
        if rows.len() > REPLAY_ROW_CAP {
            rows.drain(..rows.len() - REPLAY_ROW_CAP);
            // A replay clears the terminal's scrollback where it can, so the
            // rows cut here are not above: say where they are.
            rows.insert(0, Row::plain(REPLAY_CUT_MARK));
        }
        self.engine.replay(&rows, &live, caret)
    }

    /// The last frame: the footer is erased, and what was on screen of a
    /// reply still streaming is printed where it stood. Its rows were only
    /// ever in the live region, so erasing that alone would take text the
    /// user was reading out of the terminal.
    pub fn leave(&mut self, chat: &mut Chat, now: Duration) -> Frame {
        let mut rows = std::mem::take(&mut self.pending);
        for note in chat.take_notes() {
            rows.extend(self.note_rows(chat, &note));
        }
        let hidden = self.hidden.min(chat.session.transcript.len());
        let entries = &chat.session.transcript[hidden..];
        let settled = chat.session.settled_len().saturating_sub(hidden);
        let ctx = TranscriptCtx {
            render: RenderCtx {
                width: self.width(),
                theme: &self.look.theme,
                caps: self.look.caps,
                highlighter: &SyntectHighlighter,
            },
            options: &chat.options,
            now: Some(now),
        };
        let frame = self.view.frame(entries, settled, &ctx);
        rows.extend(frame.committed);
        rows.extend(frame.live);
        if rows.is_empty() {
            return self.engine.erase_live();
        }
        let mut last = self.engine.frame(&rows, &[], None);
        let mut erase = self.engine.erase_live();
        last.bytes.append(&mut erase.bytes);
        Frame {
            bytes: last.bytes,
            cursor_row: erase.cursor_row,
        }
    }

    /// `clear`: what was settled is hidden from now on, and the next replay
    /// starts from the welcome panel.
    pub fn clear(&mut self, chat: &mut Chat) {
        chat.forget_notes();
        self.hidden = chat.session.settled_len();
    }

    /// The transcript rows that became final and the live region.
    fn build(&mut self, chat: &Chat, now: Duration) -> (Vec<Row>, Vec<Row>, Option<Caret>) {
        let width = self.width();
        let capacity = self.engine.live_capacity();
        let footer_ctx = FooterCtx {
            width,
            theme: &self.look.theme,
            caps: self.look.caps,
        };
        // The composer first: its height decides how much room the reply's
        // unsettled rows get.
        let context = chat.context();
        let mut request = chat.composer.layout_request(&context);
        request.max_rows = composer_max_rows(capacity);
        request.top = self.composer_top;
        let laid_out = layout(&request);
        self.composer_top = laid_out.top;
        let prompt = if chat.busy.is_some() {
            PromptState::Busy
        } else {
            PromptState::Idle
        };
        let composer = composer_rows(
            &laid_out,
            prompt,
            chat.composer.search_status(),
            &footer_ctx,
        );

        let bar_ctx = BarCtx {
            width,
            theme: &self.look.theme,
            caps: self.look.caps,
            spinner: chat.animates().then(|| spinner_frame(now)),
        };
        let input = status_input(chat, self.cwd.clone(), now);
        let status = status_bar(&input, chat.layout.top.as_deref(), &bar_ctx);
        let below = if chat.layout.under.is_empty() {
            Vec::new()
        } else {
            vec![status_bar(&input, Some(&chat.layout.under), &bar_ctx)]
        };

        let budget = capacity.saturating_sub(footer_rows(composer.text_rows(), below.len()));
        let hidden = self.hidden.min(chat.session.transcript.len());
        let entries = &chat.session.transcript[hidden..];
        let settled = chat.session.settled_len().saturating_sub(hidden);
        // Built here, field by field, so the view can be borrowed beside it.
        let ctx = TranscriptCtx {
            render: RenderCtx {
                width,
                theme: &self.look.theme,
                caps: self.look.caps,
                highlighter: &SyntectHighlighter,
            },
            options: &chat.options,
            now: Some(now),
        };
        let frame = self.view.frame_within(entries, settled, &ctx, budget);

        let region = live_region(
            FooterParts {
                tail: frame.live,
                status,
                composer,
                below,
            },
            capacity,
            &footer_ctx,
        );
        let caret = region.caret.map(|(row, column)| Caret { row, column });
        (frame.committed, region.rows, caret)
    }
}

/// The spinner's frame for a moment of the session clock.
fn spinner_frame(now: Duration) -> usize {
    usize::try_from(now.as_millis() / SPINNER_TICK.as_millis()).unwrap_or(0)
}

/// What the bars show: what the server said about the thread when it was
/// opened, overruled by what this session has seen since.
fn status_input(chat: &Chat, cwd: Option<Cwd>, now: Duration) -> StatusInput {
    let mut input = match (&chat.thread, &chat.overview) {
        (Some(thread), Some(Ok(overview))) => {
            StatusInput::from_overview(&sections(overview), &thread.id)
        }
        _ => StatusInput::default(),
    };
    if let Some(title) = &chat.title {
        input.thread = Some(title.clone());
    } else if input.thread.is_none()
        && let Some(thread) = &chat.thread
    {
        input.thread = Some(thread.display_title().to_owned());
    }
    let session = &chat.session;
    if !session.model.is_empty() {
        input.model = Some(session.model.clone());
    }
    if !session.context_stats.is_empty() {
        input.usage = UsageFigures::from_stats(&session.context_stats);
    }
    if chat.phase != Phase::Ready {
        // Not connected: nothing is known about a model.
        input.model = None;
    }
    input.activity = Some(chat.activity(now));
    input.notice = chat.notice(now);
    input.queued = chat.queue.len();
    input.connection = Some(chat.connection());
    input.cwd = cwd;
    input.last_turn = session.turn.last_duration.map(|duration| LastTurn {
        duration,
        outcome: session.turn.outcome,
    });
    input
}

fn welcome(chat: &Chat) -> WelcomeInfo {
    // Always the address: with several backends on one machine, "local"
    // would not say which.
    let backend_url = chat.api_url.clone();
    let connection = chat.connection();
    let mut info = match (&chat.thread, &chat.overview) {
        (Some(thread), Some(Ok(overview))) => {
            WelcomeInfo::from_overview(&sections(overview), &thread.id, &backend_url, connection)
        }
        (Some(thread), Some(Err(reason))) => WelcomeInfo {
            thread_id: thread.id.clone(),
            backend_url,
            connection,
            failures: vec![format!("overview: {reason}")],
            ..WelcomeInfo::default()
        },
        _ => WelcomeInfo {
            backend_url,
            connection,
            ..WelcomeInfo::default()
        },
    };
    // The thread list already named it.
    if info.title.is_none()
        && let Some(thread) = &chat.thread
    {
        info.title = Some(thread.display_title().to_owned());
    }
    // Who the backend said this is, when the overview did not.
    if info.user.is_none()
        && let Some(identity) = &chat.identity
    {
        info.user = Some(nym_render::welcome::UserInfo {
            name: if identity.display_name.is_empty() {
                identity.id.clone()
            } else {
                identity.display_name.clone()
            },
            role: identity.role.clone(),
        });
    }
    info
}

/// The sections of an overview the welcome panel and the status bar read.
fn sections(overview: &ThreadOverview) -> OverviewSections<'_> {
    OverviewSections {
        thread: &overview.thread,
        context: &overview.context,
        config_summary: &overview.config_summary,
        llm: &overview.llm,
        callable: &overview.callable,
        tools: &overview.tools,
        skills: &overview.skills,
        todos: &overview.todos,
        triggers: &overview.triggers,
        user: &overview.user,
        section_errors: &overview.section_errors,
    }
}

#[cfg(test)]
mod tests {
    use nym_core::composer::History;
    use nym_render::status::StatusBarLayout;
    use nym_term::caps::TerminalInfo;
    use nym_term::engine::Size;

    use super::*;

    fn screen_and_chat() -> (Screen, Chat) {
        let info = TerminalInfo::modern();
        let look = Look {
            caps: nym_render::RenderCaps {
                unicode: true,
                hyperlinks: false,
            },
            theme: nym_render::Theme::default(),
            info: info.clone(),
        };
        let size = Size {
            columns: 80,
            rows: 30,
        };
        let screen = Screen::new(Engine::new(info, size), look);
        let mut chat = Chat::new(
            "http://backend.test".to_owned(),
            History::default(),
            StatusBarLayout::default(),
            false,
            || "id".to_owned(),
        );
        chat.phase = Phase::Ready;
        (screen, chat)
    }

    #[test]
    fn a_replay_longer_than_its_cap_keeps_the_newest_rows_and_says_where_the_rest_is() {
        let (mut screen, mut chat) = screen_and_chat();
        for index in 0..REPLAY_ROW_CAP + 500 {
            chat.session.note(&format!("line number {index} here"));
        }
        let frame = screen.replay(&mut chat, Duration::ZERO);
        let bytes = String::from_utf8_lossy(&frame.bytes);
        // The replay cleared the scrollback, so nothing is "above".
        assert!(bytes.contains("\u{1b}[3J"));
        assert!(
            !bytes.contains("is above"),
            "nothing is above a cleared scrollback"
        );
        assert!(bytes.contains(REPLAY_CUT_MARK));
        assert!(bytes.contains("history"));
        let newest = format!("line number {} here", REPLAY_ROW_CAP + 499);
        assert!(bytes.contains(&newest));
        assert!(!bytes.contains("line number 0 here"));
        // The mark comes before everything that was reprinted.
        assert!(bytes.find(REPLAY_CUT_MARK) < bytes.find(&newest));
    }

    #[test]
    fn a_replay_within_its_cap_has_no_mark() {
        let (mut screen, mut chat) = screen_and_chat();
        for index in 0..20 {
            chat.session.note(&format!("line number {index} here"));
        }
        let frame = screen.replay(&mut chat, Duration::ZERO);
        let bytes = String::from_utf8_lossy(&frame.bytes);
        assert!(!bytes.contains(REPLAY_CUT_MARK));
        assert!(bytes.contains("line number 0 here"));
    }

    #[test]
    fn leaving_prints_what_was_still_live_and_erases_the_footer() {
        use nym_core::event;
        let (mut screen, mut chat) = screen_and_chat();
        chat.session.thread_id = Some("thread-1".to_owned());
        chat.session
            .start_turn("question", Vec::new(), Duration::ZERO);
        let chunk = event::parse(
            r#"{"type": "response", "content": "an unfinished sentence", "thread_id": "thread-1"}"#,
            Some("thread-1"),
        )
        .expect("an event");
        chat.session.apply(&chunk, Duration::ZERO);
        // The reply is in the live region only.
        let painted = screen.frame(&mut chat, Duration::ZERO);
        assert!(String::from_utf8_lossy(&painted.bytes).contains("an unfinished sentence"));
        let last = screen.leave(&mut chat, Duration::ZERO);
        let bytes = String::from_utf8_lossy(&last.bytes);
        assert!(
            bytes.contains("an unfinished sentence"),
            "the reply so far is printed for good"
        );
        assert!(!bytes.contains("Ready |"), "the footer is not");
        assert_eq!(screen.engine.live_height(), 0);
    }
}
