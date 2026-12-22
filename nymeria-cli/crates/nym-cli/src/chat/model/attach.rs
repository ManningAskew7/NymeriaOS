//! A message's `@file` attachments in the session (behaviors A1 to A7,
//! D120, D123) and the `@path` menu (A6, D28).
//!
//! On Enter, a line that may name files is not taken yet: the loop asks the
//! disk ([`Effect::Check`]) which tokens name files and whether each may be
//! sent. A problem keeps the draft and says the first one in the Python
//! client's words; otherwise the submit is taken and the machine gets the
//! message with its paths. Commands wait meanwhile, and Escape (with no
//! turn to stop) lets the check go: its answer, if one comes, is dropped. The files are read when its turn starts
//! (`turn_io`), never here, so the session holds paths and never bytes. A
//! message with files never goes into a running turn (the backend's queue
//! cannot carry them): it waits and starts a turn of its own.
//!
//! Tab on an `@path` token asks the loop for what it may name
//! ([`Effect::ListPaths`]); an answer for a token that changed meanwhile is
//! dropped, so typing never waits on the disk.

use std::path::{Path, PathBuf};
use std::time::Duration;

use nym_core::state::Attachment;
use nym_core::steering::Message;
use nym_render::slash_panel::{SlashPanelView, SlashRow};

use super::rewind::Retry;
use super::{Chat, Effect};
pub use crate::attach_io::{Check, Checked};

/// What waits for the disk's answer.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum Checking {
    /// A message: its submit, as the composer gave it.
    Message(String),
    /// `/retry`, before anything is rewound: its submit and what it sends.
    Retry { text: String, retry: Retry },
}

/// A message's files while the machine holds it, and the line as typed,
/// which comes back to the composer if the message cannot be sent.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct Attached {
    pub(super) typed: String,
    pub(super) files: Vec<PathBuf>,
}

impl Chat {
    /// A submit waits for the disk: nothing is taken yet.
    pub(super) fn check(&mut self, checking: Checking, check: Check) -> Vec<Effect> {
        self.checking = Some(checking);
        self.check_ticket += 1;
        vec![Effect::Check {
            ticket: self.check_ticket,
            check,
        }]
    }

    /// Escape or Ctrl+C while the disk is asked: the check is let go, and
    /// what waited for it stays where it was (the draft in the composer,
    /// nothing rewound).
    pub(super) fn let_check_go(&mut self, now: Duration) -> Vec<Effect> {
        let said = match self.checking.take() {
            Some(Checking::Message(_)) => "Stopped checking the files: the message was not sent.",
            Some(Checking::Retry { .. }) => {
                self.local = None;
                "Stopped checking /retry's files: nothing was removed."
            }
            None => return Vec::new(),
        };
        self.say(said, now);
        self.next_command()
    }

    /// A check or a rewind is out: a message typed now would overtake it,
    /// so it stays in the composer, and the bar says why.
    pub(super) fn checking_or_rewinding(&mut self, now: Duration) -> bool {
        let what = match (&self.checking, &self.rewinding) {
            (Some(Checking::Message(_)), _) => "the last message is being checked",
            (Some(Checking::Retry { .. }), _) => "/retry is checking its files",
            (None, Some(rewinding)) => rewinding.under_way(),
            (None, None) => return false,
        };
        self.warn(&format!("Not sent yet: {what}."), now);
        true
    }

    /// The disk answered the check `ticket` (`Err`: the first problem, in
    /// the Python client's words). What waited for it goes on; the answer to
    /// a check let go changes nothing.
    pub fn checked(
        &mut self,
        ticket: u64,
        answer: Result<Checked, String>,
        now: Duration,
    ) -> Vec<Effect> {
        if ticket != self.check_ticket {
            return Vec::new();
        }
        let Some(checking) = self.checking.take() else {
            return Vec::new();
        };
        let mut effects = match (checking, answer) {
            // The draft stays, and Enter did nothing.
            (Checking::Message(_), Err(reason)) => {
                self.submit_refused = true;
                self.warn(&reason, now);
                Vec::new()
            }
            (Checking::Message(text), Ok(checked)) => self.checked_message(&text, checked, now),
            (Checking::Retry { text, retry }, answer) => {
                self.retry_checked(&text, retry, answer, now)
            }
        };
        effects.extend(self.next_command());
        effects
    }

    fn checked_message(&mut self, text: &str, checked: Checked, now: Duration) -> Vec<Effect> {
        // What may have changed while the disk was asked.
        if self.cannot_send(now) || self.switch_loading(now) {
            return Vec::new();
        }
        let line = text.trim();
        let message = if checked.files.is_empty() {
            Message::new(line)
        } else {
            Message {
                text: checked.message,
                typed: line.to_owned(),
                attachments: true,
            }
        };
        let effects = self.send_typed(text, message, checked.files, now);
        if let Some(notice) = &checked.notice {
            self.say(notice, now);
        }
        effects
    }

    /// What the `@path` asked about as `prefix` may name. Dropped when the
    /// token changed meanwhile or a form has the composer. True when the
    /// composer changed.
    pub fn paths_listed(&mut self, prefix: &str, candidates: Vec<String>) -> bool {
        self.form.is_none() && self.composer.show_completions(prefix, candidates)
    }

    /// The `@path` menu, drawn as the slash panel draws its rows.
    pub fn completion_panel(&self) -> Option<SlashPanelView> {
        let menu = self.composer.completion_menu()?;
        let rows = menu
            .candidates()
            .iter()
            .map(|candidate| SlashRow {
                command: candidate.clone(),
                description: if candidate.ends_with(['/', std::path::MAIN_SEPARATOR]) {
                    "directory"
                } else {
                    "attach file"
                }
                .to_owned(),
                ..SlashRow::default()
            })
            .collect();
        Some(SlashPanelView {
            rows,
            selected: menu.selected(),
            keys: String::new(),
        })
    }
}

/// The pill a file sent from here shows: its name and type, and the path
/// `/retry` reads it from again.
pub(super) fn pill(path: &Path) -> Attachment {
    let name = path
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default();
    let mime_type = nym_core::attach::check(None, &name, 0)
        .map(|accepted| accepted.mime_type)
        .unwrap_or_default();
    Attachment {
        name,
        mime_type,
        path: Some(path.to_path_buf()),
    }
}
