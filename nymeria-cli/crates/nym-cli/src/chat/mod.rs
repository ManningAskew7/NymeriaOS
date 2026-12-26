//! The interactive session: a composer under the transcript, in the
//! terminal's own scrollback.
//!
//! Three parts. [`model`] is the session as a state machine with no I/O;
//! [`screen`] turns it into rows; this module is the loop that joins them to
//! the world: the terminal, the loader, the running turn, turns this client
//! did not start and prompts (`watch_io.rs`), the account's feed, the stop
//! request, the commands sent to the server, connection changes
//! (`link_io.rs`), exports, imports and downloads (`file_io.rs`), a
//! message's files (`attach_io.rs`), the clipboard (`clipboard_io.rs`), the
//! programs it hands the terminal to (the external editor, the pager), the
//! status bar's scripts, `cli.json`, and time.
//!
//! The first frame is painted before anything touches the network, and
//! what is typed before the backend answers is sent once it does. The loop
//! of an idle session writes nothing and does not wake, except every few
//! seconds for a `script:` segment of the status bar; the process also
//! wakes for the feed's keepalives, which end in the protocol layer.
//!
//! Leaving, by key or by signal, erases the live rows, so nothing of the
//! footer stays in scrollback, and prints what is still running or queued
//! and how to come back to the thread as the last line. A signal never stops
//! a running turn: the server owns it; a key asks first (`model/leave.rs`).

mod clipboard_io;
mod editor;
mod escape;
mod feed;
mod file_io;
mod handoff;
mod help;
mod history_file;
mod link_io;
mod loader;
mod model;
mod pager;
mod screen;
mod script_io;
mod stream_io;
mod watch_io;

use std::process::ExitCode;
use std::time::Duration;

use nym_core::composer::{History, PasteBursts};
use nym_core::steering::{MessageId, Ticket};
use nym_core::text::{one_line, sanitize};
use nym_protocol::{
    Client, CommandOutcome, Delivery, Error, Health, Overview, StopOutcome, Withdrawal,
};
use nym_render::status::{cli_config_command, cli_config_save_failed};
use nym_term::caps::Platform;
use nym_term::engine::{Engine, Frame, fresh_line};
use nym_term::io::{Input, InputStream, Terminal};
use nym_term::modes::Modes;
use tokio::sync::mpsc;
use tokio::time::Instant;

use self::clipboard_io::{COPY_WAIT, Copied, Native};
use self::feed::Feed;
pub use self::file_io::{export, export_text};
use self::handoff::{Ran, TempFile};
use self::history_file::HistoryFile;
use self::link_io::Here;
use self::loader::Update;
pub use self::model::ExportRequest;
use self::model::{
    Chat, Checked, Effect, FeedItem, Heard, LinkOutcome, NOT_CONNECTED, Opened, Saved, Unstarted,
};
use self::screen::Screen;
use self::script_io::{Scripts, Timing};
use self::stream_io::Streams;
use crate::app::{self, Settings};
use crate::args::Args;
use crate::attach_io;
use crate::catalog_cache::{self, CatalogCache};
use crate::config::{self, Ambient, Sourced};
use crate::connect::Backend;
use crate::export::Imported;
use crate::files::io_reason;
use crate::login::{self, Place, Secret};
use crate::look::{Appearance, AppearanceEdit, Look};
use crate::pump::{Paint, Pump, resize_policy};
use crate::signals::{Guarded, exit_status};
use crate::stdio;
use crate::threads::{self, ThreadRef};
use crate::timer::sleep_until;
use crate::turn_io::{self, TurnUpdate};

/// How long a pager asked to end is given to put the terminal back.
const PAGER_GRACE: Duration = Duration::from_secs(1);

/// A program to hand the terminal to, once no frame is in flight.
enum Handoff {
    /// The external editor, on this draft.
    Editor(String),
    /// A pager, on the whole transcript.
    Pager,
}

/// The program found for a [`Handoff`], before the terminal is let go.
enum Program {
    /// The editor's command line.
    Editor(String),
    Pager(pager::Pager),
}

/// Runs the session until the user leaves.
pub fn run(args: &Args, settings: Settings) -> ExitCode {
    if let Err(status) = app::check_terminal() {
        return ExitCode::from(status);
    }
    // Handlers first: a signal that arrives once the terminal is in raw mode
    // must find them installed, or the default action kills the process
    // with the terminal still raw.
    let clean_up = || {
        script_io::kill_live();
        handoff::remove_live();
    };
    let mut signals = match Guarded::install(clean_up) {
        Ok(signals) => signals,
        Err(error) => return ExitCode::from(app::cannot_start(&error)),
    };
    let runtime = match app::runtime() {
        Ok(runtime) => runtime,
        Err(error) => return ExitCode::from(app::cannot_start(&error)),
    };
    let outcome = runtime.block_on(session(args, settings, &mut signals));
    // Tasks still at work end with the runtime, before anything is printed
    // below. Not waited for: a name lookup in flight runs on a blocking
    // thread that nothing can interrupt, and leaving must not hang on it.
    runtime.shutdown_background();
    // By now the terminal is restored and the live rows erased, so this
    // lands where the footer was.
    match outcome {
        Ok(left) => {
            for line in &left.lines {
                let _ = stdio::out(&format!("{line}\n"));
            }
            // The thread that was on screen, or the one that was asked for
            // and had not loaded yet, as it was typed.
            if let Some(thread) = left.thread_id.as_ref().or(args.resume.as_ref()) {
                let _ = stdio::out(&format!("Resume with: nym -r {}\n", shell_word(thread)));
            }
            match left.ending {
                Ending::Quit => ExitCode::SUCCESS,
                Ending::Signal(number) => ExitCode::from(exit_status(number)),
            }
        }
        Err(reason) => ExitCode::from(app::fail(&reason)),
    }
}

