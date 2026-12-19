//! A scripted session without a backend: a canned reply streams into the
//! transcript while the composer stays usable. It exists to exercise the
//! event loop, the writer and the terminal engine on real terminals, and it
//! is what the PTY tests drive.
//!
//! Settings come from the environment so tests can pin them:
//! `NYM_DEMO_RESIZE` (`keep`, `replay`, `smart`) and `NYM_DEMO_TICK_MS`.

use std::io::Write as _;
use std::process::ExitCode;
use std::time::{Duration, Instant};

use nym_core::composer::{Key, KeyCode};
use nym_core::row::{Attrs, Color, Row, Span, Style, soft_wrap_line};
use nym_core::text;
use nym_term::caps::TerminalInfo;
use nym_term::engine::{
    Caret, Engine, Frame, ResizeAction, ResizePolicy, Size, fresh_line, resize_action,
};
use nym_term::io::{Input, InputStream, Terminal};
use nym_term::modes::Modes;
use tokio::sync::mpsc;
use tokio::time::{Instant as TokioInstant, sleep_until};

/// How long the window must hold still before a resize is acted on.
const RESIZE_DEBOUNCE: Duration = Duration::from_millis(120);
/// A resize that arrives at least this long after the last frame was written
/// finds a terminal that has certainly drawn that frame. Sooner than that
/// (while a reply streams, say) the frame may still have been on its way.
const SETTLE: Duration = Duration::from_millis(200);
/// Rows a replay prints at most.
const REPLAY_ROW_CAP: usize = 3000;

const REPLY: &str = "Here is a reply that streams in small pieces, the way a model \
answer arrives. The first paragraph is long enough to wrap on most terminals, so the \
word wrapping and the commit of finished lines can both be watched.\n\
\n\
A code block follows. Its long line is written as one logical line, so selecting it \
returns the exact text even where the terminal wrapped it:\n\
\n\
```rust\n\
fn main() {\n\
\x20   let greeting = format!(\"{}, {}! This line is deliberately far longer than any reasonable terminal width so that it has to wrap.\", \"Hello\", \"world\");\n\
\x20   println!(\"{greeting}\");\n\
}\n\
```\n\
\n\
Wide characters keep their columns: 日本語のテキスト and an emoji 🙂 sit on the grid.\n\
\n\
That is the whole reply.\n";

const PANEL: [&str; 6] = [
    "/help      shows  the command list",
    "/model     menu   pick a model",
    "/tools     panel  enable and disable tools",
    "/theme     menu   switch colors",
    "/redraw    runs   reprint the transcript",
    "/exit      runs   leave",
];

/// One logical line of the transcript. Rows are derived from it at whatever
/// width the terminal has, which is what makes a replay possible.
#[derive(Clone)]
struct Line {
    spans: Vec<Span>,
    /// Code: write as one logical line and let the terminal wrap it.
    soft: bool,
}

impl Line {
    fn prose(text: impl Into<String>, style: Style) -> Self {
        Self {
            spans: vec![Span::styled(text, style)],
            soft: false,
        }
    }

    fn rows(&self, width: usize) -> Vec<Row> {
        if self.soft {
            return soft_wrap_line(&self.spans, width);
        }
        let style = self
            .spans
            .first()
            .map(|span| span.style)
            .unwrap_or_default();
        let content: String = self.spans.iter().map(|span| span.text.as_str()).collect();
        word_wrap(&content, width)
            .into_iter()
            .map(|piece| Row::from_spans(vec![Span::styled(piece, style)]))
            .collect()
    }
}

/// Greedy word wrap, enough for the demo. The real wrapper lives in the
/// renderer.
fn word_wrap(content: &str, width: usize) -> Vec<String> {
    let mut rows = Vec::new();
    let mut current = String::new();
    for word in content.split(' ') {
        let needed = text::width(&current) + usize::from(!current.is_empty()) + text::width(word);
        if needed > width && !current.is_empty() {
            rows.push(std::mem::take(&mut current));
        }
        if !current.is_empty() {
            current.push(' ');
        }
        current.push_str(word);
        while text::width(&current) > width {
            let (head, _) = text::prefix_fitting(&current, width);
            let cut = head
                .len()
                .max(current.chars().next().map_or(1, char::len_utf8));
            rows.push(current[..cut].to_string());
            current = current[cut..].to_string();
        }
    }
    rows.push(current);
    rows
}

