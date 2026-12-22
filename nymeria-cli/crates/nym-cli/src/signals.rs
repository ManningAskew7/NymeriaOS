//! The signals that ask the process to end, as one awaitable source. Every
//! mode installs them before it does anything a signal should interrupt
//! cleanly: once the terminal is in raw mode, or once a message is on its
//! way, the default action (die where you stand) is the wrong one.
//!
//! A session hears them through [`Guarded`], on a thread of their own: its
//! main thread may be stuck where no signal reaches it (a read of a
//! terminal that was closed, a file that never answers), and then that
//! thread ends the process.

use std::time::Duration;

use tokio::sync::{mpsc, oneshot};
use tokio::time::{Instant, sleep_until, timeout_at};

/// The signals a terminal sends to everything in the foreground: while
/// another program has the terminal they are that program's to act on.
const INTERRUPT: u8 = 2;
const QUIT: u8 = 3;

/// Whether `number` is one of the signals that go to whatever program has
/// the terminal, by a key or by the terminal itself.
pub const fn is_the_terminals(number: u8) -> bool {
    matches!(number, INTERRUPT | QUIT)
}

/// How long after a signal the session may take to end the process itself.
/// Its own way out takes a moment, and with a pager that will not end two
/// seconds.
const PATIENCE: Duration = Duration::from_secs(5);

/// A session's signals, and the word that the process ends after one: the
/// session has [`PATIENCE`] to leave by its own way out. One that is stuck
/// is ended from the thread that heard the signal, with the terminal put
/// back as well as can be and the signal's exit status. The thread sleeps
/// until a signal comes, so it costs a session at rest nothing.
pub struct Guarded {
    heard: mpsc::UnboundedReceiver<Heard>,
    /// Calls the end off for the last signal [`Self::next`] gave.
    call_off: Option<oneshot::Sender<()>>,
}

/// A signal's number, and what calls the process's end off.
type Heard = (u8, oneshot::Sender<()>);

impl Guarded {
    /// Installs the handlers and starts the thread. `clean_up` is what must
    /// not outlive the process (files, commands still running), done before
    /// it is ended from outside the session; it must not wait for anything.
    /// Not to be called on a runtime.
    pub fn install(clean_up: impl Fn() + Send + 'static) -> std::io::Result<Self> {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()?;
        let mut signals = {
            let _on = runtime.enter();
            Signals::install()?
        };
        let (forward, heard) = mpsc::unbounded_channel();
        let end = move |number| {
            if nym_term::io::handed_out() {
                // The program that has the terminal puts it back; an
                // interrupt is that program's.
                if is_the_terminals(number) {
                    return;
                }
            } else {
                nym_term::io::restore_or_give_up();
            }
            clean_up();
            std::process::exit(128 + i32::from(number));
        };
        std::thread::Builder::new()
            .name("signals".to_owned())
            .spawn(move || {
                runtime.block_on(guard(
                    async || signals.next().await,
                    &forward,
                    PATIENCE,
                    end,
                ));
            })?;
        Ok(Self {
            heard,
            call_off: None,
        })
    }

    /// Resolves with the number of the signal that arrived. From now on the
    /// process has [`PATIENCE`] to end, unless [`Self::ignored`] is called.
    pub async fn next(&mut self) -> u8 {
        let Some((number, call_off)) = self.heard.recv().await else {
            unreachable!("the signals' thread ends with the process");
        };
        self.call_off = Some(call_off);
        number
    }

    /// The last signal was not for this process: it goes on.
    pub fn ignored(&mut self) {
        if let Some(call_off) = self.call_off.take() {
            let _ = call_off.send(());
        }
    }
}

/// Hands every signal on, and calls `end` when the process still runs
/// `patience` after one that was not called off. Until then no other signal
/// is handed on: the first decides how the process ends.
async fn guard(
    mut next: impl AsyncFnMut() -> u8,
    forward: &mpsc::UnboundedSender<Heard>,
    patience: Duration,
    end: impl Fn(u8),
) {
    loop {
        let number = next().await;
        let by = Instant::now() + patience;
        let (call_off, called_off) = oneshot::channel();
        // Not taken when the session is over and the process is not: it has
        // the same time to end.
        let _ = forward.send((number, call_off));
        if let Ok(Ok(())) = timeout_at(by, called_off).await {
            continue;
        }
        sleep_until(by).await;
        end(number);
    }
}

/// The signals that ask the process to end.
#[cfg(unix)]
pub struct Signals {
    terminate: tokio::signal::unix::Signal,
    hangup: tokio::signal::unix::Signal,
    interrupt: tokio::signal::unix::Signal,
    quit: tokio::signal::unix::Signal,
}

#[cfg(unix)]
impl Signals {
    pub fn install() -> std::io::Result<Self> {
        use tokio::signal::unix::{SignalKind, signal};
        Ok(Self {
            terminate: signal(SignalKind::terminate())?,
            hangup: signal(SignalKind::hangup())?,
            interrupt: signal(SignalKind::interrupt())?,
            quit: signal(SignalKind::quit())?,
        })
    }

