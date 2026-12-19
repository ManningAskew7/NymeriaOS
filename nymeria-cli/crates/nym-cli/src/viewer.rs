//! The interactive view of milestone 1: connect, show the welcome panel and
//! the thread's history, keep a status bar at the bottom, and wait to be
//! closed. It cannot send yet; the composer arrives with milestone 2 and
//! takes the place of the hint row.
//!
//! The first frame is painted before anything touches the network. Loading
//! runs beside the event loop and reports through a channel, so the keys and
//! the window stay responsive while a backend is slow or absent. A backend
//! that is not there yet is waited for (when the address was not chosen
//! explicitly) and connected to when it appears.
//!
//! Leaving, by key or by signal, erases the live rows, so nothing of the
//! footer stays in scrollback, and prints how to come back to the thread as
//! the last line.

use std::io::IsTerminal as _;
use std::process::ExitCode;
use std::time::Duration;

use nym_core::composer::{Key, KeyCode};
use nym_core::event::JsonMap;
use nym_core::history::session_from_history;
use nym_core::row::{Attrs, Row, Span, Style};
use nym_core::state::{Entry, Notice, NoticeKind, Session};
use nym_core::text::{self, sanitize};
use nym_protocol::ThreadOverview;
use nym_render::status::{Connection as Link, NoticeLevel, StatusNotice};
use nym_render::{
    BarCtx, OverviewSections, RenderCtx, StatusInput, SyntectHighlighter, TranscriptCtx,
    TranscriptOptions, WelcomeInfo, render_transcript, status_bar, welcome_panel,
};
use nym_term::engine::{Engine, Frame, ResizePolicy, fresh_line};
use nym_term::io::{Input, InputStream, Terminal};
use nym_term::modes::Modes;
use serde_json::Value;
use tokio::sync::mpsc;
use tokio::time::sleep_until;

use crate::app::{self, Settings, Target};
use crate::args::Args;
use crate::config::Connection;
use crate::connect::{Live, ProblemKind, connect};
use crate::local_signin::LocalSignIn;
use crate::look::Look;
use crate::pump::{Paint, Pump};
use crate::signals::Signals;
use crate::stdio;
use crate::threads::ThreadRef;

/// How often a backend that is not there yet is tried again.
const RETRY_EVERY: Duration = Duration::from_secs(2);
/// Rows a replay prints at most.
const REPLAY_ROW_CAP: usize = 3000;
/// What the row under the status bar says, longest wording first.
const READY_HINTS: &[&str] = &[
    "Read-only view: this build cannot send yet. q quits.",
    "Read-only view. q quits.",
    "q quits",
];
const QUIT_HINTS: &[&str] = &["q quits"];

/// Runs the view until the user leaves.
pub fn run(args: &Args, settings: Settings) -> ExitCode {
    let runtime = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(error) => return ExitCode::from(app::fail(&format!("could not start: {error}"))),
    };
    let outcome = runtime.block_on(session(args, settings));
    // Tasks still loading end with the runtime, before anything is printed
    // below. Not waited for: a name lookup in flight runs on a blocking
    // thread that nothing can interrupt, and leaving must not hang on it.
    runtime.shutdown_background();
    // By now the terminal is restored and the live rows erased, so this
    // lands where the footer was.
    match outcome {
        Ok(left) => {
            // The thread that was on screen, or the one that was asked for
            // and had not loaded yet, as it was typed.
            if let Some(thread) = left.thread_id.as_ref().or(args.resume.as_ref()) {
                let _ = stdio::out(&format!("Resume with: nym -r {}\n", shell_word(thread)));
            }
            match left.ending {
                Ending::Quit => ExitCode::SUCCESS,
                // The shell convention for a process ended by a signal.
                Ending::Signal(number) => ExitCode::from(128 + number),
            }
        }
        Err(reason) => ExitCode::from(app::fail(&reason)),
    }
}

/// How the view was left.
struct Left {
    ending: Ending,
    /// The thread on screen, when there was one.
    thread_id: Option<String>,
}

enum Ending {
    Quit,
    Signal(u8),
}