struct Demo {
    engine: Engine,
    policy: ResizePolicy,
    transcript: Vec<Line>,
    /// Finished lines not yet handed to the engine.
    pending: Vec<Line>,
    /// The unfinished line of the streaming reply.
    tail: String,
    in_code: bool,
    /// Byte offset into [`REPLY`] while a reply is streaming.
    stream: Option<usize>,
    started: Instant,
    spinner: usize,
    composer: String,
    turns: usize,
}

fn dim() -> Style {
    Style::default().attr(Attrs::DIM)
}

fn accent() -> Style {
    Style::fg(Color::Rgb(125, 174, 255))
}

impl Demo {
    fn commit(&mut self, line: Line) {
        self.transcript.push(line.clone());
        self.pending.push(line);
    }

    fn submit(&mut self) {
        let message = std::mem::take(&mut self.composer);
        self.turns += 1;
        self.commit(Line::prose(
            format!("› {message}"),
            accent().attr(Attrs::BOLD),
        ));
        self.commit(Line::prose("", Style::default()));
        self.stream = Some(0);
        self.started = Instant::now();
    }

    fn stop(&mut self, note: &str) {
        if self.stream.take().is_some() {
            let partial = std::mem::take(&mut self.tail);
            if !partial.is_empty() {
                self.commit(Line::prose(partial, Style::default()));
            }
            self.in_code = false;
            self.commit(Line::prose(note, dim()));
            self.commit(Line::prose("", Style::default()));
        }
    }

    /// Moves the scripted reply forward by a few characters.
    fn advance(&mut self) {
        let Some(mut offset) = self.stream else {
            return;
        };
        for _ in 0..3 {
            let Some(character) = REPLY[offset..].chars().next() else {
                self.stream = Some(offset);
                self.stop(&format!("❋ turn {} done", self.turns));
                return;
            };
            offset += character.len_utf8();
            if character != '\n' {
                self.tail.push(character);
                continue;
            }
            let line = std::mem::take(&mut self.tail);
            if line.starts_with("```") {
                self.in_code = !self.in_code;
                let label = line.trim_start_matches('`');
                let label = if label.is_empty() { "╰─" } else { label };
                self.commit(Line::prose(label, dim()));
            } else if self.in_code {
                self.commit(Line {
                    spans: vec![Span::styled(line, Style::fg(Color::Rgb(152, 195, 121)))],
                    soft: true,
                });
            } else {
                self.commit(Line::prose(line, Style::default()));
            }
        }
        self.stream = Some(offset);
    }

    fn panel_open(&self) -> bool {
        self.composer.starts_with('/')
    }

    /// The live region for the current state, and where the caret goes.
    fn live(&self) -> (Vec<Row>, Caret) {
        let width = usize::from(self.engine.size().columns);
        let mut rows = Vec::new();
        if !self.tail.is_empty() {
            let line = if self.in_code {
                Line {
                    spans: vec![Span::styled(self.tail.clone(), dim())],
                    soft: true,
                }
            } else {
                Line::prose(self.tail.clone(), dim())
            };
            rows.extend(line.rows(width).into_iter().map(|mut row| {
                row.soft_wrap = false;
                row
            }));
        }
        rows.push(Row::blank());
        let status = if self.stream.is_some() {
            let frames = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];
            let seconds = self.started.elapsed().as_secs();
            format!(
                "{} streaming {seconds}s · esc to stop",
                frames[self.spinner % frames.len()]
            )
        } else {
            format!("● ready · {} turns · ctrl+d to exit", self.turns)
        };
        rows.push(Row::from_spans(vec![Span::styled(status, dim())]));

