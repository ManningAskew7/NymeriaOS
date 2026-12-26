//! The session on screen: what is printed into scrollback once, and the live
//! region under it (the reply's unsettled rows, the status bar, the
//! composer), built from the model for each frame.
//!
//! Printed once, in order: the notes of the launch, the welcome panel, then
//! the transcript's rows as they become final. A replay prints the same
//! rows again at the current width (after a resize, on `/redraw`); `clear`
//! starts over from the welcome panel and hides what was settled before it.

use std::ops::Range;
use std::time::Duration;

use nym_core::composer::layout;
use nym_core::event::JsonMap;
use nym_core::form::Input;
use nym_core::row::Row;
use nym_core::script::Snapshot;
use nym_core::state::{CommandExchange, Entry, Notice, NoticeKind};
use nym_core::text::{one_line, short_id};
use nym_protocol::Overview;
use nym_render::composer::{PromptState, composer_rows, composer_text_width};
use nym_render::footer::{
    FooterCtx, FooterParts, composer_max_rows, footer_rows, live_region, panel_room,
};
use nym_render::form_panel::form_panel_rows;
use nym_render::queued_panel_rows;
use nym_render::slash_panel::{slash_panel_rows, usage_hint_ghost};
use nym_render::status::{Connection, Cwd, LastTurn, UsageFigures};
use nym_render::{
    BarCtx, OverviewSections, RenderCaps, RenderCtx, StatusInput, SyntectHighlighter, Theme,
    TranscriptCtx, TranscriptOptions, TranscriptView, WelcomeInfo, render_transcript, status_bar,
    welcome_panel,
};
use nym_term::caps::TerminalInfo;
use nym_term::encode::encode_row;
use nym_term::engine::{Caret, Engine, Frame};

use super::model::{Chat, Note, Phase, SPINNER_TICK};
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
    /// What the layout's `script:` segments show, kept by the loop
    /// (`script_io.rs`).
    pub scripts: Vec<(String, String)>,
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
            scripts: Vec::new(),
        }
    }

    /// What a `script:` segment's command reads: what the bars show now.
    pub fn script_snapshot(&self, chat: &Chat) -> String {
        let input = status_input(chat, self.cwd.clone(), Duration::ZERO);
        let connection = input.connection.unwrap_or_default();
        let snapshot = Snapshot {
            model: input.model.as_deref().unwrap_or_default(),
            current_dir: self.cwd.as_ref().map_or("", |cwd| &cwd.path),
            thread_id: chat.thread_or_new().unwrap_or_default(),
            thread_label: input.thread.as_deref().unwrap_or_default(),
            connection_label: &connection.bar_label(),
            // A launch that waits for a backend is not connected, also
            // when something answers there (`api error`).
            disconnected: connection == Connection::Disconnected
                || matches!(chat.phase, Phase::Waiting | Phase::Stuck),
            busy: chat.running(),
            context_stats: &chat.session.context_stats,
            usage: &chat.session.usage,
        };
        // Written as Python's `json.dumps` writes it, text unescaped.
        nym_core::pyjson::dumps(&snapshot.to_json())
    }

    fn width(&self) -> usize {
        usize::from(self.engine.size().columns)
    }

    /// The width the composer's text is laid out at, for the model's Up and
    /// Down.
    pub fn composer_width(&self) -> usize {
        composer_text_width(self.width())
    }

    /// What the client says above the transcript: a line in the voice of a
    /// system notice, a command's answer as a command's output.
    fn note_rows(&self, chat: &Chat, note: &Note) -> Vec<Row> {
        let note = match note {
            Note::Said(text) => Entry::Notice(Notice {
                kind: NoticeKind::System,
                text: text.clone(),
                dedupe_key: None,
                details: JsonMap::new(),
            }),
            Note::Answer { output, level } => Entry::Command(CommandExchange {
                output: output.clone(),
                level: *level,
                ..CommandExchange::default()
            }),
        };
        let ctx = transcript_ctx(
            self.width(),
            &chat.theme,
            self.look.caps,
            &chat.options,
            None,
        );
        render_transcript(&[note], 1, &ctx)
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
        let frame = self.engine.frame(&commits, &live, caret);
        with_clipboard(chat, frame)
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
        let frame = self.engine.replay(&rows, &live, caret);
        with_clipboard(chat, frame)
    }

    /// The last frame: the footer is erased, and what was on screen of a
    /// reply still streaming is printed where it stood, a command result
    /// held under it printed whole. Its rows were only ever in the live
    /// region, so erasing that alone would take text the user was reading
    /// out of the terminal.
    pub fn leave(&mut self, chat: &mut Chat, now: Duration) -> Frame {
        let mut rows = std::mem::take(&mut self.pending);
        for note in chat.take_notes() {
            rows.extend(self.note_rows(chat, &note));
        }
        let hidden = self.hidden.min(chat.session.transcript.len());
        let entries = &chat.session.transcript[hidden..];
        let settled = chat.session.settled_len().saturating_sub(hidden);
        let ctx = transcript_ctx(
            self.width(),
            &chat.theme,
            self.look.caps,
            &chat.options,
            Some(now),
        );
        let frame = self.view.last_frame(entries, settled, &ctx);
        rows.extend(frame.committed);
        rows.extend(frame.live);
        if rows.is_empty() {
            let erase = self.engine.erase_live();
            return with_clipboard(chat, erase);
        }
        let mut last = self.engine.frame(&rows, &[], None);
        let mut erase = self.engine.erase_live();
        last.bytes.append(&mut erase.bytes);
        with_clipboard(
            chat,
            Frame {
                bytes: last.bytes,
                cursor_row: erase.cursor_row,
            },
        )
    }

    /// The whole transcript as text for a pager: every entry (also those
    /// `clear` hid), thinking in full, the session's colors, the window's
    /// width, links as text (a pager would show their escapes).
    pub fn transcript_text(&self, chat: &Chat) -> String {
        let options = TranscriptOptions {
            verbose: true,
            ..chat.options.clone()
        };
        let caps = RenderCaps {
            hyperlinks: false,
            ..self.look.caps
        };
        let ctx = transcript_ctx(self.width(), &chat.theme, caps, &options, None);
        let session = &chat.session;
        let info = TerminalInfo {
            hyperlinks: false,
            ..self.look.info.clone()
        };
        let mut text = String::new();
        for row in render_transcript(&session.transcript, session.settled_len(), &ctx) {
            text.push_str(&encode_row(&row, None, &info).text);
            text.push('\n');
        }
        text
    }

    /// `clear`: what was settled is hidden from now on, and the next replay
    /// starts from the welcome panel.
    pub fn clear(&mut self, chat: &mut Chat) {
        chat.forget_notes();
        self.hidden = chat.session.settled_len();
    }

    /// The entries at `range` were taken out of the transcript (`/undo`,
    /// `/retry`): what was printed stays, and nothing after them is printed
    /// again. Entries cleared from view before them count no more.
    pub fn removed(&mut self, range: Range<usize>) {
        let hidden = self.hidden;
        self.hidden -= range.end.min(hidden).saturating_sub(range.start);
        let start = range.start.max(hidden) - hidden;
        let end = range.end.max(hidden) - hidden;
        if start < end {
            self.view.removed(start..end);
        }
    }

    /// Another thread is the session's: its transcript is drawn from its
    /// first entry, and shown whole from the next replay on, under its own
    /// welcome panel.
    pub fn new_thread(&mut self) {
        self.view = TranscriptView::new();
        self.hidden = 0;
        self.composer_top = 0;
    }

    /// The transcript rows that became final and the live region.
    fn build(&mut self, chat: &mut Chat, now: Duration) -> (Vec<Row>, Vec<Row>, Option<Caret>) {
        let width = self.width();
        let capacity = self.engine.live_capacity();
        // A copy: the panels below borrow the session mutably.
        let theme = chat.theme.clone();
        let footer_ctx = FooterCtx {
            width,
            theme: &theme,
            caps: self.look.caps,
        };
        // The panel under the composer, if one is up: a form, else the
        // slash panel or the `@path` menu (one at most: the slash panel is
        // for a draft starting with `/`, which has no `@path` to complete).
        let form = chat.form_view();
        let slash = if form.is_none() {
            chat.slash_panel().or_else(|| chat.completion_panel())
        } else {
            None
        };
        let down_recalls = chat.down_recalls();
        let chat: &Chat = chat;
        // The composer first: its height decides how much room the reply's
        // unsettled rows get.
        let context = chat.context();
        let ghost = usage_hint_ghost(chat.usage_hint(), &theme);
        let mut request = chat.composer.layout_request(&context);
        if let Some(ghost) = &ghost {
            // In place of a history suggestion, which the context turned
            // off: no key accepts it.
            request.ghost = Some(&ghost.text);
            request.ghost_style = ghost.style;
        }
        request.max_rows = composer_max_rows(capacity);
        request.top = self.composer_top;
        let laid_out = layout(&request);
        self.composer_top = laid_out.top;
        let prompt = match chat.form() {
            Some(open) => PromptState::Form {
                field: match open.input() {
                    Some(Input::Text { label, .. }) => Some(label),
                    _ => None,
                },
                busy: open.is_busy() || chat.running(),
            },
            None if chat.submit_refused() => PromptState::Error,
            None if chat.running() => PromptState::Busy,
            None => PromptState::Idle,
        };
        let composer = composer_rows(
            &laid_out,
            prompt,
            chat.composer.search_status(),
            &footer_ctx,
        );

        let bar_ctx = BarCtx {
            width,
            theme: &theme,
            caps: self.look.caps,
            spinner: chat.animates().then(|| spinner_frame(now)),
        };
        let mut input = status_input(chat, self.cwd.clone(), now);
        input.scripts.clone_from(&self.scripts);
        let status = status_bar(&input, chat.layout.top.as_deref(), &bar_ctx);
        let mut below = if chat.layout.under.is_empty() {
            Vec::new()
        } else {
            vec![status_bar(&input, Some(&chat.layout.under), &bar_ctx)]
        };

        // The tail's budget leaves the panel out: a panel is only ever
        // live, and counting it here would force a running row into
        // scrollback in its running form. With a panel up the tail is cut
        // under a count of rows above instead, which a later frame undoes.
        let budget = capacity.saturating_sub(footer_rows(composer.text_rows(), below.len()));
        // The queued panel first, so the panel being worked in gives way
        // by its own order (D122).
        let queued: Vec<&str> = chat.steering.rows().iter().map(|row| row.text).collect();
        let room = panel_room(capacity, composer.text_rows(), below.len());
        below.extend(queued_panel_rows(&queued, down_recalls, room, &footer_ctx));
        let room = panel_room(capacity, composer.text_rows(), below.len());
        if let Some(form) = &form {
            below.extend(form_panel_rows(form, room, &footer_ctx));
        } else if let Some(slash) = &slash {
            below.extend(slash_panel_rows(slash, room, &footer_ctx));
        }
        let hidden = self.hidden.min(chat.session.transcript.len());
        let entries = &chat.session.transcript[hidden..];
        let settled = chat.session.settled_len().saturating_sub(hidden);
        let ctx = transcript_ctx(width, &theme, self.look.caps, &chat.options, Some(now));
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

/// `frame` with the clipboard write `/copy` asked for in front of it: in
/// the same write, and moving nothing on screen.
fn with_clipboard(chat: &mut Chat, mut frame: Frame) -> Frame {
    if let Some(write) = chat.take_clipboard() {
        let mut bytes = write.into_bytes();
        bytes.append(&mut frame.bytes);
        frame.bytes = bytes;
    }
    frame
}

/// The spinner's frame for a moment of the session clock.
fn spinner_frame(now: Duration) -> usize {
    usize::try_from(now.as_millis() / SPINNER_TICK.as_millis()).unwrap_or(0)
}

/// What the window title says while no thread has a title of its own (the
/// Python client's `APP_TITLE`).
const APP_TITLE: &str = "Nymeria";

/// The window title: the open thread's own title, else the client's name.
/// A thread known only by its id, or by the placeholder, has none of its
/// own (the Python client's `_open_thread_title`).
pub fn window_title(chat: &Chat) -> String {
    let id = chat.thread.as_ref().map_or("", |thread| thread.id.as_str());
    thread_title(chat, overview_input(chat).thread)
        .filter(|title| title != crate::threads::UNTITLED && title != id && *title != short_id(id))
        .unwrap_or_else(|| APP_TITLE.to_owned())
}

/// What the server said about the open thread when it was opened, or about
/// what a new one starts with.
fn overview_input(chat: &Chat) -> StatusInput {
    match chat.overview.as_ref().or(chat.account.as_ref()) {
        Some(Ok(overview)) => StatusInput::from_overview(&sections(overview)),
        _ => StatusInput::default(),
    }
}

/// The open thread's title: one this session heard, else the overview's,
/// else the thread list's. Each is made one clean line first, and one that
/// shows nothing then counts for none.
fn thread_title(chat: &Chat, from_overview: Option<String>) -> Option<String> {
    let listed = chat.thread.as_ref().map(|thread| thread.title.clone());
    [chat.title.clone(), from_overview, listed]
        .into_iter()
        .flatten()
        .map(|title| one_line(&title))
        .find(|title| !title.is_empty())
}

/// How the transcript is drawn. It borrows nothing of the screen, whose view
/// is borrowed beside it.
fn transcript_ctx<'a>(
    width: usize,
    theme: &'a Theme,
    caps: RenderCaps,
    options: &'a TranscriptOptions,
    now: Option<Duration>,
) -> TranscriptCtx<'a> {
    TranscriptCtx {
        render: RenderCtx {
            width,
            theme,
            caps,
            highlighter: &SyntectHighlighter,
        },
        options,
        now,
    }
}

