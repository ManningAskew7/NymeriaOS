//! The signals that ask the process to end, as one awaitable source. Every
//! mode installs them before it does anything a signal should interrupt
//! cleanly: once the terminal is in raw mode, or once a message is on its
//! way, the default action (die where you stand) is the wrong one.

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
/// type-checked, never run, D140). Each leaves through the same restoring
/// exit path as a Unix signal, numbered as the signal it stands for.
#[cfg(windows)]
pub struct Signals {
    interrupt: tokio::signal::windows::CtrlC,
    brk: tokio::signal::windows::CtrlBreak,
    close: tokio::signal::windows::CtrlClose,
    logoff: tokio::signal::windows::CtrlLogoff,
    shutdown: tokio::signal::windows::CtrlShutdown,
}

#[cfg(windows)]
impl Signals {
    pub fn install() -> std::io::Result<Self> {
        use tokio::signal::windows::{ctrl_break, ctrl_c, ctrl_close, ctrl_logoff, ctrl_shutdown};
        Ok(Self {
            interrupt: ctrl_c()?,
            brk: ctrl_break()?,
            close: ctrl_close()?,
            logoff: ctrl_logoff()?,
            shutdown: ctrl_shutdown()?,
        })
    }

    /// Resolves with the number of the signal the event stands for. In
    /// raw mode Ctrl+C is a key; this one comes from outside, or while
    /// another program has the console. For close, logoff and shutdown the
    /// system ends the process once its handler returns, which tokio's
    /// handler delays, so the restore runs first.
    pub async fn next(&mut self) -> u8 {
        let event = tokio::select! {
            _ = self.interrupt.recv() => Console::CtrlC,
            _ = self.brk.recv() => Console::CtrlBreak,
            _ = self.close.recv() => Console::Close,
            _ = self.logoff.recv() => Console::Logoff,
            _ = self.shutdown.recv() => Console::Shutdown,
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
    Logoff,
    Shutdown,
}

#[cfg(any(windows, test))]
impl Console {
    /// Ctrl+C is the interrupt (2) and Ctrl+Break the console's quit (3),
    /// both of which a program the terminal was handed to receives too; a
    /// closed window or an ended logon is a hangup (1); shutdown asks to
    /// terminate (15).
    const fn number(self) -> u8 {
        match self {
            Self::CtrlC => 2,
            Self::CtrlBreak => 3,
            Self::Close | Self::Logoff => 1,
            Self::Shutdown => 15,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn console_events_exit_as_the_signals_they_stand_for() {
        let numbers = [
            Console::CtrlC,
            Console::CtrlBreak,
            Console::Close,
            Console::Logoff,
            Console::Shutdown,
        ]
        .map(Console::number);
        assert_eq!(numbers, [2, 3, 1, 1, 15]);
    }
}
