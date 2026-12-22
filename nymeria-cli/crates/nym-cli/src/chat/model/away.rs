//! While the editor or a pager has the terminal the session goes on, and
//! nobody sees it. What comes back to the composer while the editor has the
//! draft waits for the editor's text and then joins it below, so neither
//! replaces the other; what the status bar said is said again, one notice
//! after another, once the terminal is back. No prompt's form opens
//! meanwhile (`model/prompts.rs`).

use std::collections::VecDeque;
use std::time::Duration;

use nym_render::status::StatusNotice;

use super::Chat;
use super::bar::{NOTICE_TTL, TimedNotice};

/// How many notices are kept to be said again: the newest, so that a long
/// absence is not followed by minutes of old news.
const KEPT: usize = 5;

/// The terminal is handed to a program, or is about to be.
#[derive(Clone, Debug, Default)]
pub(super) struct Away {
    /// The program is the editor: it has the chat draft.
    editing: bool,
    /// Texts handed back meanwhile, for below the editor's.
    returned: Vec<String>,
    said: VecDeque<StatusNotice>,
}

impl Away {
    /// A notice nobody can see now.
    pub(super) fn say(&mut self, notice: StatusNotice) {
        self.said.retain(|said| *said != notice);
        if self.said.len() == KEPT {
            self.said.pop_front();
        }
        self.said.push_back(notice);
    }

    /// A notice that is no longer true.
    pub(super) fn unsay(&mut self, text: &str) {
        self.said.retain(|said| said.text != text);
    }
}

impl Chat {
    /// The terminal goes to a pager once the screen is idle.
    pub(super) fn handing_off(&mut self) {
        self.away = Some(Away::default());
    }

    /// The terminal goes to the editor, with the chat draft.
    pub(super) fn handing_draft_off(&mut self) {
        self.away = Some(Away {
            editing: true,
            ..Away::default()
        });
    }

    /// `texts` wait for the editor's text while it has the draft: whether
    /// they do.
    pub(super) fn waits_for_the_editor(&mut self, texts: &[String]) -> bool {
        match &mut self.away {
            Some(away) if away.editing => {
                away.returned.extend_from_slice(texts);
                true
            }
            _ => false,
        }
    }

    /// The terminal is back: what was handed back meanwhile joins the chat
    /// draft, what was said is said, and a prompt that waited opens, its
    /// Enter guard counted from now. `failed`: why the program did not run,
    /// said first.
    pub(super) fn handed_back(&mut self, failed: Option<String>, now: Duration) {
        let away = self.away.take().unwrap_or_default();
        self.hand_back(&away.returned);
        self.unseen = away.said;
        if self
            .notice
            .as_ref()
            .is_some_and(|timed| timed.until.is_some())
        {
            // Said while nobody saw it: it is among those said now.
            self.notice = None;
        }
        if let Some(reason) = failed {
            self.warn(&reason, now);
        }
        self.say_unseen(now);
        self.open_waiting_prompt(now);
    }

    /// The next notice said while nobody saw it, once no other shows.
    pub(super) fn say_unseen(&mut self, now: Duration) {
        if self.notice.is_none()
            && let Some(notice) = self.unseen.pop_front()
        {
            self.notice = Some(TimedNotice {
                notice,
                until: Some(now + NOTICE_TTL),
            });
        }
    }
}