/// What the bars show. The model and how it thinks are the ones the next
/// message gets: a command's hint, else what the server last said of the
/// thread. A turn's figures name the model that turn ran on, which a change
/// made meanwhile has left behind, so its model stands in only for a server
/// that has not said. The context figures are this session's turns', else
/// the server's.
fn status_input(chat: &Chat, cwd: Option<Cwd>, now: Duration) -> StatusInput {
    let mut input = overview_input(chat);
    input.thread = thread_title(chat, input.thread.take())
        .or_else(|| chat.thread.as_ref().map(|thread| short_id(&thread.id)));
    if let Some(reasoning) = &chat.reasoning_hint {
        input.reasoning.clone_from(reasoning);
    }
    let session = &chat.session;
    let told = chat.overview.is_some();
    if !session.model.is_empty() && (input.model.is_none() || !told) {
        input.model = Some(session.model.clone());
    }
    if chat.model_hint.is_some() {
        input.model.clone_from(&chat.model_hint);
    }
    if !session.context_stats.is_empty() {
        let turns = input.usage.context.turns;
        input.usage = UsageFigures::from_stats(&session.context_stats);
        // A turn's figures count its messages only at its end: until this
        // session has seen one end, the overview's count stands.
        if session
            .context_stats
            .get("context_management")
            .and_then(serde_json::Value::as_str)
            == Some("sliding_window")
        {
            let context = &mut input.usage.context;
            context.turns = context.turns.or(turns);
        }
    }
    if chat.phase != Phase::Ready {
        // Not connected: nothing is known about a model, or how it thinks.
        input.model = None;
        input.reasoning = None;
    }
    input.activity = Some(chat.activity(now));
    input.notice = chat.notice(now);
    input.queued = chat.steering.count();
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
        // The open one, or the one a command wrote to before its first
        // message.
        (_, Some(Ok(overview))) => {
            let id = chat.thread_or_new().unwrap_or_default();
            WelcomeInfo::from_overview(&sections(overview), id, &backend_url, connection)
        }
        (Some(thread), Some(Err(reason))) => WelcomeInfo {
            thread_id: thread.id.clone(),
            backend_url,
            connection,
            failures: vec![format!("this thread's details: {reason}")],
            ..WelcomeInfo::default()
        },
        (Some(_), None) => WelcomeInfo {
            backend_url,
            connection,
            ..WelcomeInfo::default()
        },
        (None, _) => account_welcome(chat, &backend_url, connection),
    };
    // What this session heard since, as in the bar.
    if chat.title.is_some() {
        info.title.clone_from(&chat.title);
    }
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

/// The panel with no thread open: what the account's overview says, or why
/// it says nothing.
fn account_welcome(chat: &Chat, backend_url: &str, connection: Connection) -> WelcomeInfo {
    let nothing = Overview::default();
    let (overview, failure) = match &chat.account {
        Some(Ok(overview)) => (overview, None),
        Some(Err(reason)) => (&nothing, Some(format!("the account: {reason}"))),
        None => (&nothing, None),
    };
    let mut info = WelcomeInfo::from_account(
        &sections(overview),
        chat.thread_or_new().unwrap_or_default(),
        backend_url,
        &chat.backend_version,
        connection,
    );
    info.failures.extend(failure);
    info
}

/// The sections of an overview the welcome panel and the status bar read.
fn sections(overview: &Overview) -> OverviewSections<'_> {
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
        threads: &overview.threads,
        starters: &overview.starters,
        section_errors: &overview.section_errors,
    }
}

#[cfg(test)]
mod tests {
    use nym_core::composer::{History, Key, KeyCode};
    use nym_core::row::Color;
    use nym_protocol::{Delivery, Identity};
    use nym_render::Theme;
    use nym_render::status::cli_config_command;
    use nym_term::caps::{Clipboard, TerminalInfo};
    use nym_term::engine::Size;
    use nym_testkit::corpus;
    use nym_testkit::emu::Emu;
    use serde_json::json;

    use super::super::model::{Connected, Effect, Saved};
    use super::*;
    use crate::turn_io::{TurnEnd, TurnUpdate};

    fn screen_and_chat() -> (Screen, Chat) {
        screen_and_chat_animated(false)
    }

    fn screen_and_chat_animated(animation: bool) -> (Screen, Chat) {
        let info = TerminalInfo::modern();
        let look = Look {
            caps: nym_render::RenderCaps {
                unicode: true,
                hyperlinks: false,
                color: true,
            },
            info: info.clone(),
            animation,
        };
        let size = Size {
            columns: 80,
            rows: 30,
        };
        let screen = Screen::new(Engine::new(info, size), look);
        let mut chat = Chat::new(
            "http://backend.test",
            History::default(),
            crate::look::Appearance::default(),
            animation,
            || "id".to_owned(),
        );
        chat.phase = Phase::Ready;
        (screen, chat)
    }

    const fn ms(millis: u64) -> Duration {
        Duration::from_millis(millis)
    }

    /// Connected with no thread open, with these warnings as launch notes,
    /// to a backend with no overview of the account.
    fn connect(chat: &mut Chat, warnings: &[&str]) {
        connect_to_account(chat, warnings, None);
    }

    /// The same with what the backend said of the account.
    fn connect_to_account(
        chat: &mut Chat,
        warnings: &[&str],
        account: Option<Result<Overview, String>>,
    ) {
        chat.phase = Phase::Connecting;
        let effects = chat.connected(
            Connected {
                identity: Identity::default(),
                origin: crate::config::Origin::default(),
                latency_ms: 1,
                warnings: warnings.iter().map(|text| (*text).to_owned()).collect(),
                opened: None,
                account,
                backend_version: "0.2.0-beta.8".to_owned(),
            },
            Duration::ZERO,
        );
        assert_eq!(effects, vec![Effect::FetchCatalog]);
    }

    /// Types `text` and presses Enter: a turn starts.
    fn send(chat: &mut Chat, text: &str, now: Duration) {
        for character in text.chars() {
            chat.key(Key::char(character), now);
        }
        chat.key(Key::plain(KeyCode::Enter), now);
        assert!(chat.busy.is_some(), "a turn runs");
    }

    fn event(payload: &serde_json::Value) -> TurnUpdate {
        TurnUpdate::Event(
            nym_core::event::parse(&payload.to_string(), Some("id")).expect("an event"),
        )
    }

    fn set_bar(chat: &mut Chat, bar: &str, segments: &[&str]) {
        let args = json!({"bar": bar, "segments": segments});
        let (body, change) = cli_config_command(
            "statusbar_set",
            args.as_object().expect("an object"),
            &chat.layout,
        );
        let change = change.unwrap_or_else(|| panic!("refused: {body}"));
        chat.layout_changed(change, Duration::ZERO);
    }

