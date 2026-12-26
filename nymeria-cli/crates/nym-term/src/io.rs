//! The parts of the engine that touch the real terminal: raw mode, the
//! writer thread, the input stream, and the one way back to a usable shell.
//!
//! Everything here goes through `crossterm`, and nothing outside this module
//! names a `crossterm` type, so the backend can be replaced in one place.
//!
//! # Ownership of the terminal
//!
//! One lock ([`SHARED`]) guards everything that decides what reaches the
//! terminal: whether a session is active, the output handle, and how far the
//! cursor is below the top of the live region. The writer thread holds it
//! for the whole of a write, and the restore path takes it before it does
//! anything, so the two cannot interleave: a frame is either fully written
//! before the terminal is restored, or dropped.
//!
//! Output goes through a private handle ([`Output`]), not through
//! `std::io::stdout`: that one is line buffered and would cut each frame
//! into two writes at its last line break.

#[cfg(unix)]
use std::fs::File;
use std::future::poll_fn;
use std::io;
#[cfg(unix)]
use std::io::Write as _;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, MutexGuard, Once, TryLockError, mpsc};
use std::task::{Context, Poll};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use crossterm::event::{
    Event, EventStream, KeyCode as BackendKey, KeyEvent, KeyEventKind, KeyModifiers,
};
use futures_core::Stream;
use nym_core::composer::{KEY_GAP, Key, KeyCode, Modifiers};

use crate::caps::Platform;
use crate::engine::{Frame, Size};
use crate::modes::{self, ERASE_DOWN, Modes};

/// How long the exit paths wait for a write that is stuck on a terminal
/// that stopped reading, before giving up on the escape sequences and only
/// leaving raw mode.
const STUCK_WRITE_PATIENCE: Duration = Duration::from_secs(1);

struct Shared {
    /// The modes to undo while a session is active. `None` means the
    /// terminal is in its normal state.
    active: Option<Modes>,
    /// Rows between the cursor and the top of the live region, as of the
    /// last frame written.
    cursor_row: usize,
    /// The private output handle, opened on first use.
    out: Option<Output>,
    /// The bytes that set the window title the session shows, written
    /// again when the terminal is taken back after a handoff.
    title: Option<String>,
    /// The console output mode to put back (Windows only).
    #[cfg(windows)]
    saved_console_mode: Option<u32>,
}

static SHARED: Mutex<Shared> = Mutex::new(Shared {
    active: None,
    cursor_row: 0,
    out: None,
    title: None,
    #[cfg(windows)]
    saved_console_mode: None,
});

/// Set as soon as a restore begins, before the lock is taken, so that a
/// writer which gets the lock first after a timed-out restore still stops.
static RESTORING: AtomicBool = AtomicBool::new(false);

/// Another program has the terminal ([`Terminal::suspend`]).
static HANDED_OUT: AtomicBool = AtomicBool::new(false);

fn shared() -> MutexGuard<'static, Shared> {
    // A panic while the lock was held does not make the state unusable:
    // every field is valid at every point.
    SHARED
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
}

/// The lock, or `None` if it stays taken for [`STUCK_WRITE_PATIENCE`].
fn shared_with_patience() -> Option<MutexGuard<'static, Shared>> {
    let deadline = Instant::now() + STUCK_WRITE_PATIENCE;
    loop {
        match SHARED.try_lock() {
            Ok(guard) => return Some(guard),
            Err(TryLockError::Poisoned(poisoned)) => return Some(poisoned.into_inner()),
            Err(TryLockError::WouldBlock) if Instant::now() >= deadline => return None,
            Err(TryLockError::WouldBlock) => std::thread::sleep(Duration::from_millis(5)),
        }
    }
}

/// The terminal to write to, without std's line buffering.
///
/// On Windows this is the console and not a file: a console reads the bytes
/// written to its handle in its code page, which is hardly ever UTF-8, and
/// only its own call takes text as it is. (Switching the code page instead
/// would switch it for the shell too, which shares the console.)
struct Output {
    #[cfg(unix)]
    terminal: File,
    #[cfg(windows)]
    terminal: crossterm_winapi::Console,
}

impl Output {
    fn open() -> io::Result<Self> {
        #[cfg(unix)]
        let terminal = {
            use std::os::fd::AsFd as _;
            File::from(io::stdout().as_fd().try_clone_to_owned()?)
        };
        #[cfg(windows)]
        let terminal = crossterm_winapi::Console::output()?;
        Ok(Self { terminal })
    }

