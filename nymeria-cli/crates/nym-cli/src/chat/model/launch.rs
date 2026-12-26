//! Up to the first connection: what the launch says meanwhile, in notes above
//! the welcome panel, and what becomes of the session once the backend is
//! there or cannot be had.

use std::time::Duration;

use nym_core::state::{CommandLevel, Session};
use nym_core::steering::Steering;
use nym_core::text::{one_line, sentence};
use nym_protocol::{Identity, Overview, shown_address};

use super::{Arrival, Chat, Effect, Opened, Phase};
use crate::config::Origin;
use crate::nearby;

/// What a finished connection brings.
#[derive(Clone, Debug)]
pub struct Connected {
    pub identity: Identity,
    pub latency_ms: u64,
    pub warnings: Vec<String>,
    /// As `GET /health` reported it; empty when it did not.
    pub backend_version: String,
    pub origin: Origin,
    pub opened: Option<Opened>,
    /// The account's overview, read when no thread was opened (`Err`: why
    /// it could not be); `None` also from a backend too old to have it.
    pub account: Option<Result<Overview, String>>,
}

/// Something printed above the welcome panel and outside the transcript,
/// which the thread's history replaces at the connection.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Note {
    /// A line of this client's own.
    Said(String),
    /// What a command answered before the connection, drawn as a command's
    /// output (a table, a card), without its line.
    Answer { output: String, level: CommandLevel },
}

impl Chat {
    /// Notes not yet printed, marked as taken.
    pub fn take_notes(&mut self) -> Vec<Note> {
        let fresh = self.notes[self.notes_taken..].to_vec();
        self.notes_taken = self.notes.len();
        fresh
    }

    /// Every note, for a replay.
    pub fn notes(&self) -> &[Note] {
        &self.notes
    }

    /// The loader reports. `failing`: the backend answered, with a failure.
    /// Both say whether anything changed: a loader that repeats itself
    /// every retry is not a reason to repaint, nor to say again what was
    /// said, whatever else was said since.
    pub fn waiting(&mut self, reason: &str, failing: bool) -> bool {
        let phase = std::mem::replace(&mut self.phase, Phase::Waiting);
        self.failing = failing;
        let news = self.awaited.as_deref() != Some(reason);
        if news {
            self.awaited = Some(reason.to_owned());
            self.add_note(format!(
                "{} Trying again; you can type meanwhile.",
                sentence(reason)
            ));
        }
        news || phase != Phase::Waiting
    }

    /// The first connection is at this address: the launch's, or a saved
    /// login's own spelling of it.
    pub fn set_address(&mut self, api_url: &str) {
        self.api_url = shown(api_url);
    }

    /// A backend answers at another address on this machine.
    pub fn nearby(&mut self, address: &str) {
        self.add_note(nearby::hint(address));
    }

    /// `None` when nothing changed.
    pub fn stuck(&mut self, reason: &str, failing: bool, now: Duration) -> Option<Vec<Effect>> {
        let phase = std::mem::replace(&mut self.phase, Phase::Stuck);
        self.failing = failing;
        let noted = self.add_note(reason.to_owned());
        // What waited cannot be sent in this session: back where it can be
        // read and copied.
        let returned = self.steering.count() > 0;
        let effects = self.steer(now, Steering::recall_asked);
        let commands = self.recall_commands() > 0;
        (noted || returned || commands || phase != Phase::Stuck).then_some(effects)
    }

    /// Connected, and the thread (if one was asked for) is loaded. Messages
    /// typed meanwhile go out now, in order.
    pub fn connected(&mut self, connected: Connected, now: Duration) -> Vec<Effect> {
        self.phase = Phase::Ready;
        self.failing = false;
        self.origin = connected.origin;
        for warning in connected.warnings {
            self.add_note(warning);
        }
        self.catalog_connected(&connected.identity.id, &connected.backend_version);
        self.backend_version = connected.backend_version;
        self.identity = Some(connected.identity);
        self.latency_ms = Some(connected.latency_ms);
        self.poll_later(now);
        self.account = connected.account;
        let mut effects = self.fetch_catalog();
        match connected.opened {
            Some(opened) => effects.extend(self.opened_at_launch(opened, now)),
            None => effects.extend(self.release(now)),
        }
        effects.extend(self.next_command());
        effects
    }

    /// The thread the launch asked for is the session's: its history is
    /// drawn as the watcher says, and what was typed while it loaded goes
    /// there (into the turn running on it, if one is drawn).
    pub(super) fn opened_at_launch(&mut self, opened: Opened, now: Duration) -> Vec<Effect> {
        let thread_id = opened.thread.id.clone();
        self.thread = Some(opened.thread);
        self.overview = Some(opened.overview);
        self.session = Session::new(Some(thread_id.clone()));
        let mut effects = self.open_thread(
            &thread_id,
            opened.history,
            opened.status,
            Arrival::Launch,
            now,
        );
        effects.extend(self.release(now));
        effects
    }

    /// Whether the note was new.
    pub(super) fn add_note(&mut self, text: String) -> bool {
        self.push_note(Note::Said(text))
    }

    /// Whether the note was new: the same thing twice in a row is said once.
    pub(super) fn push_note(&mut self, note: Note) -> bool {
        let new = self.notes.last() != Some(&note);
        if new {
            self.notes.push(note);
        }
        new
    }

    /// Forgets the notes printed so far (`clear`).
    pub fn forget_notes(&mut self) {
        self.awaited = None;
        self.notes.clear();
        self.notes_taken = 0;
    }
}

/// A backend's address as the session shows it ([`shown_address`]), on one
/// line.
pub(super) fn shown(api_url: &str) -> String {
    one_line(&shown_address(api_url))
}