    /// The first row, from the top of the scrollback, that holds `needle`.
    fn row_of(emu: &Emu, needle: &str) -> usize {
        let rows = emu.all_text();
        rows.iter()
            .position(|row| row.contains(needle))
            .unwrap_or_else(|| panic!("no {needle:?} in {rows:#?}"))
    }

    /// The screen row of the composer's prompt: the last one that starts
    /// with it.
    fn prompt_row(emu: &Emu) -> usize {
        let rows = emu.screen_text();
        rows.iter()
            .rposition(|row| row.starts_with('›'))
            .unwrap_or_else(|| panic!("no prompt in {rows:#?}"))
    }

    /// A color as the emulator reports a cell's.
    fn rgb(color: Color) -> String {
        let Color::Rgb(red, green, blue) = color else {
            panic!("not a 24-bit color: {color:?}");
        };
        format!("Spec(Rgb {{ r: {red}, g: {green}, b: {blue} }})")
    }

    #[test]
    fn the_launch_notes_are_printed_above_the_welcome_and_again_by_a_replay() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &["The backend is older than this client."]);
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert!(row_of(&emu, "older than this client") < row_of(&emu, "N Y M E R I A"));
        // A replay (a resize, `/redraw`) prints everything again from the top.
        emu.feed(&screen.replay(&mut chat, Duration::ZERO).bytes);
        assert_eq!(emu.count("older than this client"), 1);
        assert!(row_of(&emu, "older than this client") < row_of(&emu, "N Y M E R I A"));
    }

    /// A command's answer before the connection is drawn as one, not as the
    /// markdown it is written in.
    #[test]
    fn an_answer_before_the_connection_is_drawn_as_a_commands_output() {
        let (mut screen, mut chat) = screen_and_chat();
        chat.stuck("Not signed in.", false, Duration::ZERO);
        for character in "/help theme".chars() {
            chat.key(Key::char(character), Duration::ZERO);
        }
        chat.key(Key::plain(KeyCode::Enter), Duration::ZERO);
        let mut emu = Emu::new(100, 40);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        let all = emu.all_text().join("\n");
        assert!(all.contains("Set one color"), "the card's table: {all}");
        assert!(
            !all.contains("| ---") && !all.contains("## /theme"),
            "{all}"
        );
        // The same again in a replay.
        emu.feed(&screen.replay(&mut chat, Duration::ZERO).bytes);
        let all = emu.all_text().join("\n");
        assert!(
            all.contains("Set one color") && !all.contains("| ---"),
            "{all}"
        );
        // At the answer's own level: a warning opens with its sign.
        for character in "/doctor api".chars() {
            chat.key(Key::char(character), Duration::ZERO);
        }
        chat.key(Key::plain(KeyCode::Enter), Duration::ZERO);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert!(
            emu.all_text().iter().any(|row| row == "! Backend"),
            "{}",
            emu.all_text().join("\n")
        );
    }

    /// More than the status bar holds.
    const LONG: &str =
        "It may have been delivered already: open the thread and check before resending.";

    /// What the terminal holds, scrollback first, once a turn made of
    /// `events` is over and its notices are gone from the bar. A frame is
    /// drawn after each event; the long notice comes after `notice_after` of
    /// them.
    fn turn_on_screen(events: &[serde_json::Value], notice_after: Option<usize>) -> Vec<String> {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.composer_width = screen.composer_width();
        let mut emu = Emu::new(80, 30);
        send(&mut chat, "go on", ms(1));
        for (index, payload) in events.iter().enumerate() {
            let now = ms(10 * (index as u64 + 1));
            if notice_after == Some(index) {
                // An editor that did not run: one of the ways to a notice.
                chat.edited(Err(LONG.to_owned()), now);
                emu.feed(&screen.frame(&mut chat, now).bytes);
            }
            chat.turn(event(payload), now);
            emu.feed(&screen.frame(&mut chat, now).bytes);
        }
        let end = TurnEnd {
            delivery: Delivery::Answered,
        };
        chat.turn(TurnUpdate::Ended(end), ms(9_000));
        emu.feed(&screen.frame(&mut chat, ms(20_000)).bytes);
        emu.all_text()
    }

    /// The rows without the notice's own and the blank one after them, and
    /// how many times the notice stood there.
    fn without_the_notice(rows: &[String]) -> (Vec<String>, usize) {
        let first = "  It may have been delivered already: open the thread and check before";
        let mut left = Vec::new();
        let mut found = 0;
        let mut at = 0;
        while at < rows.len() {
            if rows[at].trim_end() == first {
                assert_eq!(rows[at + 1].trim_end(), "  resending.");
                assert_eq!(rows[at + 2].trim_end(), "");
                found += 1;
                at += 3;
            } else {
                left.push(rows[at].clone());
                at += 1;
            }
        }
        (left, found)
    }

    #[test]
    fn a_long_notice_at_any_moment_of_a_reply_changes_no_row_of_it() {
        let deltas = |text: &str| -> Vec<serde_json::Value> {
            let characters: Vec<char> = text.chars().collect();
            characters
                .chunks(7)
                .map(|piece| {
                    let piece: String = piece.iter().collect();
                    json!({"type": "response", "content": piece, "seq": 2})
                })
                .collect()
        };
        let prose = "The important word is **here**, in one paragraph that is longer than the \
                     terminal is wide, so it wraps.\n\n- one item\n- another `item`\n\nThe end.\n";
        let code = "Here is the script:\n\n```python\ndef one():\n    return 1\n\ndef two():\n    \
                    return 2\n```\n\nRun **it** with care.\n";
        let table = "| Name | Size |\n| --- | --- |\n| first | 1 KB |\n| second_one | 20 KB |\n\nBoth \
                     are there.\n";
        let mut with_tools =
            vec![json!({"type": "thinking", "content": "Looking at it.", "seq": 2})];
        with_tools.extend(deltas("Reading the file first.\n"));
        with_tools.push(
            json!({"type": "tool_call", "id": "t1", "name": "file_read", "args": {"path": "a"}}),
        );
        with_tools.push(
            json!({"type": "tool_result", "id": "t1", "name": "file_read",
            "result": "ok", "status": "success", "duration_ms": 5}),
        );
        with_tools.extend(deltas(code));
        for (what, mut events) in [
            ("prose", deltas(prose)),
            ("a code block", deltas(code)),
            ("a table", deltas(table)),
            ("thinking, a tool and code", with_tools),
        ] {
            events.push(json!({"type": "done", "model": "model-x", "seq": 9}));
            let alone = turn_on_screen(&events, None);
            for moment in 0..events.len() {
                let rows = turn_on_screen(&events, Some(moment));
                let (left, found) = without_the_notice(&rows);
                assert_eq!(found, 1, "{what}, after {moment} events: {rows:#?}");
                assert_eq!(left, alone, "{what}, after {moment} events");
            }
        }
    }

    #[test]
    fn a_long_notice_during_a_turn_the_provider_refuses_is_printed_once() {
        let said = |content: &str| json!({"type": "response", "content": content, "seq": 2});
        let retry = json!({"type": "provider_retry", "model": "m", "attempt": 1,
            "max_retries": 3, "reason": "busy", "seq": 2});
        let refused = json!({"type": "turn_rewound", "content": "The provider refused.",
            "autonomous": false, "seq": 3});
        // Before any output, after some, and with a notice of the server's
        // in the middle of the reply: the part above that one is printed.
        for before in [
            vec![],
            vec![said("partial")],
            vec![said("one"), retry.clone(), said("two")],
        ] {
            let mut events = before;
            events.push(refused.clone());
            events.push(json!({"type": "done", "seq": 4}));
            for moment in 0..events.len() {
                let rows = turn_on_screen(&events, Some(moment));
                assert_eq!(without_the_notice(&rows).1, 1, "{moment}: {rows:#?}");
                let refusals = rows.iter().filter(|row| row.contains("provider refused"));
                assert_eq!(refusals.count(), 1, "{moment}: {rows:#?}");
            }
        }
    }

    #[test]
    fn clear_hides_what_came_before_it_from_replays_and_from_the_last_frame() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &["A note of the launch."]);
        chat.session.note("Said before the clear.");
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert_eq!(emu.count("Said before the clear."), 1);

        screen.clear(&mut chat);
        emu.feed(&screen.replay(&mut chat, Duration::ZERO).bytes);
        assert_eq!(
            emu.count("Said before the clear."),
            0,
            "the transcript before it"
        );
        assert_eq!(
            emu.count("A note of the launch."),
            0,
            "and the launch's notes"
        );
        assert_eq!(emu.count("N Y M E R I A"), 1, "from the welcome on");

        chat.session.note("Said after the clear.");
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        emu.feed(&screen.leave(&mut chat, Duration::ZERO).bytes);
        assert_eq!(
            emu.count("Said before the clear."),
            0,
            "leaving brings nothing back"
        );
        assert_eq!(emu.count("Said after the clear."), 1);
    }

    /// A finished exchange, then a command's answer, all printed.
    fn an_exchange_then_a_command(screen: &mut Screen, chat: &mut Chat, emu: &mut Emu) {
        connect(chat, &[]);
        send(chat, "first question", ms(10));
        chat.turn(
            event(&json!({"type": "response", "content": "First answer."})),
            ms(11),
        );
        chat.turn(event(&json!({"type": "done", "model": "model-x"})), ms(12));
        chat.turn(
            TurnUpdate::Ended(TurnEnd {
                delivery: Delivery::Answered,
            }),
            ms(13),
        );
        chat.session.command(nym_core::state::CommandExchange {
            line: "/model show".to_owned(),
            output: "Model: model-x".to_owned(),
            ..nym_core::state::CommandExchange::default()
        });
        emu.feed(&screen.frame(chat, ms(14)).bytes);
        assert_eq!(emu.count("First answer."), 1);
        assert_eq!(emu.count("Model: model-x"), 1);
    }

    #[test]
    fn an_exchange_taken_out_stays_printed_and_what_followed_is_not_printed_again() {
        // R3: scrollback is not touched; `/redraw` draws without it.
        let (mut screen, mut chat) = screen_and_chat();
        let mut emu = Emu::new(80, 30);
        an_exchange_then_a_command(&mut screen, &mut chat, &mut emu);
        let range = chat.session.remove_last_exchange().expect("an exchange");
        screen.removed(range);
        chat.session.note("A later note.");
        emu.feed(&screen.frame(&mut chat, ms(20)).bytes);
        assert_eq!(emu.count("First answer."), 1, "its rows stay");
        assert_eq!(emu.count("Model: model-x"), 1, "printed once");
        assert_eq!(emu.count("A later note."), 1);

        let mut redrawn = Emu::new(80, 30);
        redrawn.feed(&screen.replay(&mut chat, ms(30)).bytes);
        assert_eq!(redrawn.count("First answer."), 0, "a replay is without it");
        assert_eq!(redrawn.count("Model: model-x"), 1);
    }

    #[test]
    fn an_exchange_taken_out_from_behind_a_clear_leaves_what_follows_shown() {
        let (mut screen, mut chat) = screen_and_chat();
        let mut emu = Emu::new(80, 30);
        an_exchange_then_a_command(&mut screen, &mut chat, &mut emu);
        screen.clear(&mut chat);
        let range = chat.session.remove_last_exchange().expect("an exchange");
        screen.removed(range);
        chat.session.note("Said after the undo.");
        emu.feed(&screen.frame(&mut chat, ms(20)).bytes);
        assert_eq!(emu.count("Said after the undo."), 1);
        let mut redrawn = Emu::new(80, 30);
        redrawn.feed(&screen.replay(&mut chat, ms(30)).bytes);
        assert_eq!(redrawn.count("Said after the undo."), 1);
        assert_eq!(redrawn.count("Model: model-x"), 0, "still cleared");
    }

    #[test]
    fn the_path_menu_is_drawn_under_the_composer() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        for character in "see @s".chars() {
            chat.key(Key::char(character), Duration::ZERO);
        }
        chat.key(Key::plain(KeyCode::Tab), Duration::ZERO);
        assert!(chat.paths_listed("s", vec!["setup.py".to_owned(), "src/".to_owned()]));
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        let rows = emu.screen_text();
        let menu = rows
            .iter()
            .position(|row| row.contains("setup.py") && row.contains("attach file"))
            .expect("the file's row");
        assert!(menu > prompt_row(&emu), "{rows:#?}");
        assert!(rows[menu + 1].contains("src/") && rows[menu + 1].contains("directory"));
    }

    #[test]
    fn the_prompt_shows_whether_a_turn_is_running() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        let theme = Theme::default();
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert_eq!(emu.cell_colors(prompt_row(&emu), 0).0, rgb(theme.prompt));
        send(&mut chat, "hello", ms(10));
        emu.feed(&screen.frame(&mut chat, ms(20)).bytes);
        assert_eq!(
            emu.cell_colors(prompt_row(&emu), 0).0,
            rgb(theme.prompt_busy)
        );
    }

    /// AT12, D91: a file that cannot be sent keeps the draft and colors the
    /// prompt, also while a turn runs, until the next submit.
    #[test]
    fn the_prompt_takes_the_error_color_when_a_submit_is_refused_for_its_files() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        let mut look = crate::look::Appearance::default();
        look.colors
            .insert("prompt_error".to_owned(), "#FF0000".to_owned());
        chat.customized("/theme set prompt_error #ff0000", "Set.", Ok(look));
        chat.composer_width = screen.composer_width();
        let theme = Theme::default();
        let error = rgb(Color::Rgb(255, 0, 0));
        let mut emu = Emu::new(80, 30);
        let mut prompt = |chat: &mut Chat| {
            emu.feed(&screen.frame(chat, ms(50)).bytes);
            emu.cell_colors(prompt_row(&emu), 0).0
        };
        let submit = |chat: &mut Chat, text: &str| {
            for character in text.chars() {
                chat.key(Key::char(character), ms(10));
            }
            let effects = chat.key(Key::plain(KeyCode::Enter), ms(10));
            effects.into_iter().find_map(|effect| match effect {
                Effect::Check { ticket, .. } => Some(ticket),
                _ => None,
            })
        };
        let refuse = |chat: &mut Chat, ticket: Option<u64>| {
            let ticket = ticket.expect("the disk is asked");
            chat.checked(
                ticket,
                Err("Attachment not found: gone.txt".to_owned()),
                ms(20),
            );
        };

        let ticket = submit(&mut chat, "read @gone.txt");
        assert_eq!(prompt(&mut chat), rgb(theme.prompt), "not refused yet");
        refuse(&mut chat, ticket);
        assert_eq!(chat.composer.text(), "read @gone.txt");
        assert_eq!(prompt(&mut chat), error);
        chat.key(Key::char('!'), ms(30));
        assert_eq!(prompt(&mut chat), error, "typing does not answer it");

        // A submit that is taken does, and a turn has its own color.
        chat.composer.load("");
        submit(&mut chat, "hello");
        assert_eq!(prompt(&mut chat), rgb(theme.prompt_busy));
        let ticket = submit(&mut chat, "and @gone.txt");
        refuse(&mut chat, ticket);
        assert_eq!(prompt(&mut chat), error, "over a turn's");
    }

    #[test]
    fn enter_on_an_emptied_draft_ends_the_prompts_error_color() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.composer_width = screen.composer_width();
        let theme = Theme::default();
        let mut emu = Emu::new(80, 30);
        let mut prompt = |chat: &mut Chat| {
            emu.feed(&screen.frame(chat, ms(50)).bytes);
            emu.cell_colors(prompt_row(&emu), 0).0
        };
        // As in the Python client: an Enter with nothing to send, blanks or
        // no text at all, is a submit with nothing wrong in it.
        for blanks in ["", "  "] {
            for character in "read @gone.txt".chars() {
                chat.key(Key::char(character), ms(10));
            }
            let effects = chat.key(Key::plain(KeyCode::Enter), ms(10));
            let ticket = effects.iter().find_map(|effect| match effect {
                Effect::Check { ticket, .. } => Some(*ticket),
                _ => None,
            });
            chat.checked(
                ticket.expect("the disk is asked"),
                Err("Attachment not found: gone.txt".to_owned()),
                ms(20),
            );
            chat.composer.load(blanks);
            assert_eq!(
                prompt(&mut chat),
                rgb(theme.prompt_error),
                "emptying it does not answer it"
            );
            chat.key(Key::plain(KeyCode::Enter), ms(30));
            assert_eq!(prompt(&mut chat), rgb(theme.prompt), "{blanks:?}");
        }
    }

    #[test]
    fn a_bar_set_under_the_composer_is_drawn_under_it() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        set_bar(&mut chat, "under", &["text:beneath the prompt"]);
        let mut emu = Emu::new(80, 30);
        // Late enough that the notice of the change is gone.
        emu.feed(&screen.frame(&mut chat, Duration::from_secs(60)).bytes);
        let rows = emu.screen_text();
        let under = rows
            .iter()
            .position(|row| row.contains("beneath the prompt"))
            .unwrap_or_else(|| panic!("no bar under the composer in {rows:#?}"));
        assert!(under > prompt_row(&emu), "{rows:#?}");
    }

    #[test]
    fn moving_up_inside_a_long_draft_scrolls_it_only_when_the_caret_leaves_the_view() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.composer_width = screen.composer_width();
        let draft: Vec<String> = (1..=20)
            .map(|line| format!("draft line {line:02}"))
            .collect();
        // Text the editor gave back, which stays text (a paste this long
        // would be one element).
        chat.composer.set_text(&draft.join("\n"));
        let shown = |emu: &Emu, line: &str| emu.screen_text().iter().any(|row| row.contains(line));
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert!(shown(&emu, "draft line 20"), "the caret's line is in view");
        assert!(
            !shown(&emu, "draft line 01"),
            "the draft is taller than the view"
        );
        // Two rows up: the caret is still in view, so the view stays put.
        chat.key(Key::plain(KeyCode::Up), Duration::ZERO);
        chat.key(Key::plain(KeyCode::Up), Duration::ZERO);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert!(shown(&emu, "draft line 20"), "{:#?}", emu.screen_text());
    }

    #[test]
    fn the_spinner_moves_while_a_turn_runs() {
        let (mut screen, mut chat) = screen_and_chat_animated(true);
        connect(&mut chat, &[]);
        send(&mut chat, "hello", Duration::ZERO);
        // The glyph just before the activity's label.
        let spinner = |emu: &Emu| {
            let rows = emu.screen_text();
            rows.iter()
                .find_map(|row| row.split_once(" Processing"))
                .and_then(|(before, _)| before.chars().last())
                .unwrap_or_else(|| panic!("no busy bar in {rows:#?}"))
        };
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        let first = spinner(&emu);
        emu.feed(&screen.frame(&mut chat, SPINNER_TICK).bytes);
        assert_ne!(spinner(&emu), first, "one tick later it has moved on");
    }

    #[test]
    fn a_bar_that_shows_the_last_turns_time_says_how_it_ended() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        set_bar(&mut chat, "top", &["turn_time"]);
        send(&mut chat, "hello", Duration::ZERO);
        chat.turn(
            event(&json!({"type": "error", "content": "Stopped.", "code": "cancelled"})),
            ms(1000),
        );
        chat.turn(
            event(&json!({"type": "done", "model": "model-x"})),
            ms(3000),
        );
        chat.turn(
            TurnUpdate::Ended(TurnEnd {
                delivery: Delivery::Answered,
            }),
            ms(3001),
        );
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::from_secs(60)).bytes);
        assert_eq!(
            emu.count("stopped after 3.0s"),
            1,
            "{:#?}",
            emu.screen_text()
        );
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

    fn admin_catalog() -> nym_core::command::Catalog {
        let entries = corpus::json("commands/catalog-admin.json");
        nym_core::command::Catalog::new(entries.as_array().expect("a list"))
    }

    fn form_response(id: &str) -> nym_protocol::CommandOutcome {
        let fixture = corpus::json(format!("forms/fixtures/{id}.json"));
        serde_json::from_value(fixture["response"].clone()).expect("a command result")
    }

    fn type_text(chat: &mut Chat, text: &str) {
        for character in text.chars() {
            chat.key(Key::char(character), Duration::ZERO);
        }
    }

    #[test]
    fn the_slash_panel_is_drawn_under_the_composer_and_never_reaches_scrollback() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.catalog = admin_catalog();
        // A short window: the panel gets what is left under the composer.
        let size = Size {
            columns: 80,
            rows: 12,
        };
        screen.engine.resize(size, false);
        chat.composer_width = screen.composer_width();
        let mut emu = Emu::new(80, 12);
        for index in 0..30 {
            chat.session.note(&format!("earlier line {index}"));
        }
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        type_text(&mut chat, "/");
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        let rows = emu.screen_text();
        let help = rows
            .iter()
            .position(|row| row.contains("/help"))
            .unwrap_or_else(|| panic!("no panel in {rows:#?}"));
        assert!(help > prompt_row(&emu), "{rows:#?}");
        assert!(rows.iter().any(|row| row.contains("more, keep typing")));
        // Narrowed, then closed: nothing of it is left anywhere.
        type_text(&mut chat, "thread re");
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert_eq!(emu.count("/thread rename"), 1, "{:#?}", emu.screen_text());
        chat.key(Key::plain(KeyCode::Escape), Duration::ZERO);
        chat.tick(Duration::from_millis(100));
        emu.feed(&screen.frame(&mut chat, Duration::from_millis(100)).bytes);
        assert_eq!(emu.count("/thread rename"), 0, "{:#?}", emu.all_text());
        assert_eq!(emu.count("/help"), 0, "{:#?}", emu.all_text());
        assert_eq!(emu.count("earlier line 29"), 1);
    }

    #[test]
    fn the_queued_panel_is_under_the_composer_above_the_slash_panel_and_never_in_scrollback() {
        // D122.
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.catalog = admin_catalog();
        chat.composer_width = screen.composer_width();
        let mut emu = Emu::new(80, 30);
        for text in ["first\r", "second\r"] {
            for character in text.chars() {
                let key = if character == '\r' {
                    Key::plain(KeyCode::Enter)
                } else {
                    Key::char(character)
                };
                chat.key(key, Duration::ZERO);
            }
        }
        assert!(chat.busy.is_some(), "a turn runs; the second waits");
        type_text(&mut chat, "/");
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        let rows = emu.screen_text();
        let find = |needle: &str| {
            rows.iter()
                .position(|row| row.starts_with(needle))
                .unwrap_or_else(|| panic!("no {needle:?} in {rows:#?}"))
        };
        let queued = find("queued 1: second");
        let slash = find("/help");
        assert!(prompt_row(&emu) < queued && queued < slash, "{rows:#?}");
        // Down moves among the commands: the row does not claim it.
        assert_eq!(rows[queued], "queued 1: second");
        // Down on an empty composer takes it back: the panel goes, and
        // nothing of it was ever printed above.
        chat.key(Key::ctrl('u'), Duration::ZERO);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert_eq!(emu.count("queued 1: second (Down takes it back)"), 1);
        chat.key(Key::plain(KeyCode::Down), Duration::ZERO);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        assert_eq!(chat.composer.text(), "second");
        assert_eq!(emu.count("queued 1:"), 0, "{:#?}", emu.all_text());
    }

    /// Nothing in a path is markdown.
    #[test]
    fn the_path_of_a_written_file_is_printed_exactly_as_it_is() {
        for path in [
            "/home/me/my__export__file_1.md",
            "/home/me/a *b* `c` ~~d~~.md",
            "/home/me/[a](b) <x> \\_y_.json",
            r"C:\Users\me\_notes_\__init__.jsonl",
        ] {
            let (mut screen, mut chat) = screen_and_chat();
            connect(&mut chat, &[]);
            send(&mut chat, "hello", ms(1));
            chat.turn(TurnUpdate::Claimed, ms(2));
            chat.turn(event(&json!({"type": "done"})), ms(3));
            type_text(&mut chat, "/export md");
            chat.key(Key::plain(KeyCode::Enter), Duration::ZERO);
            chat.local_done(Ok(Saved {
                said: "Exported 2 messages (Markdown, 1 KB) to".to_owned(),
                path: path.to_owned(),
            }));
            let mut emu = Emu::new(80, 30);
            emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
            let rows = emu.all_text();
            let at = rows
                .iter()
                .position(|row| row.contains("Exported 2 messages"))
                .expect("the answer");
            assert_eq!(rows[at + 1].trim(), path, "{rows:#?}");
        }
    }

    #[test]
    fn a_usage_hint_is_drawn_after_an_exact_spelling() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.catalog = admin_catalog();
        chat.composer_width = screen.composer_width();
        type_text(&mut chat, "/thread rename");
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        let row = &emu.screen_text()[prompt_row(&emu)];
        assert!(row.contains("/thread rename <title>"), "{row:?}");
    }

    #[test]
    fn a_form_is_drawn_under_the_composer_and_its_secret_step_is_masked() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.catalog = admin_catalog();
        chat.composer_width = screen.composer_width();
        type_text(&mut chat, "/provider setup mistral");
        chat.key(Key::plain(KeyCode::Enter), Duration::ZERO);
        chat.command_done(Ok(form_response("chain-first-step")), Duration::ZERO);
        type_text(&mut chat, "sk-SCREEN-SECRET-9876");
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        let rows = emu.screen_text();
        let title = rows
            .iter()
            .position(|row| row.contains("Setup: Mistral AI"))
            .unwrap_or_else(|| panic!("no form in {rows:#?}"));
        // The composer holds the value, masked; the form is under it.
        let composer = rows
            .iter()
            .position(|row| row.contains('\u{2022}'))
            .unwrap_or_else(|| panic!("no masked value in {rows:#?}"));
        assert!(title > composer, "under the composer: {rows:#?}");
        assert_eq!(emu.count("SCREEN-SECRET"), 0, "{rows:#?}");
    }

    #[test]
    fn a_hint_from_a_command_is_in_the_bar_at_once() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.catalog = admin_catalog();
        type_text(&mut chat, "/think high");
        chat.key(Key::plain(KeyCode::Enter), Duration::ZERO);
        chat.command_done(Ok(form_response("hint-reasoning")), Duration::ZERO);
        type_text(&mut chat, "/model claude-sonnet-5-5");
        chat.key(Key::plain(KeyCode::Enter), Duration::ZERO);
        chat.command_done(Ok(form_response("hint-model")), Duration::ZERO);
        let mut emu = Emu::new(120, 30);
        let size = Size {
            columns: 120,
            rows: 30,
        };
        screen.engine.resize(size, false);
        emu.feed(&screen.frame(&mut chat, Duration::from_secs(60)).bytes);
        let bar = emu
            .screen_text()
            .into_iter()
            .find(|row| row.contains("Ready"))
            .expect("the bar");
        assert!(bar.contains("Ready | claude-sonnet-5-5/high | "), "{bar}");
    }

    fn said(text: &str) -> nym_protocol::CommandOutcome {
        serde_json::from_value(
            json!({"success": true, "level": "info", "markdown": text, "command": "x"}),
        )
        .expect("a command result")
    }

    /// Connected in a window of `columns` by `rows`, holding the recorded
    /// catalog, with the first frame painted.
    fn window(columns: u16, rows: u16) -> (Screen, Chat, Emu) {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.catalog = admin_catalog();
        screen.engine.resize(Size { columns, rows }, false);
        chat.composer_width = screen.composer_width();
        let mut emu = Emu::new(usize::from(columns), usize::from(rows));
        emu.feed(&screen.frame(&mut chat, ms(0)).bytes);
        (screen, chat, emu)
    }

    /// `/status` typed and run, answered with `text`.
    fn status_answered(chat: &mut Chat, text: &str, now: Duration) {
        type_text(chat, "/status");
        chat.key(Key::plain(KeyCode::Enter), now);
        assert_eq!(
            chat.command_running(),
            Some("/status"),
            "the command is out"
        );
        chat.command_done(Ok(said(text)), now);
    }

    fn running_bash() -> TurnUpdate {
        event(&json!({"type": "tool_call", "id": "a", "name": "bash",
            "args": {"command": "sleep 5"}}))
    }

    /// The running call lands, the reply says one more thing and the turn
    /// ends; the last frame is painted.
    fn bash_lands_and_the_turn_ends(screen: &mut Screen, chat: &mut Chat, emu: &mut Emu) {
        chat.turn(
            event(&json!({"type": "tool_result", "id": "a", "name": "bash",
                "result": "done", "duration_ms": 5000})),
            ms(700),
        );
        chat.turn(
            event(&json!({"type": "response", "content": "All done."})),
            ms(800),
        );
        chat.turn(event(&json!({"type": "done", "model": "m"})), ms(900));
        chat.turn(
            TurnUpdate::Ended(TurnEnd {
                delivery: Delivery::Answered,
            }),
            ms(901),
        );
        emu.feed(&screen.frame(chat, Duration::from_secs(60)).bytes);
    }

    fn paragraphs(prefix: &str, count: usize) -> String {
        (0..count)
            .map(|index| format!("{prefix} {index}"))
            .collect::<Vec<_>>()
            .join("\n\n")
    }

    fn tool_rows(emu: &Emu) -> Vec<String> {
        emu.all_text()
            .into_iter()
            .filter(|row| row.contains("bash(command="))
            .collect()
    }

    #[test]
    fn a_long_result_under_a_running_tool_call_never_prints_the_call_twice() {
        for count in [0, 40] {
            let (mut screen, mut chat, mut emu) = window(80, 24);
            send(&mut chat, "run it", ms(1));
            chat.turn(running_bash(), ms(2));
            emu.feed(&screen.frame(&mut chat, ms(3)).bytes);
            if count > 0 {
                status_answered(&mut chat, &paragraphs("status line", count), ms(4));
                emu.feed(&screen.frame(&mut chat, ms(5)).bytes);
                emu.feed(&screen.frame(&mut chat, ms(600)).bytes);
            }
            bash_lands_and_the_turn_ends(&mut screen, &mut chat, &mut emu);
            let rows = tool_rows(&emu);
            assert_eq!(rows.len(), 1, "{count} paragraphs: {rows:#?}");
            assert!(rows[0].contains("5.0s"), "in its final form: {rows:#?}");
            if count > 0 {
                // The result is printed whole, once, after the reply.
                assert_eq!(emu.count("status line 39"), 1);
                assert_eq!(emu.count("status line 0"), 1);
                assert!(row_of(&emu, "All done.") < row_of(&emu, "status line 0"));
            }
        }
    }

    #[test]
    fn a_long_result_under_an_open_reply_is_drawn_collapsed_and_the_reply_stays_in_view() {
        let (mut screen, mut chat, mut emu) = window(80, 24);
        send(&mut chat, "write", ms(1));
        chat.turn(
            event(&json!({"type": "response", "content": "The reply is being written"})),
            ms(2),
        );
        emu.feed(&screen.frame(&mut chat, ms(3)).bytes);
        status_answered(&mut chat, &paragraphs("help row", 40), ms(4));
        chat.turn(
            event(&json!({"type": "response", "content": " and goes on."})),
            ms(5),
        );
        emu.feed(&screen.frame(&mut chat, ms(6)).bytes);
        let rows = emu.screen_text();
        let shown = |needle: &str| rows.iter().any(|row| row.contains(needle));
        assert!(shown("and goes on."), "the reply is in view: {rows:#?}");
        assert!(shown("› /status"), "{rows:#?}");
        assert!(shown("help row 0"), "{rows:#?}");
        assert!(!shown("help row 39"), "{rows:#?}");
        assert!(shown("more rows print when the reply ends"), "{rows:#?}");
        // When the reply ends the result is printed whole, once.
        chat.turn(event(&json!({"type": "done", "model": "m"})), ms(7));
        chat.turn(
            TurnUpdate::Ended(TurnEnd {
                delivery: Delivery::Answered,
            }),
            ms(8),
        );
        emu.feed(&screen.frame(&mut chat, Duration::from_secs(60)).bytes);
        for needle in ["help row 0", "help row 20", "help row 39", "› /status"] {
            assert_eq!(emu.count(needle), 1, "{needle}: {:#?}", emu.all_text());
        }
        assert_eq!(emu.count("more rows print when the reply ends"), 0);
        assert!(row_of(&emu, "and goes on.") < row_of(&emu, "help row 0"));
    }

    #[test]
    fn leaving_while_the_reply_is_open_prints_a_held_result_whole() {
        let (mut screen, mut chat, mut emu) = window(80, 24);
        send(&mut chat, "write", ms(1));
        chat.turn(
            event(&json!({"type": "response", "content": "Still writing"})),
            ms(2),
        );
        status_answered(&mut chat, &paragraphs("kept row", 30), ms(3));
        emu.feed(&screen.frame(&mut chat, ms(4)).bytes);
        assert_eq!(emu.count("more rows print when the reply ends"), 1);
        emu.feed(&screen.leave(&mut chat, ms(5)).bytes);
        assert_eq!(emu.count("more rows print when the reply ends"), 0);
        for needle in ["Still writing", "kept row 0", "kept row 29"] {
            assert_eq!(emu.count(needle), 1, "{needle}: {:#?}", emu.all_text());
        }
        assert!(row_of(&emu, "Still writing") < row_of(&emu, "kept row 0"));
    }

    #[test]
    fn a_large_result_under_an_open_reply_is_rendered_once_not_on_every_frame() {
        let (mut screen, mut chat, _) = window(120, 40);
        send(&mut chat, "work", ms(1));
        let line = "x".repeat(99);
        let big = vec![line; 10_000].join("\n");
        status_answered(&mut chat, &big, ms(2));
        let mut time = |at: u64| {
            let start = std::time::Instant::now();
            let frame = screen.frame(&mut chat, ms(at));
            (start.elapsed(), frame.bytes.len())
        };
        // The first frame renders the result; later ones draw what it kept.
        let (first, _) = time(100);
        let later: Vec<_> = (2..6).map(|tick| time(tick * 100)).collect();
        assert!(
            later.iter().all(|(took, _)| *took * 10 < first),
            "first {first:?}, later {later:?}"
        );
    }

    #[test]
    fn an_open_panel_never_forces_a_running_tool_row_into_scrollback() {
        // A short window: the running call fits above the composer, not
        // above the panel too.
        let (mut screen, mut chat, mut emu) = window(80, 12);
        send(&mut chat, "run it", ms(1));
        chat.turn(
            event(&json!({"type": "response", "content": "Let me check.\n\n"})),
            ms(2),
        );
        chat.turn(running_bash(), ms(3));
        emu.feed(&screen.frame(&mut chat, ms(4)).bytes);
        type_text(&mut chat, "/");
        emu.feed(&screen.frame(&mut chat, ms(5)).bytes);
        assert!(
            emu.screen_text().iter().any(|row| row.contains("/help")),
            "the panel is up: {:#?}",
            emu.screen_text()
        );
        emu.feed(&screen.frame(&mut chat, ms(600)).bytes);
        chat.key(Key::ctrl('u'), ms(601));
        bash_lands_and_the_turn_ends(&mut screen, &mut chat, &mut emu);
        let rows = tool_rows(&emu);
        assert_eq!(rows.len(), 1, "{rows:#?}");
        assert!(rows[0].contains("5.0s"), "{rows:#?}");
    }

    #[test]
    fn a_new_thread_is_drawn_from_its_start_even_before_its_replay() {
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        let mut emu = Emu::new(80, 30);
        send(&mut chat, "old question", ms(1));
        chat.turn(
            event(&json!({"type": "response", "content": "Old answer."})),
            ms(2),
        );
        chat.turn(event(&json!({"type": "done", "model": "m"})), ms(3));
        chat.turn(
            TurnUpdate::Ended(TurnEnd {
                delivery: Delivery::Answered,
            }),
            ms(4),
        );
        emu.feed(&screen.frame(&mut chat, ms(5)).bytes);
        assert_eq!(emu.count("Old answer."), 1);
        // Another thread of the same shape is the session's now, and a
        // frame is painted before the replay that switch asks for.
        let mut session = nym_core::state::Session::new(Some("thread-2".to_owned()));
        session.start_turn("new question", Vec::new(), ms(6));
        session.apply(
            &nym_core::event::parse(
                r#"{"type": "response", "content": "New answer."}"#,
                Some("thread-2"),
            )
            .expect("an event"),
            ms(7),
        );
        session.apply(
            &nym_core::event::parse(r#"{"type": "done", "model": "m"}"#, Some("thread-2"))
                .expect("an event"),
            ms(8),
        );
        chat.session = session;
        screen.new_thread();
        emu.feed(&screen.frame(&mut chat, ms(9)).bytes);
        assert_eq!(emu.count("new question"), 1, "{:#?}", emu.all_text());
        assert_eq!(emu.count("New answer."), 1, "{:#?}", emu.all_text());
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

    /// A clean turn for `message` that answers `reply`.
    fn answered_turn(chat: &mut Chat, message: &str, reply: &str) {
        send(chat, message, ms(1));
        chat.turn(event(&json!({"type": "response", "content": reply})), ms(2));
        chat.turn(event(&json!({"type": "done", "model": "m"})), ms(3));
        chat.turn(
            TurnUpdate::Ended(TurnEnd {
                delivery: Delivery::Answered,
            }),
            ms(4),
        );
    }

    #[test]
    fn a_new_look_shows_in_the_live_region_at_once_and_in_scrollback_on_a_replay() {
        // F5.
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        answered_turn(&mut chat, "hello", "Hi.");
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::from_secs(60)).bytes);
        let echo = |emu: &Emu| {
            emu.screen_text()
                .iter()
                .position(|row| row.starts_with("› hello"))
                .expect("the echo")
        };
        let default = rgb(Theme::default().prompt);
        assert_eq!(emu.cell_colors(echo(&emu), 0).0, default);
        assert_eq!(emu.cell_colors(prompt_row(&emu), 0).0, default);

        let mut look = crate::look::Appearance::default();
        look.colors
            .insert("prompt".to_owned(), "#FF0000".to_owned());
        chat.customized(
            "/theme set prompt #ff0000",
            "Set prompt to #FF0000.",
            Ok(look),
        );
        emu.feed(&screen.frame(&mut chat, Duration::from_secs(60)).bytes);
        let red = rgb(Color::Rgb(255, 0, 0));
        assert_eq!(
            emu.cell_colors(prompt_row(&emu), 0).0,
            red,
            "the composer at once"
        );
        assert_eq!(
            emu.cell_colors(echo(&emu), 0).0,
            default,
            "a printed row is never rewritten"
        );
        emu.feed(&screen.replay(&mut chat, Duration::from_secs(60)).bytes);
        assert_eq!(
            emu.cell_colors(echo(&emu), 0).0,
            red,
            "a replay draws it anew"
        );
    }

    #[test]
    fn a_copy_goes_out_with_the_next_frame_and_leaves_nothing_on_screen() {
        // C1.
        let (mut screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        chat.terminal.info.clipboard = Clipboard::Unknown;
        answered_turn(&mut chat, "hello", "Copy *this* reply.");
        let mut emu = Emu::new(80, 30);
        emu.feed(&screen.frame(&mut chat, Duration::from_secs(60)).bytes);
        for character in "/copy".chars() {
            chat.key(Key::char(character), ms(10));
        }
        chat.key(Key::plain(KeyCode::Enter), ms(10));
        let frame = screen.frame(&mut chat, Duration::from_secs(60));
        assert!(
            frame.bytes.starts_with(b"\x1b]52;c;"),
            "first, in the same write"
        );
        emu.feed(&frame.bytes);
        assert_eq!(emu.clipboard_writes(), ["Copy *this* reply."]);
        assert_eq!(emu.count("52;c"), 0);
        assert_eq!(
            emu.count("Sent the reply to the terminal's clipboard (18 characters)."),
            1
        );
        emu.feed(&screen.frame(&mut chat, Duration::from_secs(61)).bytes);
        assert_eq!(emu.clipboard_writes().len(), 1, "once");
    }

    #[test]
    fn the_transcript_for_a_pager_is_every_row_in_full_with_colors_and_no_link_escapes() {
        // X1.
        let info = TerminalInfo::modern();
        let look = Look {
            caps: nym_render::RenderCaps {
                unicode: true,
                hyperlinks: true,
                color: true,
            },
            info: info.clone(),
            animation: true,
        };
        let size = Size {
            columns: 60,
            rows: 20,
        };
        let mut screen = Screen::new(Engine::new(info, size), look);
        let (_, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        let thought = "a long line of reasoning that a preview would cut short ".repeat(3);
        send(&mut chat, "hello", ms(1));
        chat.turn(
            event(&json!({"type": "thinking", "content": thought})),
            ms(2),
        );
        chat.turn(
            event(&json!({"type": "response", "content": "See [the site](https://example.com)."})),
            ms(3),
        );
        let _ = screen.frame(&mut chat, ms(4));
        let text = screen.transcript_text(&chat);
        assert!(
            !text.contains("\x1b]8;"),
            "no hyperlink escapes for a pager"
        );
        assert!(text.contains("https://example.com"), "the address as text");
        assert!(text.contains("\x1b["), "colors");
        let mut plain = Emu::new(60, 200);
        plain.feed(text.replace('\n', "\r\n").as_bytes());
        let shown = plain
            .copy_text()
            .split_whitespace()
            .filter(|word| *word != "│")
            .collect::<Vec<_>>()
            .join(" ");
        assert!(shown.contains(thought.trim()), "thinking in full: {shown}");
        assert!(shown.contains("› hello"), "{shown}");
        assert!(text.ends_with('\n'));
    }

    /// Connected with `thread` open, listed under `listed`, and the
    /// overview's thread section `overview` (`None`: it could not be read).
    fn opened(thread: &str, listed: &str, overview: Option<serde_json::Value>) -> Chat {
        opened_with(
            thread,
            listed,
            overview.map(|section| json!({"thread": section})),
        )
    }

    /// The same with the whole overview.
    fn opened_with(thread: &str, listed: &str, overview: Option<serde_json::Value>) -> Chat {
        let (_, mut chat) = screen_and_chat();
        chat.phase = Phase::Connecting;
        chat.connected(
            Connected {
                identity: Identity::default(),
                origin: crate::config::Origin::default(),
                latency_ms: 1,
                warnings: Vec::new(),
                opened: Some(super::super::model::Opened {
                    thread: crate::threads::ThreadRef {
                        id: thread.to_owned(),
                        title: listed.to_owned(),
                        updated_at: String::new(),
                        created_at: String::new(),
                    },
                    history: json!([]),
                    status: None,
                    overview: overview.map_or_else(
                        || Err("not read".to_owned()),
                        |value| Ok(serde_json::from_value(value).expect("an overview")),
                    ),
                }),
                account: None,
                backend_version: String::new(),
            },
            Duration::ZERO,
        );
        chat
    }

    #[test]
    fn the_window_title_is_the_threads_own_title_else_the_clients_name() {
        // TH09: the Python client's `_open_thread_title() or APP_TITLE`.
        let (_, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        assert_eq!(window_title(&chat), "Nymeria", "no thread open");
        assert_eq!(
            window_title(&opened("thread-1", "Fixture notes", None)),
            "Fixture notes",
            "the thread list's title"
        );
        assert_eq!(
            window_title(&opened(
                "thread-1",
                "Listed",
                Some(json!({"title": "From the overview"}))
            )),
            "From the overview",
            "the bar's title"
        );
        // Known only by its id, or by the placeholder: none of its own.
        assert_eq!(
            window_title(&opened("thread-1", "", Some(json!({})))),
            "Nymeria"
        );
        assert_eq!(window_title(&opened("1a2b3c4d5e6f", "", None)), "Nymeria");
        // An id longer than its short form, which the overview has no title
        // for: neither the id nor its first eight characters is one.
        let id = "telegram_5559876543";
        for placeholder in ["", id, "telegram"] {
            for overview in [json!({}), json!({"title": placeholder})] {
                assert_eq!(
                    window_title(&opened(id, placeholder, Some(overview.clone()))),
                    "Nymeria",
                    "{placeholder:?} {overview}"
                );
            }
        }
        assert_eq!(
            window_title(&opened("t", "", Some(json!({"title": "1a2b3c4d"})))),
            "1a2b3c4d",
            "an id-like title of another thread is a title"
        );
        assert_eq!(
            window_title(&opened("thread-1", "New Chat", None)),
            "Nymeria"
        );
        for blank in ["  ", "\u{200b}\u{1b}[31m"] {
            assert_eq!(
                window_title(&opened("thread-1", blank, None)),
                "Nymeria",
                "nothing of it shows: {blank:?}"
            );
            assert_eq!(
                window_title(&opened("thread-1", "", Some(json!({"title": blank})))),
                "Nymeria",
                "nor from the overview: {blank:?}"
            );
            assert_eq!(
                window_title(&opened("thread-1", "Listed", Some(json!({"title": blank})))),
                "Listed",
                "a title that shows beats one that does not"
            );
        }
        // A title this session heard (a first turn, the feed) wins.
        let mut chat = opened("thread-1", "Fixture notes", None);
        chat.title = Some("Renamed".to_owned());
        assert_eq!(window_title(&chat), "Renamed");
    }

    #[test]
    fn the_short_id_stands_in_only_where_no_title_is_known() {
        let bar = |chat: &Chat| status_input(chat, None, Duration::ZERO).thread;
        let named = |text: &str| Some(text.to_owned());
        let id = "telegram_5559876543";
        // What the server sends when it could not read the thread's part:
        // its defaults, and the part named as failed.
        let failed = json!({
            "thread": {"id": id, "title": "New Chat", "title_source": "default"},
            "section_errors": {"thread": "timed out"},
        });
        let chat = opened_with(id, "Fixture notes", Some(failed.clone()));
        assert_eq!(bar(&chat), named("Fixture notes"), "the list's title");
        assert_eq!(window_title(&chat), "Fixture notes");
        let chat = opened(id, "Fixture notes", Some(json!({})));
        assert_eq!(bar(&chat), named("Fixture notes"));
        let chat = opened(id, "Fixture notes", Some(json!({"title": "Newer"})));
        assert_eq!(bar(&chat), named("Newer"), "the overview is newer");
        // No title anywhere: the short id, and the window the client's name.
        for overview in [None, Some(failed), Some(json!({"thread": {}}))] {
            let chat = opened_with(id, "", overview);
            assert_eq!(bar(&chat), named("telegram"));
            assert_eq!(window_title(&chat), "Nymeria");
        }
        let (_, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        assert_eq!(bar(&chat), None, "no thread");
    }

    #[test]
    fn the_script_snapshot_names_the_thread_to_be_created_and_a_watched_turn_as_busy() {
        let snapshot = |screen: &Screen, chat: &Chat| -> serde_json::Value {
            serde_json::from_str(&screen.script_snapshot(chat)).expect("JSON")
        };
        // No thread yet: the id its first message creates it under.
        let (screen, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        assert_eq!(snapshot(&screen, &chat)["thread"]["id"], json!("id"));
        assert_eq!(snapshot(&screen, &chat)["busy"], json!(false));
        // A launch still waiting is disconnected, also when something
        // answers at the address and the bar reads `api error`.
        let (screen, mut chat) = screen_and_chat();
        for failing in [true, false] {
            chat.waiting("Not ready yet.", failing);
            let shown = snapshot(&screen, &chat);
            assert_eq!(shown["connection"]["disconnected"], json!(true), "{shown}");
            let label = if failing { "api error" } else { "disconnected" };
            assert_eq!(shown["connection"]["label"], json!(label));
        }
        // A thread opened while a turn started elsewhere runs on it.
        let (screen, mut chat) = screen_and_chat();
        chat.phase = Phase::Connecting;
        let turn = nym_core::watch::TurnView {
            turn_id: "turn-a".to_owned(),
            live: true,
            last_seq: 3,
            truncated: false,
            anchor: Some("m-1".to_owned()),
            autonomous: false,
            source_label: String::new(),
        };
        chat.connected(
            Connected {
                identity: Identity::default(),
                origin: crate::config::Origin::default(),
                latency_ms: 1,
                warnings: Vec::new(),
                opened: Some(super::super::model::Opened {
                    thread: crate::threads::ThreadRef {
                        id: "thread-1".to_owned(),
                        title: "Fixture notes".to_owned(),
                        updated_at: String::new(),
                        created_at: String::new(),
                    },
                    history: json!([{"role": "user", "content": "hi", "message_id": "m-1"}]),
                    status: Some(nym_core::watch::Status { turn: Some(turn) }),
                    overview: Err("not asked".to_owned()),
                }),
                account: None,
                backend_version: String::new(),
            },
            Duration::ZERO,
        );
        assert!(chat.busy.is_none(), "no turn of its own");
        assert_eq!(snapshot(&screen, &chat)["thread"]["id"], json!("thread-1"));
        assert_eq!(snapshot(&screen, &chat)["busy"], json!(true));
    }

    /// What `GET /overview` answers on a backend in use.
    fn account() -> Overview {
        let read = include_str!("../../../nym-render/tests/fixtures/account_overview.json");
        serde_json::from_str(read).expect("the fixture")
    }

    /// R1: the panel of a session with no thread, and the same one again on
    /// a replay, its starter included.
    #[test]
    fn with_no_thread_open_the_welcome_is_about_the_account() {
        let (mut screen, mut chat) = screen_and_chat();
        connect_to_account(&mut chat, &[], Some(Ok(account())));
        let mut emu = Emu::new(80, 60);
        emu.feed(&screen.frame(&mut chat, Duration::ZERO).bytes);
        let printed = emu.all_text();
        let row = |label: &str| {
            let of = |row: &&String| row.starts_with(&format!("│   {label} "));
            printed.iter().find(of).map(|row| row.trim_end())
        };
        assert_eq!(row("Thread"), None, "{printed:#?}");
        assert_eq!(row("Context"), None);
        assert!(row("Model").is_some_and(|row| row.contains("claude-opus-5-5 (Adaptive High)")));
        assert!(row("Threads").is_some_and(|row| row.contains("42 · 1 working now")));
        assert!(row("Backend").is_some_and(|row| row.contains("v0.2.0-beta.8")));
        assert_eq!(emu.count("A new thread starts with your first message."), 1);
        // The one the new thread's id (`id` here) draws, and no other.
        let asked = |emu: &Emu| {
            let starters = account().starters.into_iter();
            starters
                .filter_map(|starter| starter["question"].as_str().map(str::to_owned))
                .filter(|question| emu.count(question) > 0)
                .collect::<Vec<_>>()
        };
        let first = asked(&emu);
        assert_eq!(first, ["What should I remember?"]);
        emu.feed(&screen.replay(&mut chat, Duration::ZERO).bytes);
        assert_eq!(asked(&emu), first, "a replay does not draw again");
    }

    /// R2: nothing known of the account leaves its rows out, and only a
    /// failure is said.
    #[test]
    fn an_account_that_cannot_be_read_leaves_its_rows_out_and_says_why() {
        let (_, mut chat) = screen_and_chat();
        connect(&mut chat, &[]);
        let quiet = welcome(&chat);
        assert_eq!(
            quiet,
            WelcomeInfo {
                backend_url: "http://backend.test".to_owned(),
                connection: Connection::Ok {
                    latency_ms: Some(1)
                },
                user: quiet.user.clone(),
                account: Some(nym_render::welcome::AccountInfo {
                    version: "0.2.0-beta.8".to_owned(),
                    ..Default::default()
                }),
                ..WelcomeInfo::default()
            }
        );
        let (_, mut chat) = screen_and_chat();
        let why = "HTTP 500: overview exploded".to_owned();
        connect_to_account(&mut chat, &[], Some(Err(why)));
        assert_eq!(
            welcome(&chat),
            WelcomeInfo {
                failures: vec!["the account: HTTP 500: overview exploded".to_owned()],
                ..quiet
            }
        );
        assert_eq!(status_input(&chat, None, Duration::ZERO).model, None);
    }

    /// The bar names what a new thread starts with; the thread the first
    /// message makes keeps it until its turn reports its own, and has the
    /// panel a thread has.
    #[test]
    fn the_bar_shows_the_default_model_until_the_new_threads_turn_names_one() {
        let (_, mut chat) = screen_and_chat();
        connect_to_account(&mut chat, &[], Some(Ok(account())));
        let bar = |chat: &Chat| {
            let input = status_input(chat, None, Duration::ZERO);
            (input.thread, input.model, input.reasoning)
        };
        let named = |text: &str| Some(text.to_owned());
        let (model, reasoning) = (named("claude-opus-5-5"), named("think high"));
        assert_eq!(bar(&chat), (None, model.clone(), reasoning.clone()));
        assert_eq!(window_title(&chat), "Nymeria");
        send(&mut chat, "hello", ms(1));
        chat.turn(TurnUpdate::Claimed, ms(2));
        assert_eq!(bar(&chat), (named("id"), model, reasoning.clone()));
        let panel = welcome(&chat);
        assert_eq!((panel.account, panel.title), (None, named("New Chat")));
        chat.turn(event(&json!({"type": "done", "model": "m"})), ms(3));
        assert_eq!(bar(&chat), (named("id"), named("m"), reasoning));
        // Another thread's overview that could not be read says nothing of
        // its model, so nothing is claimed.
        chat.overview = Some(Err("not read".to_owned()));
        chat.session.model.clear();
        assert_eq!(bar(&chat), (named("id"), None, None));
    }

    /// The bar names the model the next message gets: a turn that ran on
    /// the one before does not bring it back when it ends, and neither does
    /// a hint outlive what the server says after it.
    #[test]
    fn a_model_changed_during_a_turn_stays_in_the_bar_when_the_turn_ends() {
        let (_, mut chat) = screen_and_chat();
        connect_to_account(&mut chat, &[], Some(Ok(account())));
        chat.catalog = admin_catalog();
        send(&mut chat, "hello", ms(1));
        chat.turn(TurnUpdate::Claimed, ms(2));
        let overview = |model: &str, effort: &str| -> Overview {
            let read = json!({"llm": {"model": model, "thinking_label": effort},
                              "threads": {"active_count": 2}});
            serde_json::from_value(read).expect("an overview")
        };
        assert!(chat.overview_refreshed("id", false, Ok(overview("old", "low"))));
        let bar = |chat: &Chat| {
            let input = status_input(chat, None, Duration::ZERO);
            (input.model.unwrap_or_default(), input.reasoning)
        };
        let think = |effort: &str| Some(format!("think {effort}"));
        assert_eq!(bar(&chat), ("old".to_owned(), think("low")));

        // Changed while the turn runs: at once, by the command's own word.
        type_text(&mut chat, "/model claude-sonnet-5-5 thread");
        chat.key(Key::plain(KeyCode::Enter), ms(3));
        chat.command_done(Ok(form_response("hint-model")), ms(4));
        assert_eq!(bar(&chat).0, "claude-sonnet-5-5");
        // The turn ends naming the model it ran on.
        chat.turn(event(&json!({"type": "done", "model": "old"})), ms(5));
        assert_eq!(bar(&chat).0, "claude-sonnet-5-5");
        // Read again, the server's word stands, its effort included, also
        // over a hint: here it was changed once more from elsewhere.
        let Some(Effect::Poll { thread_id, number }) = chat.tick(ms(6)).pop() else {
            panic!("the command had it read again");
        };
        assert!(chat.polled(
            thread_id.as_deref(),
            number,
            None,
            Some(overview("newest", "max"))
        ));
        assert_eq!(bar(&chat), ("newest".to_owned(), think("max")));
        let input = status_input(&chat, None, Duration::ZERO);
        assert_eq!(input.active_threads, Some(2));

        // An answer that names no model leaves the last one heard of.
        type_text(&mut chat, "/model claude-sonnet-5-5 thread");
        chat.key(Key::plain(KeyCode::Enter), ms(7));
        chat.command_done(Ok(form_response("hint-model")), ms(8));
        let Some(Effect::Poll { thread_id, number }) = chat.tick(ms(8)).pop() else {
            panic!("the command had it read again");
        };
        let nothing = Some(Overview::default());
        assert!(chat.polled(thread_id.as_deref(), number, None, nothing));
        assert_eq!(bar(&chat), ("claude-sonnet-5-5".to_owned(), None));
    }

    /// The live figures of a turn do not count its turns: the server's count
    /// stands until the turn's end gives a new one, and only for a sliding
    /// window.
    #[test]
    fn a_sliding_windows_turns_stay_in_the_bar_while_a_turn_runs() {
        let (_, mut chat) = screen_and_chat();
        connect_to_account(&mut chat, &[], Some(Ok(account())));
        send(&mut chat, "hello", ms(1));
        chat.turn(TurnUpdate::Claimed, ms(2));
        let read = json!({"context": {"total_tokens": 10, "context_limit": 1000,
                                      "context_cycles": 3, "sliding_window_cycles": 5}});
        let overview: Overview = serde_json::from_value(read).expect("an overview");
        assert!(chat.overview_refreshed("id", false, Ok(overview)));
        let held = |chat: &Chat| {
            let context = status_input(chat, None, Duration::ZERO).usage.context;
            (context.used, context.turns.map(|turns| turns.held))
        };
        assert_eq!(held(&chat), (Some(10.0), Some(3.0)));
        let usage = |used: u64, mode: &str| {
            event(&json!({"type": "context_usage", "total_tokens": used,
                          "context_limit": 1000, "context_management": mode}))
        };
        chat.turn(usage(20, "sliding_window"), ms(3));
        assert_eq!(held(&chat), (Some(20.0), Some(3.0)));
        chat.turn(usage(30, "auto_compact"), ms(4));
        assert_eq!(held(&chat), (Some(30.0), None));
        chat.turn(
            event(&json!({"type": "done", "context_stats": {
                "total_tokens": 40, "context_limit": 1000, "context_management": "sliding_window",
                "context_cycles": 4, "sliding_window_cycles": 5}})),
            ms(5),
        );
        assert_eq!(held(&chat), (Some(40.0), Some(4.0)));
    }

    /// A thread a command wrote to before the first message is what the
    /// panel is about, as it is what leaving offers to resume.
    #[test]
    fn a_thread_a_command_wrote_to_has_the_panel_a_thread_has() {
        let (_, mut chat) = screen_and_chat();
        connect_to_account(&mut chat, &[], Some(Ok(account())));
        chat.overview = Some(Ok(overview_with("m", "New Chat")));
        let panel = welcome(&chat);
        let named = |text: &str| Some(text.to_owned());
        assert_eq!(panel.account, None, "not a thread to be");
        assert_eq!((panel.thread_id.as_str(), panel.model), ("id", named("m")));
        assert_eq!(panel.title, named("New Chat"));
        assert_eq!(status_input(&chat, None, Duration::ZERO).model, named("m"));
    }

    /// The panel names the thread as the bar does, whatever was read first.
    #[test]
    fn the_panel_and_the_bar_give_a_thread_the_title_its_first_turn_gave_it() {
        let (_, mut chat) = screen_and_chat();
        connect_to_account(&mut chat, &[], Some(Ok(account())));
        send(&mut chat, "hello", ms(1));
        chat.turn(TurnUpdate::Claimed, ms(2));
        assert!(chat.overview_refreshed("id", false, Ok(overview_with("m", "New Chat"))));
        chat.turn(
            event(&json!({"type": "done", "thread_id": "id", "title": "Greetings"})),
            ms(3),
        );
        let panel = welcome(&chat);
        assert_eq!(panel.title.as_deref(), Some("Greetings"));
        assert_eq!(panel.model.as_deref(), Some("m"), "and keeps its facts");
        let bar = status_input(&chat, None, Duration::ZERO);
        assert_eq!(bar.thread.as_deref(), Some("Greetings"));
    }

    #[test]
    fn a_session_signed_out_says_nothing_of_a_model_or_how_it_thinks() {
        let (_, mut chat) = screen_and_chat();
        connect_to_account(&mut chat, &[], Some(Ok(account())));
        chat.phase = Phase::SignedOut;
        let bar = status_input(&chat, None, Duration::ZERO);
        assert_eq!((bar.model, bar.reasoning), (None, None));
    }

    fn overview_with(model: &str, title: &str) -> Overview {
        let read = json!({"thread": {"title": title}, "llm": {"model": model}});
        serde_json::from_value(read).expect("an overview")
    }
}