    /// Writes all of `bytes`, UTF-8 text, in one write where the terminal
    /// takes it whole.
    fn write_all(&mut self, bytes: &[u8]) -> io::Result<()> {
        if bytes.is_empty() {
            return Ok(());
        }
        #[cfg(unix)]
        return self.terminal.write_all(bytes);
        #[cfg(windows)]
        return self.terminal.write_char_buffer(bytes).map(drop);
    }
}

/// Windows consoles interpret escape sequences only when asked to, and wrap
/// at the last column immediately unless told to wait for the next
/// character like every other terminal. Both are per-console modes that the
/// parent shell may or may not have left on.
#[cfg(windows)]
mod console {
    use crossterm_winapi::{ConsoleMode, Handle};

    const ENABLE_VIRTUAL_TERMINAL_PROCESSING: u32 = 0x0004;
    const DISABLE_NEWLINE_AUTO_RETURN: u32 = 0x0008;

    /// Switches both modes on and returns the mode to put back.
    pub fn enable() -> std::io::Result<u32> {
        let mode = ConsoleMode::from(Handle::current_out_handle()?);
        let saved = mode.mode()?;
        mode.set_mode(saved | ENABLE_VIRTUAL_TERMINAL_PROCESSING | DISABLE_NEWLINE_AUTO_RETURN)?;
        Ok(saved)
    }

    pub fn restore(saved: u32) {
        if let Ok(handle) = Handle::current_out_handle() {
            let _ = ConsoleMode::from(handle).set_mode(saved);
        }
    }
}

/// The terminal's size, or 80 by 24 when it cannot be read.
#[must_use]
pub fn size() -> Size {
    let (columns, rows) = crossterm::terminal::size().unwrap_or((80, 24));
    Size {
        columns: columns.max(1),
        rows: rows.max(2),
    }
}

/// Puts the terminal back: erases the live region, restores every mode and
/// leaves raw mode. Safe to call from any exit path, any number of times.
///
/// If a write is stuck (the terminal stopped reading), the escape sequences
/// are skipped after a short wait; raw mode is left regardless, because that
/// is what the user's shell needs most and it does not depend on the
/// terminal reading anything.
pub fn restore() {
    undo_modes();
    leave_raw_mode();
}

/// Erases the live region and undoes every mode but raw mode.
fn undo_modes() {
    RESTORING.store(true, Ordering::SeqCst);
    if let Some(mut state) = shared_with_patience()
        && let Some(modes) = state.active.take()
    {
        let mut out = String::from(modes::SYNC_END);
        out.push_str("\x1b[0m\r");
        let above = std::mem::take(&mut state.cursor_row);
        if above > 0 {
            out.push_str(&format!("\x1b[{above}A"));
        }
        out.push_str(ERASE_DOWN);
        out.push_str(&modes::restore(modes));
        if let Some(output) = state.out.as_mut() {
            // Nothing useful can be done if the terminal is gone.
            let _ = output.write_all(out.as_bytes());
        }
        #[cfg(windows)]
        if let Some(saved) = state.saved_console_mode.take() {
            console::restore(saved);
        }
    }
}

/// Puts the terminal's settings back. Waits for nothing.
fn leave_raw_mode() {
    let _ = crossterm::terminal::disable_raw_mode();
    launch::put_back();
}

/// Whether another program has the terminal ([`Terminal::suspend`]).
#[must_use]
pub fn handed_out() -> bool {
    HANDED_OUT.load(Ordering::SeqCst)
}

/// [`restore`] for a thread that is about to end the process in place of
/// one that does not: it comes back in a bounded time, also when a write
/// blocks that has nobody to interrupt it. For a terminal that is this
/// program's: one [`handed_out`] is the other program's to put back.
pub fn restore_or_give_up() {
    let (done, restored) = mpsc::channel();
    // Not started: `done` is dropped with it, and nothing is waited for.
    let _ = std::thread::Builder::new().spawn(move || {
        restore();
        let _ = done.send(());
    });
    if restored.recv_timeout(2 * STUCK_WRITE_PATIENCE).is_err() {
        // It hangs in the write before this, and this needs no write.
        leave_raw_mode();
    }
}

/// The terminal's settings when the session began. Raw mode is undone to
/// whatever it was entered from, and after a handoff that is what the
/// program left: one killed with echo off would leave it off for the next
/// program and then the shell. So these are put back whenever the terminal
/// is handed back.
mod launch {
    #[cfg(unix)]
    static SETTINGS: std::sync::OnceLock<rustix::termios::Termios> = std::sync::OnceLock::new();