/// How the session was left.
struct Left {
    ending: Ending,
    /// The thread to resume: the one on screen, else the new thread a
    /// command already changed on the server.
    thread_id: Option<String>,
    /// What is still running or queued, and what came back.
    lines: Vec<String>,
}

#[derive(Clone, Copy)]
enum Ending {
    Quit,
    Signal(u8),
}

/// What the loop's own helpers report back to it.
enum Report {
    /// The answer to a stop.
    Stopped {
        ticket: Ticket,
        answer: Result<StopOutcome, String>,
    },
    /// The answer to a withdrawal of a queued message.
    Withdrawn {
        ticket: Ticket,
        answer: Result<Withdrawal, Delivery>,
    },
    /// The command catalog, fetched (`Err`: the fetch failed).
    Catalog(Result<Vec<serde_json::Value>, String>),
    /// The command that was out, answered.
    Command(Result<CommandOutcome, String>),
    /// The thread a command switched to, read.
    Opened(Box<Result<Opened, String>>),
    /// A thread's overview, read again after a command changed it.
    Overview {
        thread_id: String,
        context: bool,
        result: Box<Result<Overview, String>>,
    },
    /// The bar's latency, and the overview it is drawn from.
    Polled {
        thread_id: Option<String>,
        number: u64,
        latency_ms: Option<u64>,
        overview: Option<Box<Overview>>,
    },
    /// What is said of a thread not started yet, read again after a command.
    Unstarted {
        thread_id: String,
        number: u64,
        read: Box<Unstarted>,
    },
    /// A connection change made, and the connection to use when it held.
    Linked(Box<link_io::Done>),
    /// `/logout`'s write.
    SignedOut(Result<String, String>),
    /// A file command's answer.
    Local(Result<Saved, String>),
    /// `/import`'s new thread, or why not.
    Imported(Box<Result<(String, Imported, String), String>>),
    /// `/doctor api`'s health call and its time in milliseconds (`Err`: why
    /// it failed, and what that says of the backend).
    Health(Result<(Health, u64), (String, Backend)>),
    /// What a clipboard program did with `/copy`'s text.
    Copied(Copied),
    /// What the disk said of a message's files, for the check `ticket`.
    Checked {
        ticket: u64,
        answer: Result<Checked, String>,
    },
    /// What an `@path` being completed may name.
    Listed {
        prefix: String,
        candidates: Vec<String>,
    },
    /// The thread's history with its hidden anchors, for a rewind.
    HistoryRead(Result<serde_json::Value, String>),
    /// The rewind's answer: messages removed, or the server's sentence.
    Rewound(Result<u64, String>),
}