        let inner = width.saturating_sub(2);
        let border = |left: char, right: char| {
            let mut line = String::from(left);
            line.extend(std::iter::repeat_n('─', inner));
            line.push(right);
            Row::from_spans(vec![Span::styled(line, accent())])
        };
        rows.push(border('╭', '╮'));
        let caret_row = rows.len();
        let room = inner.saturating_sub(3);
        // Show the end of a message that is longer than the box.
        let mut shown = self.composer.as_str();
        while text::width(shown) > room {
            let first = shown.chars().next().map_or(1, char::len_utf8);
            shown = &shown[first..];
        }
        let padding = room - text::width(shown);
        rows.push(Row::from_spans(vec![
            Span::styled("│ ", accent()),
            Span::styled("› ", accent().attr(Attrs::BOLD)),
            Span::plain(shown),
            Span::plain(" ".repeat(padding)),
            Span::styled("│", accent()),
        ]));
        rows.push(border('╰', '╯'));
        if self.panel_open() {
            for entry in PANEL
                .iter()
                .filter(|entry| entry.starts_with(self.composer.as_str()))
            {
                rows.push(Row::from_spans(vec![Span::styled(
                    format!("  {entry}"),
                    dim(),
                )]));
            }
        }
        let caret = Caret {
            row: caret_row,
            column: 4 + text::width(shown),
        };
        (rows, caret)
    }

    fn take_commits(&mut self) -> Vec<Row> {
        let width = usize::from(self.engine.size().columns);
        self.pending
            .drain(..)
            .flat_map(|line| line.rows(width))
            .collect()
    }

    fn frame(&mut self) -> Frame {
        let commits = self.take_commits();
        let (live, caret) = self.live();
        self.engine.frame(&commits, &live, Some(caret))
    }

    fn replay(&mut self) -> Frame {
        self.pending.clear();
        let width = usize::from(self.engine.size().columns);
        let mut rows: Vec<Row> = self
            .transcript
            .iter()
            .flat_map(|line| line.rows(width))
            .collect();
        if rows.len() > REPLAY_ROW_CAP {
            rows.drain(..rows.len() - REPLAY_ROW_CAP);
            rows.insert(
                0,
                Row::from_spans(vec![Span::styled("earlier output: /transcript", dim())]),
            );
        }
        let (live, caret) = self.live();
        self.engine.replay(&rows, &live, Some(caret))
    }
}

fn policy_from_env() -> ResizePolicy {
    match std::env::var("NYM_DEMO_RESIZE").as_deref() {
        Ok("keep") => ResizePolicy::Keep,
        Ok("replay") => ResizePolicy::Replay,
        _ => ResizePolicy::Smart,
    }
}

/// Runs the demo until the user leaves.
pub fn run() -> ExitCode {
    let runtime = match tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
    {
        Ok(runtime) => runtime,
        Err(error) => return fail(&format!("could not start: {error}")),
    };
    let outcome = runtime.block_on(session());
    // By now the terminal is restored and the live region erased, so this
    // lands where the footer was.
    match outcome {
        Ok(ending) => {
            let _ = std::io::stdout().write_all(b"Resume with: nym demo\n");
            match ending {
                Ending::Quit => ExitCode::SUCCESS,
                // The shell convention for a process ended by a signal.
                Ending::Signal(number) => ExitCode::from(128 + number),
            }
        }
        Err(message) => fail(&message),
    }
}

fn fail(message: &str) -> ExitCode {
    let _ = std::io::stderr().write_all(format!("nym: {message}\n").as_bytes());
    ExitCode::FAILURE
}

/// The signals that ask the process to end.
#[cfg(unix)]
struct Signals {
    terminate: tokio::signal::unix::Signal,
    hangup: tokio::signal::unix::Signal,
    interrupt: tokio::signal::unix::Signal,
    quit: tokio::signal::unix::Signal,
}

#[cfg(unix)]
impl Signals {
    fn install() -> std::io::Result<Self> {
        use tokio::signal::unix::{SignalKind, signal};
        Ok(Self {
            terminate: signal(SignalKind::terminate())?,
            hangup: signal(SignalKind::hangup())?,
            interrupt: signal(SignalKind::interrupt())?,
            quit: signal(SignalKind::quit())?,
        })
    }