    /// Keeps the settings as they are now, the first time only.
    pub fn remember() {
        #[cfg(unix)]
        with_terminal(|fd| {
            if let Ok(settings) = rustix::termios::tcgetattr(fd) {
                let _ = SETTINGS.set(settings);
            }
        });
    }

    pub fn put_back() {
        #[cfg(unix)]
        if let Some(settings) = SETTINGS.get() {
            with_terminal(|fd| {
                let _ =
                    rustix::termios::tcsetattr(fd, rustix::termios::OptionalActions::Now, settings);
            });
        }
    }

    /// The terminal raw mode works on: standard input when it is one, else
    /// the controlling terminal, as `crossterm` chooses.
    #[cfg(unix)]
    fn with_terminal(work: impl FnOnce(std::os::fd::BorrowedFd<'_>)) {
        use std::io::IsTerminal as _;
        use std::os::fd::AsFd as _;
        let stdin = std::io::stdin();
        if stdin.is_terminal() {
            work(stdin.as_fd());
        } else if let Ok(tty) = std::fs::File::open("/dev/tty") {
            work(tty.as_fd());
        }
    }
}

/// Makes every panic fatal, after restoring the terminal.
///
/// The restore has to happen before the report is printed, so the message
/// lands on a usable terminal and not inside the live region. And the
/// process has to end even when the panic was on a thread whose death the
/// program would otherwise survive (a worker, a spawned task): once the
/// terminal has been handed back, a client that keeps running would be
/// typing into a cooked-mode terminal over its own footer.
fn install_panic_hook() {
    static INSTALL: Once = Once::new();
    INSTALL.call_once(|| {
        let previous = std::panic::take_hook();
        std::panic::set_hook(Box::new(move |info| {
            restore();
            previous(info);
            std::process::exit(101);
        }));
    });
}

enum Message {
    /// Write, then tell the owner how it went.
    Frame(Frame),
    /// Write without a report (the erase before a handoff or at exit).
    Quiet(Frame),
    /// Set the window title: the bytes, kept for after a handoff.
    Title(String),
    /// Everything queued before this has been dealt with.
    Sync(mpsc::Sender<()>),
}

/// The terminal while the client owns it: raw mode and the optional modes
/// are on, and a dedicated thread writes frames so that a terminal which
/// stops reading (flow control, a stalled link) can never stall the event
/// loop. The terminal is restored when this value is dropped, on panic, and
/// through [`restore`].
pub struct Terminal {
    modes: Modes,
    sender: Option<mpsc::Sender<Message>>,
    thread: Option<JoinHandle<()>>,
}

impl Terminal {
    /// Enters raw mode, switches the requested modes on and starts the
    /// writer. `on_written` runs on the writer thread after each frame given
    /// to [`Self::write`], with `false` when the terminal could not be
    /// written to.
    ///
    /// # Errors
    ///
    /// Fails when standard input is not a terminal or raw mode is refused.
    pub fn enter(modes: Modes, on_written: impl Fn(bool) + Send + 'static) -> io::Result<Self> {
        install_panic_hook();
        launch::remember();
        let (sender, receiver) = mpsc::channel::<Message>();
        let thread = std::thread::Builder::new()
            .name("terminal-writer".to_string())
            .spawn(move || write_loop(&receiver, &on_written))?;
        let terminal = Self {
            modes,
            sender: Some(sender),
            thread: Some(thread),
        };
        terminal.activate()?;
        Ok(terminal)
    }

    /// Queues a frame. The caller keeps at most one frame in flight: it
    /// builds the next one only after `on_written` reported this one, so a
    /// stalled terminal delays frames instead of queueing stale ones.
    pub fn write(&self, frame: Frame) {
        self.send(Message::Frame(frame));
    }

    /// Shows `title` as the window title, cleaned ([`modes::set_title`]),
    /// in order with the frames. Nothing is written where the title is not
    /// one of the modes; every way out puts the old title back.
    pub fn set_title(&self, title: &str) {
        if self.modes.title {
            self.send(Message::Title(modes::set_title(title)));
        }
    }