async fn session(args: &Args, settings: Settings, signals: &mut Guarded) -> Result<Left, String> {
    let look = Look::detect(args);
    let modes = Modes::for_terminal(Platform::CURRENT, &look.info);
    let (written_sender, mut written) = mpsc::unbounded_channel::<bool>();
    let terminal = Terminal::enter(modes, move |ok| {
        let _ = written_sender.send(ok);
    })
    .map_err(|error| {
        let why = io_reason(&error);
        format!(
            "The interactive session needs a terminal ({why}). `nym -m TEXT` sends one message."
        )
    })?;
    // After the terminal's own hook, so a panic removes a handoff's file
    // before that hook ends the process.
    handoff::remove_on_panic();
    let size = nym_term::io::size();

    // Local files, read before the first frame: both are small.
    let history_file = HistoryFile::beside(settings.cli_config.as_deref());
    let history = History::new(
        history_file
            .as_ref()
            .map(HistoryFile::load)
            .unwrap_or_default(),
    );
    let appearance = settings
        .cli_config
        .as_deref()
        .map(config::load_appearance)
        .unwrap_or_default();
    let mut chat = Chat::new(
        &settings.connection.api_url.value,
        history,
        appearance,
        look.animation,
        threads::new_id,
    );
    chat.config_path = settings
        .cli_config
        .as_deref()
        .map(|path| one_line(&path.display().to_string()));
    chat.user_id.clone_from(&settings.connection.user_id.value);
    chat.origin = settings.connection.origin();
    chat.leave_default = settings
        .cli_config
        .as_deref()
        .and_then(config::load_leave_choice);
    chat.terminal = model::Terminal {
        info: look.info.clone(),
        term: std::env::var("TERM").unwrap_or_default(),
        program: nym_term::caps::program_name(|name| std::env::var(name).ok()),
        columns: size.columns,
        rows: size.rows,
        native: Native::detect(Platform::CURRENT, |name| std::env::var(name).ok()),
    };
    chat.bursts = PasteBursts::new(look.info.paste_bursts);
    // Where `~` in a file command's path leads, and where a relative
    // `@path` starts.
    let home = Ambient::from_process().home;
    let cwd = std::env::current_dir().unwrap_or_default();
    // The catalog this address and user had last time, so the slash panel
    // works before the backend answers. Checked against who and which
    // backend it is once connected.
    let catalog_cache = CatalogCache::beside(settings.cli_config.as_deref());
    // Where the session connects and as whom: the launch's, until a
    // connection command changes it.
    let mut place = Place {
        api_url: settings.connection.api_url.value.clone(),
        user_id: settings.connection.user_id.value.clone(),
    };
    if let Some(cached) = catalog_cache
        .as_ref()
        .and_then(|cache| cache.load(&place.api_url, &place.user_id))
    {
        chat.use_cached_catalog(&cached.commands, &cached.identity, &cached.backend_version);
    }
    let mut screen = Screen::new(Engine::new(look.info.clone(), size), look);
    measure(&mut chat, &screen);
    let started = Instant::now();

    // The first frame, before any request is made.
    let mut inputs = Some(InputStream::new());
    let mut first = screen.frame(&mut chat, Duration::ZERO);
    let mut bytes = fresh_line(size.columns);
    bytes.append(&mut first.bytes);
    terminal.write(Frame {
        bytes,
        cursor_row: first.cursor_row,
    });
    let mut pump =
        Pump::after_first_frame(resize_policy(|name| std::env::var(name).ok(), "NYM_RESIZE"));

    let (update_sender, mut updates) = mpsc::unbounded_channel();
    let loader = tokio::spawn(loader::load(
        settings.connection.clone(),
        settings.local.clone(),
        settings.nearby.clone(),
        args.clone(),
        update_sender,
    ));
    let (report_sender, mut reports) = mpsc::unbounded_channel::<Report>();
    // The connection's feed; a new connection gets a new one.
    let mut feed: Option<Feed> = None;
    // A first connection asked for by a command while the launch's is still
    // being tried: the launch's answer waits, and is dropped if it holds.
    let mut first_link = false;
    // What the turn asked for while another program had the terminal.
    let mut held: Vec<Effect> = Vec::new();
    let mut client: Option<Client> = None;
    // The token the client carries: a connection command reuses it.
    let mut token: Option<Sourced<Secret>> = None;
    // Every chat request's stream, the turn on screen's and those sent
    // into it; and the streams of turns this client did not start, with
    // what the watcher's other requests heard.
    let mut streams = Streams::new();
    let mut watched = Streams::new();
    let (heard_sender, mut heard) = mpsc::unbounded_channel::<Heard>();
    // A program to hand the terminal to, once no frame is in flight.
    let mut handoff: Option<Handoff> = None;
    let mut loading = true;
    // The layout's `script:` segments, run off the loop.
    let mut scripts = Scripts::start(Timing::default());
    // The window title shown: the open thread's (TH09).
    let mut shown_title = String::new();

    let outcome = 'session: loop {
        // What the last pass changed: the commands, and what they read.
        scripts.follow(&chat.layout, &mut screen.scripts);
        chat.session.set_scripts(&screen.scripts);
        scripts.snapshot(|| screen.script_snapshot(&chat));
        let title = screen::window_title(&chat);
        if title != shown_title {
            terminal.set_title(&title);
            shown_title = title;
        }
        if let Some(next) = handoff.take_if(|_| pump.idle()) {
            // The file is kept here, not in the blocking task: it is removed
            // on every way out of this loop, also when a signal ends the
            // session with the program still open.
            let prepared = match &next {
                Handoff::Editor(draft) => editor::choose(
                    |name| std::env::var(name).ok(),
                    std::env::var_os("PATH"),
                    pager::executable,
                )
                .and_then(|command| {
                    TempFile::create(editor::DRAFT_FILE, draft)
                        .map(|file| (file, Program::Editor(command)))
                }),
                Handoff::Pager => {
                    pager::choose(|name| std::env::var(name).ok()).and_then(|chosen| {
                        TempFile::create(pager::FILE, &screen.transcript_text(&chat))
                            .map(|file| (file, Program::Pager(chosen)))
                    })
                }
            };
            let (file, program) = match prepared {
                Ok(prepared) => prepared,
                Err(reason) => {
                    // No handoff: say why, in a frame of its own (no frame
                    // is in flight here).
                    let now = started.elapsed();
                    match next {
                        Handoff::Editor(_) => chat.edited(Err(reason), now),
                        Handoff::Pager => chat.paged(Err(reason), now),
                    }
                    terminal.write(screen.frame(&mut chat, now));
                    pump.sent();
                    continue;
                }
            };
            // Nothing may read the terminal while the program has it.
            inputs = None;
            terminal.suspend(screen.engine.erase_live());
            let path = file.path().to_owned();
            // What the session asks of the pager while it runs.
            let (asks, asked) = std::sync::mpsc::channel();
            let mut work = tokio::task::spawn_blocking(move || match program {
                Program::Editor(command) => editor::run(&path, &command),
                Program::Pager(chosen) => pager::run(&chosen, &path, &asked),
            });
            let lost = || Ran::failed("The program could not be run.".to_owned());
            let ran = loop {
                tokio::select! {
                    done = &mut work => break done.unwrap_or_else(|_| lost()),
                    // Never one the program was sent (`signals.rs`).
                    number = signals.next() => {
                        // A pager is asked to end and given a moment to put
                        // back its own screen, then ended; the editor is
                        // left as it was.
                        let mut ended = None;
                        if matches!(next, Handoff::Pager) {
                            for ask in [pager::Ask::End, pager::Ask::Kill] {
                                if work.is_finished() {
                                    break;
                                }
                                let _ = asks.send(ask);
                                if let Ok(done) = tokio::time::timeout(PAGER_GRACE, &mut work).await {
                                    ended = Some(done.unwrap_or_else(|_| lost()));
                                    break;
                                }
                            }
                        }
                        if work.is_finished() && ended.is_none() {
                            ended = Some((&mut work).await.unwrap_or_else(|_| lost()));
                        }
                        // One that is gone without cleaning up leaves its
                        // modes to the session to switch off.
                        if ended.is_some_and(|ran| ran.abandoned) {
                            terminal.reclaim();
                        }
                        break 'session Ok(Ending::Signal(number));
                    },
                    // The turn goes on meanwhile, on its own clock: what it
                    // asks for waits until the session has the terminal.
                    Some((id, update)) = streams.next() => {
                        for effect in stream_update(&mut chat, &mut streams, id, update, started.elapsed()) {
                            match effect {
                                Effect::Release(id) => streams.release(id),
                                other => held.push(other),
                            }
                        }
                    },
                    Some((ticket, update)) = watched.next() => {
                        held.extend(watched_update(&mut chat, &mut watched, ticket, update, started.elapsed()));
                    },
                    // The feed is answered meanwhile: an agent's request to
                    // this client has ten seconds, and what the feed says
                    // for the transcript is shown when the program ends.
                    // Nothing here touches the terminal.
                    Some(item) = next_feed(&mut feed) => {
                        for effect in chat.feed(item, started.elapsed()).unwrap_or_default() {
                            if let Effect::CliConfig { command_id, command_type, args } = effect {
                                cli_config(
                                    &mut chat,
                                    settings.cli_config.as_deref(),
                                    client.as_ref(),
                                    CliConfigRequest { command_id, command_type, args },
                                    started.elapsed(),
                                );
                            } else {
                                held.push(effect);
                            }
                        }
                    },
                    Some(line) = scripts.next() => {
                        scripts.keep(&mut screen.scripts, line);
                        // A turn may end before the loop's next pass.
                        chat.session.set_scripts(&screen.scripts);
                    },
                }
            };
            if ran.abandoned {
                terminal.reclaim();
            }
            if let Err(error) = terminal.resume() {
                let why = io_reason(&error);
                break Err(format!("nym could not take the terminal back: {why}."));
            }
            screen.engine.resume_after_handoff();
            inputs = Some(InputStream::new());
            let size = nym_term::io::size();
            if size != screen.engine.size() {
                screen.engine.resize(size, false);
            }
            let now = started.elapsed();
            measure(&mut chat, &screen);
            match next {
                Handoff::Editor(_) => {
                    chat.edited(ran.result.and_then(|()| editor::read(&file)), now);
                }
                Handoff::Pager => chat.paged(ran.result, now),
            }
            drop(file);
            // The program may have left the cursor anywhere on its line.
            let mut frame = screen.frame(&mut chat, now);
            let mut bytes = fresh_line(size.columns);
            bytes.append(&mut frame.bytes);
            terminal.write(Frame {
                bytes,
                cursor_row: frame.cursor_row,
            });
            pump.sent();
        }

        let resize_due = pump.resize_due();
        let deadline = chat.deadline(started.elapsed()).map(|at| started + at);
        // What waited for a handoff to end goes first.
        let mut effects = std::mem::take(&mut held);
        if effects.is_empty() {
            tokio::select! {
                number = signals.next() => break Ok(Ending::Signal(number)),
                ok = written.recv() => {
                    if ok != Some(true) {
                        break Err("The terminal went away.".to_owned());
                    }
                    pump.written();
                },
                batch = next_inputs(&mut inputs) => {
                    if batch.is_empty() {
                        break Ok(Ending::Quit);
                    }
                    // One moment for keys that arrived together.
                    let now = started.elapsed();
                    for input in batch {
                        match input {
                            Input::Resize(new) => pump.resized(new),
                            Input::Key(key) => {
                                effects.extend(chat.key(key, now));
                                pump.changed();
                            }
                        }
                    }
                },
                update = updates.recv(), if loading && !first_link => {
                    // A loader that waits says so again at every retry: only
                    // news is a reason to paint.
                    let changed = match update {
                        // The loader ended: nothing more will come.
                        None => {
                            loading = false;
                            false
                        }
                        Some(Update::Waiting(problem)) => {
                            chat.waiting(&problem.message, problem.backend == Backend::Failing)
                        }
                        Some(Update::Stuck(problem)) => {
                            let failing = problem.backend == Backend::Failing;
                            match chat.stuck(&problem.message, failing, started.elapsed()) {
                                Some(more) => {
                                    effects = more;
                                    true
                                }
                                None => false,
                            }
                        }
                        Some(Update::Nearby(address)) => {
                            chat.nearby(&address);
                            true
                        }
                        Some(Update::Fatal(reason)) => break Err(reason),
                        Some(Update::Ready(ready)) => {
                            let (live, secret, connected, api_url) = *ready;
                            chat.set_address(&api_url);
                            place.api_url = api_url;
                            feed = Some(Feed::start(live.clone()));
                            client = Some(live);
                            token = Some(secret);
                            effects = chat.connected(connected, started.elapsed());
                            true
                        }
                    };
                    if changed {
                        pump.changed();
                    }
                },
                Some((id, update)) = streams.next() => {
                    effects = stream_update(&mut chat, &mut streams, id, update, started.elapsed());
                    pump.changed();
                },
                Some((ticket, update)) = watched.next() => {
                    effects = watched_update(&mut chat, &mut watched, ticket, update, started.elapsed());
                    pump.changed();
                },
                Some(answer) = heard.recv() => {
                    effects = chat.heard(answer, started.elapsed());
                    pump.changed();
                },
                Some(report) = reports.recv() => match report {
                    Report::Stopped { ticket, answer } => {
                        effects = chat.stopped(ticket, answer, started.elapsed());
                        pump.changed();
                    }
                    Report::Withdrawn { ticket, answer } => {
                        effects = chat.withdrawn(ticket, answer, started.elapsed());
                        pump.changed();
                    }
                    Report::Catalog(answer) => {
                        let (more, shown) = chat.catalog_fetched(answer, started.elapsed());
                        effects = more;
                        // An idle session paints nothing for it.
                        if shown {
                            pump.changed();
                        }
                    }
                    Report::Command(answer) => {
                        effects = chat.command_done(answer, started.elapsed());
                        pump.changed();
                    }
                    Report::Opened(answer) => {
                        effects = chat.thread_opened(*answer, started.elapsed());
                        pump.changed();
                    }
                    Report::Overview { thread_id, context, result } => {
                        if chat.overview_refreshed(&thread_id, context, *result) {
                            pump.changed();
                        }
                    }
                    Report::Polled { thread_id, number, latency_ms, overview } => {
                        let overview = overview.map(|overview| *overview);
                        if chat.polled(thread_id.as_deref(), number, latency_ms, overview) {
                            pump.changed();
                        }
                    }
                    Report::Unstarted { thread_id, number, read } => {
                        if chat.unstarted_read(&thread_id, number, *read) {
                            pump.changed();
                        }
                    }
                    Report::Linked(done) => {
                        first_link = false;
                        let (outcome, proven) = *done;
                        if let Some((live, secret)) = proven {
                            // The new connection replaces the old one whole: its
                            // feed, and the launch's loader if it still runs.
                            if loading {
                                loader.abort();
                                loading = false;
                            }
                            feed = Some(Feed::start(live.clone()));
                            client = Some(live);
                            token = Some(secret);
                        }
                        if let LinkOutcome::Linked(linked) = &outcome {
                            place = linked.place.clone();
                        }
                        effects = chat.linked(outcome, started.elapsed());
                        pump.changed();
                    }
                    Report::SignedOut(result) => {
                        if result.is_ok() {
                            feed = None;
                            if loading {
                                loader.abort();
                                loading = false;
                            }
                            client = None;
                            token = None;
                        }
                        effects = chat.signed_out(result, started.elapsed());
                        pump.changed();
                    }
                    Report::Local(result) => {
                        chat.local_done(result);
                        pump.changed();
                    }
                    Report::Imported(result) => {
                        effects = chat.imported(*result);
                        pump.changed();
                    }
                    Report::Health(result) => {
                        chat.health_checked(result);
                        pump.changed();
                    }
                    Report::Copied(copied) => {
                        chat.copy_done(copied);
                        pump.changed();
                    }
                    Report::Checked { ticket, answer } => {
                        effects = chat.checked(ticket, answer, started.elapsed());
                        pump.changed();
                    }
                    Report::Listed { prefix, candidates } => {
                        if chat.paths_listed(&prefix, candidates) {
                            pump.changed();
                        }
                    }
                    Report::HistoryRead(answer) => {
                        effects = chat.history_read(answer, started.elapsed());
                        pump.changed();
                    }
                    Report::Rewound(answer) => {
                        effects = chat.rewound(answer, started.elapsed());
                        pump.changed();
                    }
                },
                Some(item) = next_feed(&mut feed) => {
                    if let Some(changed) = chat.feed(item, started.elapsed()) {
                        effects = changed;
                        pump.changed();
                    }
                },
                Some(line) = scripts.next() => {
                    if scripts.keep(&mut screen.scripts, line) {
                        pump.changed();
                    }
                },
                () = sleep_until(resize_due.unwrap_or_else(Instant::now)), if resize_due.is_some() => {
                    pump.settle_resize(&mut screen.engine);
                    measure(&mut chat, &screen);
                },
                () = sleep_until(deadline.unwrap_or_else(Instant::now)), if deadline.is_some() => {
                    effects = chat.tick(started.elapsed());
                    pump.changed();
                },
            }
        }

        for effect in effects {
            match effect {
                Effect::Quit => break 'session Ok(Ending::Quit),
                Effect::Replay => pump.redraw(),
                Effect::Clear => {
                    screen.clear(&mut chat);
                    pump.redraw();
                }
                Effect::OpenEditor(draft) => handoff = Some(Handoff::Editor(draft)),
                Effect::OpenPager => handoff = Some(Handoff::Pager),
                Effect::Customize { line, edit, done } => {
                    let saved = customize(settings.cli_config.as_deref(), &edit, chat.appearance());
                    chat.customized(&line, &done, saved);
                    pump.changed();
                }
                Effect::Remember(line) => {
                    if let Some(file) = &history_file {
                        file.append(&line);
                    }
                }
                Effect::Send { id, request } => {
                    if let Some(client) = &client {
                        streams.start(id, turn_io::spawn(client.clone(), request));
                    }
                }
                Effect::Watch(effect) => {
                    watch_io::carry(effect, client.as_ref(), &heard_sender, &mut watched);
                }
                Effect::Stop { ticket, thread_id } => {
                    let reports = report_sender.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer = client
                                    .stop(&thread_id)
                                    .await
                                    .map_err(|error| error.to_string());
                                let _ = reports.send(Report::Stopped { ticket, answer });
                            });
                        }
                        // Signed out: answered at once, so no stop is left
                        // waiting for an answer that cannot come.
                        None => {
                            let answer = Err(NOT_CONNECTED.to_owned());
                            let _ = reports.send(Report::Stopped { ticket, answer });
                        }
                    }
                }
                Effect::Withdraw {
                    ticket,
                    thread_id,
                    prompt_id,
                } => {
                    let reports = report_sender.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer = client
                                    .withdraw(&thread_id, &prompt_id)
                                    .await
                                    .map_err(|error| error.delivery());
                                let _ = reports.send(Report::Withdrawn { ticket, answer });
                            });
                        }
                        None => {
                            let answer = Err(Delivery::NotSent);
                            let _ = reports.send(Report::Withdrawn { ticket, answer });
                        }
                    }
                }
                Effect::SaveLeaving(choice) => {
                    let saved = settings.cli_config.as_deref().map(|path| {
                        config::save_leave_choice(path, choice).map_err(|error| error.to_string())
                    });
                    chat.leave_choice_saved(choice, saved);
                }
                Effect::CliConfig {
                    command_id,
                    command_type,
                    args,
                } => {
                    cli_config(
                        &mut chat,
                        settings.cli_config.as_deref(),
                        client.as_ref(),
                        CliConfigRequest {
                            command_id,
                            command_type,
                            args,
                        },
                        started.elapsed(),
                    );
                    pump.changed();
                }
                Effect::Execute { line, thread_id } => {
                    if let Some(client) = client.clone() {
                        let reports = report_sender.clone();
                        tokio::spawn(async move {
                            let answer = client
                                .execute_command(line.as_str(), Some(&thread_id), true)
                                .await
                                .map_err(|error| login::request_failed(client.base_url(), &error));
                            let _ = reports.send(Report::Command(answer));
                        });
                    }
                }
                Effect::SaveCatalog(entries) => {
                    if let (Some(cache), Some(identity)) = (&catalog_cache, &chat.identity) {
                        cache.save(
                            &catalog_cache::Key {
                                api_url: &place.api_url,
                                user: &place.user_id,
                                identity: &identity.id,
                                backend_version: &chat.backend_version,
                            },
                            &entries,
                        );
                    }
                }
                Effect::FetchCatalog => {
                    let reports = report_sender.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer =
                                    client.commands().await.map_err(|error| error.to_string());
                                let _ = reports.send(Report::Catalog(answer));
                            });
                        }
                        // Signed out: a failed fetch, tried again later.
                        None => {
                            let _ = reports.send(Report::Catalog(Err(NOT_CONNECTED.to_owned())));
                        }
                    }
                }
                Effect::OpenThread { thread_id } => {
                    if let Some(client) = client.clone() {
                        let reports = report_sender.clone();
                        tokio::spawn(async move {
                            let answer =
                                loader::open(&client, ThreadRef::unlisted(thread_id)).await;
                            let _ = reports.send(Report::Opened(Box::new(answer)));
                        });
                    }
                }
                Effect::RefreshOverview { thread_id, context } => {
                    if let Some(client) = client.clone() {
                        let reports = report_sender.clone();
                        tokio::spawn(async move {
                            let result = client
                                .overview(&thread_id)
                                .await
                                .map_err(|error| error.to_string());
                            let _ = reports.send(Report::Overview {
                                thread_id,
                                context,
                                result: Box::new(result),
                            });
                        });
                    }
                }
                Effect::Poll { thread_id, number } => {
                    if let Some(client) = client.clone() {
                        let reports = report_sender.clone();
                        tokio::spawn(async move {
                            let latency_ms = health(&client).await.ok().map(|(_, took)| took);
                            let overview = match &thread_id {
                                Some(thread_id) => client.overview(thread_id).await.ok(),
                                None => client.account_overview().await.ok().flatten(),
                            };
                            let _ = reports.send(Report::Polled {
                                thread_id,
                                number,
                                latency_ms,
                                overview: overview.map(Box::new),
                            });
                        });
                    }
                }
                Effect::ReadUnstarted { thread_id, number } => {
                    if let Some(client) = client.clone() {
                        let reports = report_sender.clone();
                        tokio::spawn(async move {
                            let read = loader::read_unstarted(&client, &thread_id).await;
                            let _ = reports.send(Report::Unstarted {
                                thread_id,
                                number,
                                read: Box::new(read),
                            });
                        });
                    }
                }
                Effect::NewThread => {
                    screen.new_thread();
                    pump.redraw();
                }
                // The request goes on on the server; this session stops
                // listening to it.
                Effect::Release(id) => streams.release(id),
                Effect::Link(link) => {
                    first_link = loading && link.first();
                    let here = Here {
                        cli_config: settings.cli_config.clone(),
                        local: settings.local.clone(),
                        nearby: settings.nearby.clone(),
                        args: args.clone(),
                        place: place.clone(),
                        address_from: chat.origin.address.clone(),
                        token: token.clone(),
                        open_as: chat
                            .thread
                            .as_ref()
                            .and(chat.identity.as_ref())
                            .map(|identity| identity.id.clone()),
                    };
                    let reports = report_sender.clone();
                    tokio::spawn(async move {
                        let done = link_io::run(link, here).await;
                        let _ = reports.send(Report::Linked(Box::new(done)));
                    });
                }
                Effect::Logout => {
                    let path = settings.cli_config.clone();
                    let reports = report_sender.clone();
                    tokio::task::spawn_blocking(move || {
                        let _ = reports.send(Report::SignedOut(link_io::logout(path.as_deref())));
                    });
                }
                Effect::Export(request) => {
                    let reports = report_sender.clone();
                    let home = home.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer = file_io::export(client, request, home).await;
                                let _ = reports.send(Report::Local(answer));
                            });
                        }
                        None => {
                            let _ = reports.send(Report::Local(Err(NOT_CONNECTED.to_owned())));
                        }
                    }
                }
                Effect::Download(request) => {
                    let reports = report_sender.clone();
                    let home = home.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer = file_io::download(client, request, home).await;
                                let _ = reports.send(Report::Local(answer));
                            });
                        }
                        None => {
                            let _ = reports.send(Report::Local(Err(NOT_CONNECTED.to_owned())));
                        }
                    }
                }
                Effect::Import { path, thread_id } => {
                    let reports = report_sender.clone();
                    let home = home.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer = file_io::import(client, path, thread_id, home).await;
                                let _ = reports.send(Report::Imported(Box::new(answer)));
                            });
                        }
                        None => {
                            let answer = Err(NOT_CONNECTED.to_owned());
                            let _ = reports.send(Report::Imported(Box::new(answer)));
                        }
                    }
                }
                Effect::Check { ticket, check } => {
                    let reports = report_sender.clone();
                    let (cwd, home) = (cwd.clone(), home.clone());
                    tokio::spawn(async move {
                        let answer = attach_io::off_the_loop(attach_io::DISK_WAIT, move |asking| {
                            check.run(&cwd, home.as_deref(), asking)
                        })
                        .await;
                        let _ = reports.send(Report::Checked { ticket, answer });
                    });
                }
                Effect::ListPaths(prefix) => {
                    let reports = report_sender.clone();
                    let (cwd, home) = (cwd.clone(), home.clone());
                    tokio::task::spawn_blocking(move || {
                        let candidates = attach_io::complete(&prefix, &cwd, home.as_deref());
                        let _ = reports.send(Report::Listed { prefix, candidates });
                    });
                }
                Effect::ReadHistory { thread_id } => {
                    let reports = report_sender.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer = client
                                    .history_with_anchors(&thread_id)
                                    .await
                                    .map(|history| loader::messages(&history))
                                    .map_err(|error| error.to_string());
                                let _ = reports.send(Report::HistoryRead(answer));
                            });
                        }
                        None => {
                            let _ =
                                reports.send(Report::HistoryRead(Err(NOT_CONNECTED.to_owned())));
                        }
                    }
                }
                Effect::Rewind {
                    thread_id,
                    message_id,
                } => {
                    let reports = report_sender.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer =
                                    client.rewind_to(&thread_id, &message_id).await.map_err(
                                        |error| model::rewind_failed(client.base_url(), &error),
                                    );
                                let _ = reports.send(Report::Rewound(answer));
                            });
                        }
                        None => {
                            let _ = reports.send(Report::Rewound(Err(NOT_CONNECTED.to_owned())));
                        }
                    }
                }
                Effect::Removed(range) => screen.removed(range),
                Effect::Copy { text, tools } => {
                    let reports = report_sender.clone();
                    let env = clipboard_io::environment(|name| std::env::var_os(name));
                    tokio::spawn(async move {
                        let copied = clipboard_io::copy(tools, text, env, COPY_WAIT).await;
                        let _ = reports.send(Report::Copied(copied));
                    });
                }
                Effect::Health => {
                    let reports = report_sender.clone();
                    match client.clone() {
                        Some(client) => {
                            tokio::spawn(async move {
                                let answer = health(&client)
                                    .await
                                    .map_err(|error| (error.to_string(), Backend::after(&error)));
                                let _ = reports.send(Report::Health(answer));
                            });
                        }
                        None => {
                            let answer = Err((NOT_CONNECTED.to_owned(), Backend::Fine));
                            let _ = reports.send(Report::Health(answer));
                        }
                    }
                }
            }
        }

        let now = started.elapsed();
        match pump.next() {
            Paint::Replay => terminal.write(screen.replay(&mut chat, now)),
            Paint::Frame => terminal.write(screen.frame(&mut chat, now)),
            Paint::Nothing => {}
        }
    };

    loader.abort();
    drop(feed);
    // No command of the session runs on, whatever ended it.
    drop(scripts);
    pump.leave(&mut screen.engine);
    drop(inputs);
    terminal.leave(screen.leave(&mut chat, started.elapsed()));
    outcome.map(|ending| Left {
        ending,
        thread_id: chat.resume_thread().map(str::to_owned),
        lines: chat.farewell(),
    })
}