    /// Resolves with the number of the signal that arrived.
    async fn next(&mut self) -> u8 {
        tokio::select! {
            _ = self.terminate.recv() => 15,
            _ = self.hangup.recv() => 1,
            _ = self.interrupt.recv() => 2,
            _ = self.quit.recv() => 3,
        }
    }
}

#[cfg(not(unix))]
struct Signals;

#[cfg(not(unix))]
impl Signals {
    #[allow(clippy::unnecessary_wraps)]
    fn install() -> std::io::Result<Self> {
        Ok(Self)
    }

    async fn next(&mut self) -> u8 {
        // In raw mode Ctrl+C is a key; this is the console being closed.
        let _ = tokio::signal::ctrl_c().await;
        2
    }
}

/// Why the session ended.
enum Ending {
    /// The user left.
    Quit,
    /// A signal asked the process to end.
    Signal(u8),
}

/// A window size change that is waiting for the window to hold still.
struct PendingResize {
    size: Size,
    at: TokioInstant,
    /// The smallest width seen since the last frame.
    narrowest: u16,
    /// The terminal had certainly drawn the last frame before it resized.
    settled: bool,
}

async fn session() -> Result<Ending, String> {
    // Handlers first: a signal that arrives once the terminal is in raw mode
    // must find them installed, or the default action kills the process
    // with the terminal still raw.
    let mut signals = Signals::install().map_err(|error| format!("could not start: {error}"))?;
    let (written_sender, mut written) = mpsc::unbounded_channel::<bool>();
    let terminal = Terminal::enter(Modes::all(), move |ok| {
        let _ = written_sender.send(ok);
    })
    .map_err(|error| format!("not a terminal: {error}"))?;
    let size = nym_term::io::size();

    let info = TerminalInfo::detect(|name| std::env::var(name).ok());
    let tick = std::env::var("NYM_DEMO_TICK_MS")
        .ok()
        .and_then(|value| value.parse().ok())
        .map_or(Duration::from_millis(25), Duration::from_millis);
    let mut demo = Demo {
        engine: Engine::new(info, size),
        policy: policy_from_env(),
        transcript: Vec::new(),
        pending: Vec::new(),
        tail: String::new(),
        in_code: false,
        stream: None,
        started: Instant::now(),
        spinner: 0,
        composer: String::new(),
        turns: 0,
    };
    demo.commit(Line::prose(
        "nym engine demo: type a message and press enter.",
        dim(),
    ));
    demo.commit(Line::prose("", Style::default()));

    let mut inputs = InputStream::new();

    // One frame in flight: the next is built only after the writer reports
    // the previous one, so a stalled terminal delays frames, never queues them.
    let mut in_flight = true;
    let mut dirty = false;
    let mut redraw = false;
    let mut last_written = TokioInstant::now();
    let mut first = demo.frame();
    let mut bytes = fresh_line(size.columns);
    bytes.append(&mut first.bytes);
    terminal.write(Frame {
        bytes,
        cursor_row: first.cursor_row,
    });

    let mut resizing: Option<PendingResize> = None;
    let mut next_tick = TokioInstant::now() + tick;
    let mut next_spin = TokioInstant::now() + Duration::from_millis(100);
    let far = || TokioInstant::now() + Duration::from_secs(86_400);
    let mut failure = None;
    let mut ending = Ending::Quit;

    loop {
        let streaming = demo.stream.is_some();
        let resize_at = resizing.as_ref().map_or_else(far, |pending| pending.at);
        tokio::select! {
            number = signals.next() => {
                ending = Ending::Signal(number);
                break;
            },
            ok = written.recv() => {
                if ok != Some(true) {
                    failure = Some("the terminal went away".to_string());
                    break;
                }
                in_flight = false;
                last_written = TokioInstant::now();
            },
            input = inputs.next() => match input {
                None => break,
                Some(Input::Resize(new)) => {
                    // Painting stops until the window holds still.
                    let at = TokioInstant::now() + RESIZE_DEBOUNCE;
                    resizing = Some(match resizing.take() {
                        Some(pending) => PendingResize {
                            size: new,
                            at,
                            narrowest: pending.narrowest.min(new.columns),
                            settled: pending.settled,
                        },
                        None => PendingResize {
                            size: new,
                            at,
                            narrowest: new.columns,
                            settled: !in_flight && last_written.elapsed() >= SETTLE,
                        },
                    });
                },
                Some(Input::Key(key)) => match handle_key(&mut demo, key) {
                    KeyOutcome::Exit => break,
                    KeyOutcome::Redraw => redraw = true,
                    KeyOutcome::Changed => {
                        if demo.stream == Some(0) {
                            next_tick = TokioInstant::now() + tick;
                        }
                        dirty = true;
                    },
                },
            },
            () = sleep_until(next_tick), if streaming => {
                demo.advance();
                next_tick += tick;
                dirty = true;
            },
            () = sleep_until(next_spin), if streaming => {
                demo.spinner += 1;
                next_spin = TokioInstant::now() + Duration::from_millis(100);
                dirty = true;
            },
            () = sleep_until(resize_at), if resizing.is_some() && !in_flight => {
                let pending = resizing.take().expect("guarded by the branch condition");
                let action = resize_action(
                    demo.policy,
                    demo.engine.size(),
                    pending.size,
                    pending.narrowest,
                    demo.engine.live_height(),
                    demo.engine.info().clears_scrollback,
                );
                demo.engine.resize(pending.size, pending.settled);
                redraw |= action == ResizeAction::Replay;
                dirty = true;
            },
        }
        // Nothing is painted while a frame is in flight or the window is
        // still changing size. A redraw asked for meanwhile is served after.
        if in_flight || resizing.is_some() {
            continue;
        }
        if redraw {
            terminal.write(demo.replay());
            in_flight = true;
            redraw = false;
            dirty = false;
        } else if dirty {
            terminal.write(demo.frame());
            in_flight = true;
            dirty = false;
        }
    }

    // Leave nothing of the footer behind. If the window changed size and the
    // engine has not heard yet, tell it now, so the erase starts from the
    // cautious estimate and not from a stale one.
    if let Some(pending) = resizing {
        demo.engine.resize(pending.size, false);
    }
    drop(inputs);
    terminal.leave(demo.engine.erase_live());
    failure.map_or(Ok(ending), Err)
}