    /// Hands the terminal back completely, for an external program (the
    /// editor, the pager). `erase` is [`crate::engine::Engine::erase_live`].
    /// Stop reading input first (drop the [`InputStream`]), or keystrokes
    /// meant for the program are stolen.
    pub fn suspend(&self, erase: Frame) {
        self.send(Message::Quiet(erase));
        self.drain();
        undo_modes();
        // Before raw mode is left: from then on Ctrl+C is a signal, and the
        // program's.
        HANDED_OUT.store(true, Ordering::SeqCst);
        leave_raw_mode();
        write_now(modes::SAVE_CURSOR);
    }

    /// While the terminal is handed out: switches off what a program that
    /// did not end on its own terms may have left on ([`modes::RECLAIM`]).
    /// For a program that ended normally there is nothing to do: it put back
    /// what it changed.
    pub fn reclaim(&self) {
        write_now(modes::RECLAIM);
    }

    /// Takes the terminal again after [`Self::suspend`].
    ///
    /// # Errors
    ///
    /// Fails when raw mode is refused.
    pub fn resume(&self) -> io::Result<()> {
        self.activate()
    }

    /// Leaves for good: writes `erase`, restores the terminal and stops the
    /// writer. Whatever the caller prints next lands where the live region
    /// was.
    pub fn leave(mut self, erase: Frame) {
        self.send(Message::Quiet(erase));
        let responsive = self.drain();
        restore();
        self.sender.take();
        if let Some(thread) = self.thread.take() {
            // With its channel closed the writer ends. One that is stuck in a
            // write is left behind; the process is about to exit.
            if responsive {
                let _ = thread.join();
            }
        }
    }

    fn activate(&self) -> io::Result<()> {
        crossterm::terminal::enable_raw_mode()?;
        HANDED_OUT.store(false, Ordering::SeqCst);
        let mut state = shared();
        if state.out.is_none() {
            state.out = Some(Output::open()?);
        }
        #[cfg(windows)]
        if state.saved_console_mode.is_none() {
            state.saved_console_mode = console::enable().ok();
        }
        // Still set only when the handoff's restore gave up on a stuck write:
        // it is written now, so that every push on the terminal's stacks
        // (title, keyboard) has its pop.
        let mut enter = state.active.take().map(modes::restore).unwrap_or_default();
        state.active = Some(self.modes);
        state.cursor_row = 0;
        RESTORING.store(false, Ordering::SeqCst);
        enter.push_str(&modes::enter(self.modes));
        // Back from a handoff: the title the session showed, again.
        if let Some(title) = &state.title {
            enter.push_str(title);
        }
        match state.out.as_mut() {
            Some(output) => output.write_all(enter.as_bytes()),
            None => Ok(()),
        }
    }

    fn send(&self, message: Message) {
        if let Some(sender) = &self.sender {
            // A send only fails when the writer has stopped after a write
            // error, which `on_written(false)` has already reported.
            let _ = sender.send(message);
        }
    }

    /// Waits, within reason, until the writer has dealt with everything
    /// queued so far. False when it did not get there in time.
    fn drain(&self) -> bool {
        let (done, wait) = mpsc::channel();
        self.send(Message::Sync(done));
        wait.recv_timeout(STUCK_WRITE_PATIENCE).is_ok()
    }
}

impl Drop for Terminal {
    fn drop(&mut self) {
        restore();
    }
}

/// Writes `bytes` at once, outside a session's frames (the terminal is
/// handed out). Skipped when a stuck write holds the terminal.
fn write_now(bytes: &str) {
    if let Some(mut state) = shared_with_patience()
        && let Some(output) = state.out.as_mut()
    {
        let _ = output.write_all(bytes.as_bytes());
    }
}

fn write_loop(receiver: &mpsc::Receiver<Message>, on_written: &dyn Fn(bool)) {
    for message in receiver {
        let (frame, report) = match message {
            Message::Frame(frame) => (frame, true),
            Message::Quiet(frame) => (frame, false),
            Message::Sync(done) => {
                let _ = done.send(());
                continue;
            }
            Message::Title(title) => {
                let mut state = shared();
                // As for a frame: after a restore the terminal is not ours.
                // A failed write is left to the next frame to report.
                if state.active.is_some()
                    && !RESTORING.load(Ordering::SeqCst)
                    && let Some(output) = state.out.as_mut()
                {
                    let _ = output.write_all(title.as_bytes());
                }
                state.title = Some(title);
                continue;
            }
        };
        let written = {
            let mut state = shared();
            // After a restore the terminal is not ours: writing a frame now
            // would climb into whatever was printed since.
            if state.active.is_none() || RESTORING.load(Ordering::SeqCst) {
                Ok(())
            } else {
                let result = match state.out.as_mut() {
                    Some(output) => output.write_all(&frame.bytes),
                    None => Ok(()),
                };
                if result.is_ok() {
                    state.cursor_row = frame.cursor_row;
                }
                result
            }
        };
        if report {
            on_written(written.is_ok());
        }
        if written.is_err() {
            break;
        }
    }
}

/// Something the terminal sent.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Input {
    /// A key press, or a bracketed paste delivered whole.
    Key(Key),
    Resize(Size),
}