/// The backend's health, and the milliseconds its answer took.
async fn health(client: &Client) -> Result<(Health, u64), Error> {
    let asked = std::time::Instant::now();
    let health = client.health().await?;
    let took = u64::try_from(asked.elapsed().as_millis()).unwrap_or(u64::MAX);
    Ok((health, took))
}

/// Tells the model the window's size and the composer's width.
fn measure(chat: &mut Chat, screen: &Screen) {
    chat.composer_width = screen.composer_width();
    let size = screen.engine.size();
    chat.terminal.columns = size.columns;
    chat.terminal.rows = size.rows;
}

/// A stream's update taken: an ended stream is no longer listened to.
fn stream_update(
    chat: &mut Chat,
    streams: &mut Streams<MessageId>,
    id: MessageId,
    update: TurnUpdate,
    now: Duration,
) -> Vec<Effect> {
    if matches!(update, TurnUpdate::Ended(_)) {
        streams.ended(id);
    }
    chat.stream(id, update, now)
}

/// The same for a turn this client did not start.
fn watched_update(
    chat: &mut Chat,
    streams: &mut Streams<nym_core::watch::Ticket>,
    ticket: nym_core::watch::Ticket,
    update: TurnUpdate,
    now: Duration,
) -> Vec<Effect> {
    if matches!(update, TurnUpdate::Ended(_)) {
        streams.ended(ticket);
    }
    chat.watched_update(ticket, update, now)
}