/// What the loader reports.
enum Update {
    /// Not connected; trying again by itself.
    Waiting(String),
    /// Not connected, and only the user can change that.
    Stuck(String),
    /// The launch cannot go on.
    Fatal(String),
    Ready(Box<Loaded>),
}

struct Loaded {
    live: Live,
    opened: Option<Opened>,
}

/// A thread with its history and, when the server could build it, its
/// overview.
struct Opened {
    thread: ThreadRef,
    session: Session,
    overview: Result<ThreadOverview, String>,
}

/// Connects (waiting for a backend that is not there yet), resolves the
/// thread and reads it.
async fn load(
    connection: Connection,
    local: Option<LocalSignIn>,
    args: Args,
    updates: mpsc::UnboundedSender<Update>,
) {
    let live = loop {
        match connect(&connection, local.as_ref()).await {
            Ok(live) => break live,
            Err(problem) => match problem.kind {
                ProblemKind::Retry => {
                    if updates.send(Update::Waiting(problem.message)).is_err() {
                        return;
                    }
                    tokio::time::sleep(RETRY_EVERY).await;
                }
                ProblemKind::Stuck => {
                    let _ = updates.send(Update::Stuck(problem.message));
                    return;
                }
                ProblemKind::Fatal => {
                    let _ = updates.send(Update::Fatal(problem.message));
                    return;
                }
            },
        }
    };
    let target = match app::target(&live.client, &args).await {
        Ok(target) => target,
        Err(reason) => {
            let _ = updates.send(Update::Fatal(reason));
            return;
        }
    };
    // Code in the history is highlighted; the syntax definitions load beside
    // the requests.
    let syntaxes = tokio::task::spawn_blocking(nym_render::highlight::load_syntaxes);
    let opened = match target {
        Target::New => None,
        Target::Existing(thread) => {
            let (history, overview) = tokio::join!(
                live.client.history(&thread.id, false),
                live.client.overview(&thread.id)
            );
            let history = match history {
                Ok(history) => history,
                Err(error) => {
                    let _ = updates.send(Update::Fatal(format!(
                        "Cannot open thread '{}': {error}",
                        sanitize(&thread.id)
                    )));
                    return;
                }
            };
            let messages: Vec<Value> = history
                .messages
                .iter()
                .filter_map(|raw| serde_json::from_str(raw.get()).ok())
                .collect();
            let session = session_from_history(&Value::Array(messages), Some(&thread.id));
            Some(Opened {
                thread,
                session,
                overview: overview.map_err(|error| error.to_string()),
            })
        }
    };
    let _ = syntaxes.await;
    let _ = updates.send(Update::Ready(Box::new(Loaded { live, opened })));
}

/// Where the launch stands.
enum Phase {
    Connecting,
    /// Not connected; `retrying` when the loader is still at it.
    Disconnected {
        retrying: bool,
    },
    Ready,
}

struct View {
    engine: Engine,
    look: Look,
    options: TranscriptOptions,
    /// The backend address as the user gave or saved it.
    api_url: String,
    phase: Phase,
    /// Lines said once above the content (why it is not connected, an old
    /// backend), in order.
    notes: Vec<String>,
    loaded: Option<Box<Loaded>>,
    /// Rows not yet handed to the engine.
    pending: Vec<Row>,
}

impl View {
    fn width(&self) -> usize {
        usize::from(self.engine.size().columns)
    }

    fn note(&mut self, text: String) {
        // The loader repeats itself while it waits: say each thing once.
        if self.notes.last() != Some(&text) {
            let rows = self.note_rows(&text);
            self.pending.extend(rows);
            self.notes.push(text);
        }
    }

    /// A line the client says in the transcript's own voice for such
    /// lines: a system notice.
    fn note_rows(&self, text: &str) -> Vec<Row> {
        let note = Entry::Notice(Notice {
            kind: NoticeKind::System,
            text: text.to_owned(),
            dedupe_key: None,
            details: JsonMap::new(),
        });
        render_transcript(&[note], 1, &self.transcript_ctx())
    }