    /// Resolves with the number of the signal that arrived.
    pub async fn next(&mut self) -> u8 {
        tokio::select! {
            _ = self.terminate.recv() => 15,
            _ = self.hangup.recv() => 1,
            _ = self.interrupt.recv() => 2,
            _ = self.quit.recv() => 3,
        }
    }
}

/// The console events that ask the process to end (written blind:
/// type-checked, never run, D140): Ctrl+C, Ctrl+Break and closing the
/// window. Windows sends logoff and shutdown events to services only; an
/// interactive console program is ended at logoff without one. Each leaves
/// through the same restoring exit path as a Unix signal, numbered as the
/// signal it stands for.
#[cfg(windows)]
pub struct Signals {
    interrupt: tokio::signal::windows::CtrlC,
    brk: tokio::signal::windows::CtrlBreak,
    close: tokio::signal::windows::CtrlClose,
}

#[cfg(windows)]
impl Signals {
    pub fn install() -> std::io::Result<Self> {
        use tokio::signal::windows::{ctrl_break, ctrl_c, ctrl_close};
        Ok(Self {
            interrupt: ctrl_c()?,
            brk: ctrl_break()?,
            close: ctrl_close()?,
        })
    }

    /// Resolves with the number of the signal the event stands for. In
    /// raw mode Ctrl+C is a key; this one comes from outside, or while
    /// another program has the console. For a closed window the system
    /// ends the process once its handler returns, which tokio's handler
    /// delays, so the restore runs first.
    pub async fn next(&mut self) -> u8 {
        let event = tokio::select! {
            _ = self.interrupt.recv() => Console::CtrlC,
            _ = self.brk.recv() => Console::CtrlBreak,
            _ = self.close.recv() => Console::Close,
        };
        event.number()
    }
}

/// A console control event, by the Unix signal it stands for.
#[cfg(any(windows, test))]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Console {
    CtrlC,
    CtrlBreak,
    Close,
}

#[cfg(any(windows, test))]
impl Console {
    /// Ctrl+C is the interrupt (2) and Ctrl+Break the console's quit (3),
    /// both of which a program the terminal was handed to receives too; a
    /// closed window is a hangup (1).
    const fn number(self) -> u8 {
        match self {
            Self::CtrlC => 2,
            Self::CtrlBreak => 3,
            Self::Close => 1,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn console_events_exit_as_the_signals_they_stand_for() {
        let numbers = [Console::CtrlC, Console::CtrlBreak, Console::Close].map(Console::number);
        assert_eq!(numbers, [2, 3, 1]);
    }

    /// Longer than the sender of a signal needs to be heard, by far.
    const A_MOMENT: Duration = Duration::from_millis(100);

    /// Runs `body` beside [`guard`], whose signals are `numbers` and then
    /// none, with [`A_MOMENT`] of patience. `body` gets what was handed on
    /// and the numbers the process would have ended with.
    fn guarded<Body: Future<Output = ()>>(
        numbers: &[u8],
        body: impl FnOnce(mpsc::UnboundedReceiver<Heard>, mpsc::UnboundedReceiver<u8>) -> Body,
    ) {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .build()
            .expect("a runtime");
        let (forward, heard) = mpsc::unbounded_channel();
        let (end, ended) = mpsc::unbounded_channel();
        let mut numbers = numbers.iter().copied();
        let next = async || match numbers.next() {
            Some(number) => number,
            None => std::future::pending().await,
        };
        runtime.block_on(async {
            tokio::select! {
                () = guard(next, &forward, A_MOMENT, |number| end.send(number).expect("heard")) => {}
                done = tokio::time::timeout(PATIENCE, body(heard, ended)) => {
                    done.expect("what the body waits for comes");
                }
            }
        });
    }

    #[test]
    fn a_signal_the_session_does_not_act_on_ends_the_process_after_the_patience() {
        // Taken and then nothing, taken and let go of, and never taken.
        for how in ["held", "dropped", "not taken", "nobody there"] {
            guarded(&[15], async |mut heard, mut ended| {
                let started = Instant::now();
                let mut held = None;
                match how {
                    "held" => held = heard.recv().await,
                    "dropped" => drop(heard.recv().await),
                    "nobody there" => drop(heard),
                    _ => {}
                }
                assert_eq!(ended.recv().await, Some(15), "{how}");
                assert!(started.elapsed() >= A_MOMENT, "{how}: too early");
                drop(held);
            });
        }
    }

    #[test]
    fn a_signal_that_was_not_for_the_session_ends_nothing_and_the_next_one_counts() {
        guarded(&[2, 15], async |heard, mut ended| {
            let mut signals = Guarded {
                heard,
                call_off: None,
            };
            assert_eq!(signals.next().await, 2);
            signals.ignored();
            tokio::time::sleep(3 * A_MOMENT).await;
            assert_eq!(signals.next().await, 15);
            assert_eq!(ended.recv().await, Some(15), "the first ended nothing");
        });
    }
}