/// The most inputs one batch takes, so a paste typed out as thousands of
/// keys still lets the session paint and hear signals between batches.
const BATCH_MAX: usize = 1024;

/// The longest one batch reads. Its keys are handled as of one moment, so it
/// has to be shorter than what tells a paste from typing: the Windows
/// console takes tens of microseconds a key, and a thousand of them would
/// pass for the silence that ends a paste.
const BATCH_TIME: Duration = KEY_GAP.checked_div(2).expect("not by zero");

/// The terminal's input events. Dropping it stops reading, which is what the
/// handoff to an external program needs: nothing may steal that program's
/// keystrokes. It idles without periodic wakeups. `S` is the input
/// library's event stream, or a scripted one in tests.
#[derive(Debug)]
pub struct InputStream<S = EventStream> {
    events: S,
    /// Whether the terminal was closed: [`stdin_is_closed`], but in tests.
    closed: fn() -> bool,
    /// The end was met behind a batch, to be said by the next call.
    ended: bool,
    alt_codes: AltCodes,
}

/// Finds the characters the Windows console types as Alt codes. It does so
/// for a pasted symbol that no key of the user's layout makes (a dash, a
/// curly quote, an arrow), as for one entered on the number pad: the
/// character comes with the release of Alt, which the input library reports
/// as the release of that character's key.
///
/// What tells it from a key let go is that no key is down. A key pressed
/// elsewhere and let go here looks the same (a terminal keeps the press of
/// its own shortcuts), so only characters beyond ASCII are taken.
#[derive(Debug, Default)]
struct AltCodes {
    /// The characters whose keys are down.
    down: Vec<char>,
}

impl AltCodes {
    /// `event`, or the press it stands for.
    fn read(&mut self, event: Event) -> Event {
        let Event::Key(key) = &event else {
            return event;
        };
        let BackendKey::Char(c) = key.code else {
            return event;
        };
        if key.kind != KeyEventKind::Release {
            // One beyond 16 bits is put together from two halves and has no
            // release of its own.
            if c.len_utf16() == 1 && !self.down.contains(&c) {
                self.down.push(c);
            }
            return event;
        }
        if let Some(index) = self.down.iter().position(|down| *down == c) {
            self.down.swap_remove(index);
        } else if !self.down.is_empty() {
            // Another character than it was pressed as: Shift went first.
            self.down.clear();
        } else if !c.is_ascii() && !key.modifiers.contains(KeyModifiers::CONTROL) {
            return Event::Key(KeyEvent::new(key.code, KeyModifiers::NONE));
        }
        event
    }
}

impl InputStream {
    #[must_use]
    pub fn new() -> Self {
        Self {
            events: EventStream::default(),
            closed: stdin_is_closed,
            ended: false,
            alt_codes: AltCodes::default(),
        }
    }
}

impl Default for InputStream {
    fn default() -> Self {
        Self::new()
    }
}

/// Whether standard input is a terminal that was closed.
fn stdin_is_closed() -> bool {
    #[cfg(unix)]
    return is_closed(io::stdin());
    #[cfg(not(unix))]
    return false;
}

/// Whether `input` is a terminal that was closed. On Linux its settings
/// cannot be read any more; of anything but a terminal they never can
/// (`NOTTY`, and on macOS `NODEV` for `/dev/null`). macOS goes on answering
/// with them, and says it was hung up only when polled.
#[cfg(unix)]
fn is_closed(input: impl std::os::fd::AsFd) -> bool {
    use rustix::event::{PollFd, PollFlags, Timespec, poll};
    use rustix::io::Errno;
    match rustix::termios::tcgetattr(&input) {
        Err(error) => !matches!(error, Errno::NOTTY | Errno::NODEV),
        Ok(_) => {
            let mut polled = [PollFd::new(&input, PollFlags::IN)];
            poll(&mut polled, Some(&Timespec::default())).is_ok()
                && polled[0].revents().contains(PollFlags::HUP)
        }
    }
}