    fn transcript_ctx(&self) -> TranscriptCtx<'_> {
        TranscriptCtx {
            render: RenderCtx {
                width: self.width(),
                theme: &self.look.theme,
                caps: self.look.caps,
                highlighter: &SyntectHighlighter,
            },
            options: &self.options,
            now: None,
        }
    }

    fn apply(&mut self, update: Update) -> Option<String> {
        match update {
            Update::Waiting(reason) => {
                self.phase = Phase::Disconnected { retrying: true };
                self.note(format!("{reason} Waiting for it."));
            }
            Update::Stuck(reason) => {
                self.phase = Phase::Disconnected { retrying: false };
                self.note(reason);
            }
            Update::Fatal(reason) => return Some(reason),
            Update::Ready(loaded) => {
                self.phase = Phase::Ready;
                for warning in loaded.live.warnings.clone() {
                    self.note(warning);
                }
                self.loaded = Some(loaded);
                let rows = self.content_rows();
                self.pending.extend(rows);
            }
        }
        None
    }

    /// The welcome panel and the thread's history at the current width.
    fn content_rows(&self) -> Vec<Row> {
        let Some(loaded) = &self.loaded else {
            return Vec::new();
        };
        let mut rows = welcome_panel(&self.welcome(loaded), self.width(), self.look.caps);
        if let Some(opened) = &loaded.opened {
            let session = &opened.session;
            rows.extend(render_transcript(
                &session.transcript,
                session.settled_len(),
                &self.transcript_ctx(),
            ));
        }
        rows
    }

    fn welcome(&self, loaded: &Loaded) -> WelcomeInfo {
        // Always the address: with several backends on one machine, "local"
        // would not say which.
        let backend_url = self.api_url.clone();
        let connection = Link::Ok {
            latency_ms: Some(loaded.live.latency_ms),
        };
        let mut info = match &loaded.opened {
            Some(opened) => {
                let mut info = match &opened.overview {
                    Ok(overview) => WelcomeInfo::from_overview(
                        &sections(overview),
                        &opened.thread.id,
                        &backend_url,
                        connection,
                    ),
                    Err(reason) => WelcomeInfo {
                        thread_id: opened.thread.id.clone(),
                        backend_url,
                        connection,
                        failures: vec![format!("overview: {reason}")],
                        ..WelcomeInfo::default()
                    },
                };
                // The thread list already named it.
                if info.title.is_none() {
                    info.title = Some(opened.thread.display_title().to_owned());
                }
                info
            }
            None => WelcomeInfo {
                backend_url,
                connection,
                ..WelcomeInfo::default()
            },
        };
        // Who the backend said this is, when the overview did not.
        if info.user.is_none() {
            let identity = &loaded.live.identity;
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

    fn live_rows(&self) -> Vec<Row> {
        let (connection, notice, hints) = match self.phase {
            Phase::Connecting => (
                Link::Unknown,
                Some(format!("Connecting to {}...", self.api_url)),
                QUIT_HINTS,
            ),
            Phase::Disconnected { retrying: true } => (
                Link::Disconnected,
                Some("Waiting for the backend".to_owned()),
                QUIT_HINTS,
            ),
            Phase::Disconnected { retrying: false } => (Link::Disconnected, None, QUIT_HINTS),
            Phase::Ready => (
                Link::Ok {
                    latency_ms: self.loaded.as_ref().map(|loaded| loaded.live.latency_ms),
                },
                None,
                READY_HINTS,
            ),
        };
        let opened = self
            .loaded
            .as_ref()
            .and_then(|loaded| loaded.opened.as_ref());
        // What the server said about the thread when it was opened; a turn
        // of this session would then overrule it.
        let mut input = match opened {
            Some(opened) => {
                let mut input = match &opened.overview {
                    Ok(overview) => {
                        StatusInput::from_overview(&sections(overview), &opened.thread.id)
                    }
                    Err(_) => StatusInput::default(),
                };
                if input.thread.is_none() {
                    input.thread = Some(opened.thread.display_title().to_owned());
                }
                input
            }
            None => StatusInput::default(),
        };
        input.notice = notice.map(|text| StatusNotice {
            text,
            level: NoticeLevel::Info,
        });
        input.connection = Some(connection);
        let width = self.width();
        let bar = status_bar(
            &input,
            None,
            &BarCtx {
                width,
                theme: &self.look.theme,
                caps: self.look.caps,
                spinner: None,
            },
        );
        // The longest wording that fits; the row is never wrapped.
        let hint = hints
            .iter()
            .find(|hint| text::width(hint) <= width)
            .copied()
            .unwrap_or_default();
        let dim = Style {
            attrs: Attrs::DIM,
            ..Style::default()
        };
        let rows = vec![bar, Row::from_spans(vec![Span::styled(hint, dim)])];
        rows
    }

    fn frame(&mut self) -> Frame {
        let commits = std::mem::take(&mut self.pending);
        let live = self.live_rows();
        self.engine.frame(&commits, &live, None)
    }

    /// Everything printed so far again, at the current width.
    fn replay(&mut self) -> Frame {
        self.pending.clear();
        let mut rows: Vec<Row> = self
            .notes
            .iter()
            .flat_map(|note| self.note_rows(note))
            .collect();
        rows.extend(self.content_rows());
        if rows.len() > REPLAY_ROW_CAP {
            rows.drain(..rows.len() - REPLAY_ROW_CAP);
            rows.insert(0, Row::plain("(earlier output is above)"));
        }
        let live = self.live_rows();
        self.engine.replay(&rows, &live, None)
    }
}

async fn session(args: &Args, settings: Settings) -> Result<Left, String> {
    // Both ends, checked here: the input library falls back to the
    // controlling terminal when standard input is not one, and the view
    // would then draw into whatever file or pipe standard output is.
    if !(std::io::stdin().is_terminal() && std::io::stdout().is_terminal()) {
        return Err(
            "the interactive view needs a terminal on standard input and output; use -m to \
             send one message"
                .to_owned(),
        );
    }
    // Handlers first: a signal that arrives once the terminal is in raw mode
    // must find them installed, or the default action kills the process
    // with the terminal still raw.
    let mut signals = Signals::install().map_err(|error| format!("could not start: {error}"))?;
    let (written_sender, mut written) = mpsc::unbounded_channel::<bool>();
    let terminal = Terminal::enter(Modes::all(), move |ok| {
        let _ = written_sender.send(ok);
    })
    .map_err(|error| {
        format!("the interactive view needs a terminal ({error}); use -m to send one message")
    })?;
    let size = nym_term::io::size();
    let look = Look::detect(args);
    let mut view = View {
        engine: Engine::new(look.info.clone(), size),
        look,
        options: TranscriptOptions::default(),
        api_url: sanitize(&settings.connection.api_url.value).into_owned(),
        phase: Phase::Connecting,
        notes: Vec::new(),
        loaded: None,
        pending: Vec::new(),
    };

    // The first frame, before any request is made.
    let mut inputs = InputStream::new();
    let mut first = view.frame();
    let mut bytes = fresh_line(size.columns);
    bytes.append(&mut first.bytes);
    terminal.write(Frame {
        bytes,
        cursor_row: first.cursor_row,
    });
    let mut pump = Pump::after_first_frame(ResizePolicy::Smart);

    let (update_sender, mut updates) = mpsc::unbounded_channel();
    let loader = tokio::spawn(load(
        settings.connection.clone(),
        settings.local.clone(),
        args.clone(),
        update_sender,
    ));

    let mut loading = true;
    let outcome = loop {
        let resize_due = pump.resize_due();
        tokio::select! {
            number = signals.next() => break Ok(Ending::Signal(number)),
            ok = written.recv() => {
                if ok != Some(true) {
                    break Err("the terminal went away".to_owned());
                }
                pump.written();
            },
            input = inputs.next() => match input {
                None => break Ok(Ending::Quit),
                Some(Input::Resize(new)) => pump.resized(new),
                Some(Input::Key(key)) => match on_key(&key) {
                    KeyOutcome::Quit => break Ok(Ending::Quit),
                    KeyOutcome::Redraw => pump.redraw(),
                    KeyOutcome::Nothing => {}
                },
            },
            update = updates.recv(), if loading => match update {
                // The loader ended: nothing more will come.
                None => loading = false,
                Some(update) => {
                    if let Some(reason) = view.apply(update) {
                        break Err(reason);
                    }
                    pump.changed();
                }
            },
            () = sleep_until(resize_due.unwrap_or_else(tokio::time::Instant::now)), if resize_due.is_some() => {
                pump.settle_resize(&mut view.engine);
            },
        }
        match pump.next() {
            Paint::Replay => terminal.write(view.replay()),
            Paint::Frame => terminal.write(view.frame()),
            Paint::Nothing => {}
        }
    };

    loader.abort();
    pump.leave(&mut view.engine);
    drop(inputs);
    terminal.leave(view.engine.erase_live());
    outcome.map(|ending| Left {
        ending,
        thread_id: view
            .loaded
            .and_then(|loaded| loaded.opened)
            .map(|opened| opened.thread.id),
    })
}

enum KeyOutcome {
    Nothing,
    Redraw,
    Quit,
}

fn on_key(key: &Key) -> KeyOutcome {
    let Key::Press { code, mods } = key else {
        return KeyOutcome::Nothing;
    };
    match code {
        KeyCode::Char('c' | 'd') if mods.ctrl => KeyOutcome::Quit,
        KeyCode::Char('l') if mods.ctrl => KeyOutcome::Redraw,
        KeyCode::Char('q') if !mods.ctrl && !mods.alt => KeyOutcome::Quit,
        _ => KeyOutcome::Nothing,
    }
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

/// A thread id as one shell word: as it is when it is plain, else in single
/// quotes.
fn shell_word(text: &str) -> String {
    let text = sanitize(text);
    let plain = !text.is_empty()
        && !text.starts_with('-')
        && text
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b':' | b'/'));
    if plain {
        text.into_owned()
    } else {
        format!("'{}'", text.replace('\'', "'\\''"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_resume_hint_is_one_shell_word() {
        assert_eq!(shell_word("1a2b3c4d"), "1a2b3c4d");
        assert_eq!(shell_word("telegram_64198:x/y"), "telegram_64198:x/y");
        assert_eq!(shell_word("two words"), "'two words'");
        assert_eq!(shell_word("it's"), "'it'\\''s'");
        assert_eq!(shell_word("-rf"), "'-rf'");
        assert_eq!(shell_word("a;rm -rf ~"), "'a;rm -rf ~'");
        assert_eq!(shell_word("$(id)"), "'$(id)'");
        assert_eq!(shell_word("x\u{1b}[31my"), "xy");
    }

    #[test]
    fn only_the_quit_keys_quit() {
        use nym_core::composer::Modifiers;
        let press = |code, ctrl| Key::Press {
            code,
            mods: Modifiers {
                ctrl,
                ..Modifiers::default()
            },
        };
        assert!(matches!(
            on_key(&press(KeyCode::Char('q'), false)),
            KeyOutcome::Quit
        ));
        assert!(matches!(
            on_key(&press(KeyCode::Char('c'), true)),
            KeyOutcome::Quit
        ));
        assert!(matches!(
            on_key(&press(KeyCode::Char('d'), true)),
            KeyOutcome::Quit
        ));
        assert!(matches!(
            on_key(&press(KeyCode::Char('l'), true)),
            KeyOutcome::Redraw
        ));
        assert!(matches!(
            on_key(&press(KeyCode::Char('q'), true)),
            KeyOutcome::Nothing
        ));
        assert!(matches!(
            on_key(&press(KeyCode::Char('c'), false)),
            KeyOutcome::Nothing
        ));
        assert!(matches!(
            on_key(&press(KeyCode::Enter, false)),
            KeyOutcome::Nothing
        ));
        assert!(matches!(
            on_key(&Key::Paste("q".to_owned())),
            KeyOutcome::Nothing
        ));
    }
}