/// A look change: saved where both clients read it, and the look as saved;
/// with nowhere to keep it, `current` changed for this session.
fn customize(
    path: Option<&std::path::Path>,
    edit: &AppearanceEdit,
    current: Appearance,
) -> Result<Appearance, String> {
    match path {
        Some(path) => config::save_appearance(path, edit).map_err(|error| error.to_string()),
        None => {
            let mut appearance = current;
            edit.apply(&mut appearance);
            Ok(appearance)
        }
    }
}

/// An agent's request to read or change this client's status bar.
struct CliConfigRequest {
    command_id: String,
    command_type: String,
    args: serde_json::Map<String, serde_json::Value>,
}

/// Decides the request, keeps a changed layout, and answers the backend.
/// Touches no terminal: it also runs while the editor has it.
fn cli_config(
    chat: &mut Chat,
    path: Option<&std::path::Path>,
    client: Option<&Client>,
    request: CliConfigRequest,
    now: Duration,
) {
    // Against the layout as saved: another client of this account may have
    // changed the file since launch.
    let current = path.map_or_else(|| chat.layout.clone(), config::load_status_bar);
    let (mut body, change) = cli_config_command(&request.command_type, &request.args, &current);
    if let Some(change) = change {
        // Saved first: a layout that could not be kept is not applied, and
        // the agent is told so.
        match path.map_or(Ok(()), |path| config::save_status_bar(path, &change.layout)) {
            Ok(()) => chat.layout_changed(change, now),
            Err(error) => body = cli_config_save_failed(&error),
        }
    }
    if let Some(client) = client.cloned() {
        // Best effort: another client of this account may have answered
        // first.
        let command_id = request.command_id;
        tokio::spawn(async move {
            let _ = client.cli_config_result(&command_id, &body).await;
        });
    }
}