impl<S: Stream<Item = io::Result<Event>> + Unpin> InputStream<S> {
    /// The next input, or `None` when the terminal is gone.
    pub async fn next(&mut self) -> Option<Input> {
        if self.ended {
            return None;
        }
        loop {
            let event = poll_fn(|context| self.poll_event(context)).await;
            match event {
                Some(Ok(event)) => {
                    if let Some(input) = self.input(event) {
                        return Some(input);
                    }
                }
                Some(Err(_)) | None => return None,
            }
        }
    }

    fn input(&mut self, event: Event) -> Option<Input> {
        let event = match Platform::CURRENT {
            Platform::Windows => self.alt_codes.read(event),
            Platform::Unix | Platform::Mac => event,
        };
        convert(Platform::CURRENT, event)
    }

    /// The library's next event. A closed terminal is the end, and the
    /// library is not asked: it would read that terminal again and again
    /// inside this one call. What is left is a terminal closed between the
    /// two calls below (5 of 4,000 closed right behind a key, where it was
    /// half of them): the caller's thread never comes back from that, so a
    /// signal has to be heard on another one.
    fn poll_event(&mut self, context: &mut Context<'_>) -> Poll<Option<io::Result<Event>>> {
        if (self.closed)() {
            return Poll::Ready(None);
        }
        Pin::new(&mut self.events).poll_next(context)
    }

    /// The next input and every one already waiting behind it, in order,
    /// so the session handles keys that arrived together at one moment: a
    /// paste the terminal types out as keys is told apart by its speed,
    /// which handling each key at its own moment would blur. Empty when the
    /// terminal is gone.
    pub async fn next_batch(&mut self) -> Vec<Input> {
        let Some(first) = self.next().await else {
            return Vec::new();
        };
        let mut batch = vec![first];
        let until = Instant::now() + BATCH_TIME;
        // The task's own waker: the input library wakes the waker of the
        // poll that found nothing, once, when input next arrives.
        poll_fn(|context| {
            while batch.len() < BATCH_MAX && Instant::now() < until {
                match self.poll_event(context) {
                    Poll::Ready(Some(Ok(event))) => batch.extend(self.input(event)),
                    Poll::Ready(Some(Err(_)) | None) => {
                        // Said by the next call, after this batch is handled.
                        self.ended = true;
                        break;
                    }
                    Poll::Pending => break,
                }
            }
            Poll::Ready(())
        })
        .await;
        batch
    }
}