enum KeyOutcome {
    Changed,
    Redraw,
    Exit,
}

fn handle_key(demo: &mut Demo, key: Key) -> KeyOutcome {
    let (code, mods) = match key {
        Key::Paste(pasted) => {
            demo.composer
                .push_str(&text::sanitize(&pasted).replace(['\n', '\t'], " "));
            return KeyOutcome::Changed;
        }
        Key::Press { code, mods } => (code, mods),
    };
    match code {
        KeyCode::Char('d') if mods.ctrl => {
            if demo.composer.is_empty() {
                return KeyOutcome::Exit;
            }
        }
        KeyCode::Char('c') if mods.ctrl => {
            if demo.stream.is_some() {
                demo.stop("⏹ stopped");
            } else {
                demo.composer.clear();
            }
        }
        KeyCode::Char('l') if mods.ctrl => return KeyOutcome::Redraw,
        KeyCode::Escape => {
            if demo.panel_open() {
                demo.composer.clear();
            } else {
                demo.stop("⏹ stopped");
            }
        }
        KeyCode::Enter => match demo.composer.as_str() {
            "" => {}
            "/exit" => return KeyOutcome::Exit,
            "/redraw" => {
                demo.composer.clear();
                return KeyOutcome::Redraw;
            }
            "/panic" => panic!("demo panic requested"),
            "/threadpanic" => {
                // A panic on a thread the process would otherwise survive.
                let worker = std::thread::spawn(|| panic!("demo worker panic requested"));
                let _ = worker.join();
            }
            _ if demo.stream.is_some() => {}
            _ => demo.submit(),
        },
        KeyCode::Backspace => {
            let last = text::graphemes(&demo.composer)
                .next_back()
                .map_or(0, str::len);
            let keep = demo.composer.len() - last;
            demo.composer.truncate(keep);
        }
        KeyCode::Char(character) if !mods.ctrl && !mods.alt => demo.composer.push(character),
        _ => {}
    }
    KeyOutcome::Changed
}