/// The next inputs, those that arrived together; never, while the terminal
/// is handed to another program. Empty when the terminal is gone.
async fn next_inputs(inputs: &mut Option<InputStream>) -> Vec<Input> {
    match inputs {
        Some(inputs) => inputs.next_batch().await,
        None => std::future::pending().await,
    }
}

/// The feed's next item; never, when there is no connection.
async fn next_feed(feed: &mut Option<Feed>) -> Option<FeedItem> {
    match feed {
        Some(feed) => feed.next().await,
        None => std::future::pending().await,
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
    use serde_json::json;

    use super::*;

    #[test]
    fn an_agents_bar_command_is_decided_against_the_layout_as_saved_now() {
        let directory = crate::test_dir::TestDir::new("chat-saved");
        let path = directory.join("cli.json");
        // Launched with the default layout. Since then another client of the
        // account pinned the top bar.
        let mut chat = Chat::new(
            "",
            History::default(),
            crate::look::Appearance::default(),
            false,
            || "id".to_owned(),
        );
        let pin = json!({"bar": "top", "segments": ["model"]});
        let (_, pinned) = cli_config_command(
            "statusbar_set",
            pin.as_object().expect("an object"),
            &chat.layout,
        );
        let pinned = pinned.expect("a change").layout;
        config::save_status_bar(&path, &pinned).expect("saved");

        // The agent sets the bar under the composer only.
        let under = json!({"bar": "under", "segments": ["text:below"]});
        cli_config(
            &mut chat,
            Some(&path),
            None,
            CliConfigRequest {
                command_id: "cmd-1".to_owned(),
                command_type: "statusbar_set".to_owned(),
                args: under.as_object().expect("an object").clone(),
            },
            Duration::ZERO,
        );
        let saved = config::load_status_bar(&path);
        assert_eq!(saved.top, pinned.top, "the other client's top bar is kept");
        assert!(!saved.under.is_empty(), "the agent's bar is saved");
        assert_eq!(chat.layout, saved, "and the session shows what was saved");
    }

    #[test]
    fn a_look_change_with_nowhere_to_keep_it_lasts_for_the_session() {
        // No home directory, so no `cli.json`.
        let current = crate::look::Appearance {
            tool_icon: Some("+".to_owned()),
            ..crate::look::Appearance::default()
        };
        let changed = customize(
            None,
            &AppearanceEdit::SetToolIcon("*".to_owned()),
            current.clone(),
        );
        assert_eq!(
            changed,
            Ok(crate::look::Appearance {
                tool_icon: Some("*".to_owned()),
                ..current
            })
        );
        // With a file, the look as saved there, which keeps the rest of it.
        let directory = crate::test_dir::TestDir::new("chat-look");
        let path = directory.join("cli.json");
        std::fs::write(&path, r##"{"theme": {"prompt": "#123456"}}"##).expect("seeded");
        let saved = customize(
            Some(&path),
            &AppearanceEdit::SetToolIcon("*".to_owned()),
            crate::look::Appearance::default(),
        )
        .expect("saved");
        assert_eq!(saved, config::load_appearance(&path));
        assert_eq!(saved.tool_icon.as_deref(), Some("*"));
        assert!(
            !saved.colors.is_empty(),
            "the file's colors, not the session's"
        );
    }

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
}