fn convert(platform: Platform, event: Event) -> Option<Input> {
    match event {
        Event::Key(key) => {
            // Key releases are reported on Windows and under the enhanced
            // keyboard protocol; only presses and repeats are input.
            if key.kind == KeyEventKind::Release {
                return None;
            }
            let code = match key.code {
                BackendKey::Char(c) => KeyCode::Char(c),
                BackendKey::Enter => KeyCode::Enter,
                BackendKey::Esc => KeyCode::Escape,
                BackendKey::Backspace => KeyCode::Backspace,
                BackendKey::Delete => KeyCode::Delete,
                BackendKey::Tab => KeyCode::Tab,
                BackendKey::BackTab => KeyCode::BackTab,
                BackendKey::Left => KeyCode::Left,
                BackendKey::Right => KeyCode::Right,
                BackendKey::Up => KeyCode::Up,
                BackendKey::Down => KeyCode::Down,
                BackendKey::Home => KeyCode::Home,
                BackendKey::End => KeyCode::End,
                BackendKey::PageUp => KeyCode::PageUp,
                BackendKey::PageDown => KeyCode::PageDown,
                BackendKey::F(number) => KeyCode::Function(number),
                _ => return None,
            };
            // The Windows console reports the character Shift made (`<`),
            // a kitty key report the key as it is without it (`,`, or `<` on
            // the layouts where Shift makes that a `>`), so only there does
            // the Shift still say something. Letters keep it: both name them
            // the same way (written blind, D140).
            let made = platform == Platform::Windows
                && matches!(code, KeyCode::Char(c) if !c.is_alphabetic());
            let mods = Modifiers {
                shift: key.modifiers.contains(KeyModifiers::SHIFT) && !made,
                ctrl: key.modifiers.contains(KeyModifiers::CONTROL),
                alt: key.modifiers.contains(KeyModifiers::ALT),
            };
            Some(Input::Key(Key::new(code, mods)))
        }
        Event::Paste(text) => Some(Input::Key(Key::Paste(text))),
        Event::Resize(columns, rows) => Some(Input::Resize(Size {
            columns: columns.max(1),
            rows: rows.max(2),
        })),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use std::collections::VecDeque;
    use std::future::Future;
    use std::task::Waker;

    use super::*;

    /// Events as a terminal delivers them: the items in order (`None` is
    /// the end), then none, ever.
    struct Scripted(VecDeque<Option<io::Result<Event>>>);

    impl Stream for Scripted {
        type Item = io::Result<Event>;

        fn poll_next(mut self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<Option<Self::Item>> {
            self.0.pop_front().map_or(Poll::Pending, Poll::Ready)
        }
    }

    fn stream(items: Vec<Option<io::Result<Event>>>) -> InputStream<Scripted> {
        InputStream {
            events: Scripted(items.into()),
            closed: || false,
            ended: false,
            alt_codes: AltCodes::default(),
        }
    }

    fn key(c: char) -> Option<io::Result<Event>> {
        Some(Ok(Event::Key(KeyEvent::new(
            BackendKey::Char(c),
            KeyModifiers::NONE,
        ))))
    }

    fn typed(c: char) -> Input {
        Input::Key(Key::char(c))
    }

    /// What one call answers without waiting: `None` while it would wait.
    fn at_once<F: Future>(future: F) -> Option<F::Output> {
        let mut future = std::pin::pin!(future);
        match future
            .as_mut()
            .poll(&mut Context::from_waker(Waker::noop()))
        {
            Poll::Ready(output) => Some(output),
            Poll::Pending => None,
        }
    }

    #[test]
    fn a_character_from_the_windows_console_has_its_shift_in_it_already() {
        let pressed = |platform, character, modifiers| {
            convert(
                platform,
                Event::Key(KeyEvent::new(BackendKey::Char(character), modifiers)),
            )
        };
        let given = |character, mods| Some(Input::Key(Key::new(KeyCode::Char(character), mods)));
        let shift_alt = KeyModifiers::SHIFT | KeyModifiers::ALT;
        assert_eq!(
            pressed(Platform::Windows, '<', shift_alt),
            given('<', Modifiers::ALT),
            "Shift made the `<`; it says nothing more about the key"
        );
        assert_eq!(
            pressed(Platform::Windows, 'Z', KeyModifiers::SHIFT),
            given('Z', Modifiers::SHIFT),
            "a letter keeps it: Ctrl+Shift+Z is redo"
        );
        for platform in [Platform::Unix, Platform::Mac] {
            assert_eq!(
                pressed(platform, '<', shift_alt),
                given('<', Modifiers::SHIFT | Modifiers::ALT),
                "a kitty key report names the key without its Shift"
            );
        }
    }

    #[test]
    fn a_batch_takes_what_waits_and_stops_where_nothing_does() {
        let mut inputs = stream(vec![key('a'), key('b')]);
        assert_eq!(
            at_once(inputs.next_batch()),
            Some(vec![typed('a'), typed('b')])
        );
        assert_eq!(at_once(inputs.next_batch()), None, "waits for more");
    }

    /// A terminal that always has another key, each slow to read.
    struct Slow;

    impl Stream for Slow {
        type Item = io::Result<Event>;

        fn poll_next(self: Pin<&mut Self>, _: &mut Context<'_>) -> Poll<Option<Self::Item>> {
            std::thread::sleep(Duration::from_millis(1));
            Poll::Ready(key('a'))
        }
    }

    #[test]
    fn a_batch_of_keys_slow_to_read_ends_before_it_would_look_like_a_pause() {
        let mut inputs = InputStream {
            events: Slow,
            closed: || false,
            ended: false,
            alt_codes: AltCodes::default(),
        };
        let batch = at_once(inputs.next_batch()).expect("keys were waiting");
        // Each takes a millisecond or more.
        assert!(batch.len() <= 1 + BATCH_TIME.as_millis() as usize);
        assert!(!batch.is_empty());
    }

    /// What `events` type, each a character, whether its key goes down, and
    /// what is held with it.
    fn typed_on_windows(events: &[(char, bool, KeyModifiers)]) -> String {
        let mut codes = AltCodes::default();
        let events = events.iter().map(|&(c, down, modifiers)| {
            let kind = if down {
                KeyEventKind::Press
            } else {
                KeyEventKind::Release
            };
            Event::Key(KeyEvent::new_with_kind(
                BackendKey::Char(c),
                modifiers,
                kind,
            ))
        });
        events
            .filter_map(|event| convert(Platform::Windows, codes.read(event)))
            .map(|input| match input {
                Input::Key(Key::Press {
                    code: KeyCode::Char(c),
                    mods,
                }) if mods == Modifiers::NONE => c,
                other => panic!("no plain character: {other:?}"),
            })
            .collect()
    }

    #[test]
    fn a_character_that_comes_with_the_release_of_alt_is_typed() {
        const NONE: KeyModifiers = KeyModifiers::NONE;
        let (down, up) = (true, false);
        // A paste of `a–“b`: neither symbol is on the layout.
        let paste = [
            ('a', down, NONE),
            ('a', up, NONE),
            ('–', up, NONE),
            ('“', up, KeyModifiers::ALT),
            ('b', down, NONE),
            ('b', up, NONE),
        ];
        assert_eq!(typed_on_windows(&paste), "a–“b");
        // One of two halves leaves no key down behind it.
        assert_eq!(
            typed_on_windows(&[('🦀', down, NONE), ('–', up, NONE)]),
            "🦀–"
        );
    }

    #[test]
    fn a_key_let_go_types_nothing_whatever_it_is_let_go_as() {
        const NONE: KeyModifiers = KeyModifiers::NONE;
        let (down, up) = (true, false);
        assert_eq!(typed_on_windows(&[('é', down, NONE), ('é', up, NONE)]), "é");
        // A French keyboard: Shift makes the `2`, and was let go first.
        assert_eq!(typed_on_windows(&[('2', down, NONE), ('é', up, NONE)]), "2");
        // The terminal kept the press of its own shortcut (Ctrl+V).
        assert_eq!(typed_on_windows(&[('v', up, NONE)]), "");
        assert_eq!(typed_on_windows(&[('é', up, KeyModifiers::CONTROL)]), "");
    }

    #[test]
    fn an_end_or_an_error_behind_a_batch_ends_the_input_after_it() {
        let error = Some(Err(io::Error::other("the terminal went away")));
        // Whatever the stream would give after an error is never read.
        let mut inputs = stream(vec![key('a'), key('b'), error, key('c')]);
        assert_eq!(
            at_once(inputs.next_batch()),
            Some(vec![typed('a'), typed('b')])
        );
        assert_eq!(at_once(inputs.next_batch()), Some(Vec::new()), "the end");
        assert_eq!(at_once(inputs.next_batch()), Some(Vec::new()));
        // A stream that ended is not asked again.
        let mut inputs = stream(vec![key('a'), None]);
        assert_eq!(at_once(inputs.next_batch()), Some(vec![typed('a')]));
        assert_eq!(at_once(inputs.next_batch()), Some(Vec::new()), "the end");
    }

    #[test]
    fn a_closed_terminal_is_the_end_and_the_library_is_not_asked() {
        // It would never come back from such a read.
        let mut inputs = stream(vec![key('a')]);
        inputs.closed = || true;
        assert_eq!(at_once(inputs.next_batch()), Some(Vec::new()));
        assert_eq!(at_once(inputs.next()), Some(None));
        assert_eq!(inputs.events.0.len(), 1);
        // Closed behind a key that arrived: that key is still handed over.
        static ASKED: AtomicBool = AtomicBool::new(false);
        let mut inputs = stream(vec![key('a'), key('b')]);
        inputs.closed = || ASKED.swap(true, Ordering::Relaxed);
        assert_eq!(at_once(inputs.next_batch()), Some(vec![typed('a')]));
        assert_eq!(at_once(inputs.next_batch()), Some(Vec::new()), "the end");
        assert_eq!(inputs.events.0.len(), 1);
    }

    #[cfg(unix)]
    #[test]
    fn a_terminal_is_closed_once_its_other_end_is_gone() {
        let (end, open) = nym_testkit::pty::open_terminal();
        assert!(!is_closed(&end));
        drop(open);
        assert!(is_closed(&end));
        let file = File::open("/dev/null").expect("open it");
        assert!(!is_closed(file), "no terminal, so none that was closed");
        let (pipe, writer) = io::pipe().expect("a pipe");
        drop(writer);
        assert!(!is_closed(pipe), "a pipe that ended is no closed terminal");
    }
}
