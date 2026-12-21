//! Prompts a turn waits on, answered from a form (plan-m5 decision 9,
//! behaviors P1 to P8): a hook holding a tool call for approval, and a
//! model swap waiting for consent (`nym_core::prompt` builds the form and
//! words the lines).
//!
//! - One form at a time: a prompt for the open thread waits while any other
//!   form or panel is up (a status notice says so), and opens when the
//!   screen is free. One on another thread is a status notice, never a
//!   form.
//! - Enter does nothing for [`ENTER_GUARD`] after the form opens (on the
//!   session's clock), so a line being typed cannot answer it by accident.
//! - The answer goes over REST, off the loop; the form closes at once and
//!   the draft comes back. Escape leaves the prompt pending.
//! - One outcome line per record: from the resolve call or the feed's
//!   `*_resolved` event, whichever is first. A call that failed says why,
//!   and the event can still tell the outcome later.
//! - Prompts already waiting are read when a thread is opened and when the
//!   feed comes back: the feed has no replay.

use std::collections::{HashSet, VecDeque};
use std::time::Duration;

use nym_core::event::Parsed;
use nym_core::form::Submit;
use nym_core::prompt::{Answer, Prompt, Resolved, Sent};

use super::panels::Local;
use super::{Chat, Effect, WatchEffect};

/// How long a prompt's form ignores Enter after it opens.
pub(super) const ENTER_GUARD: Duration = Duration::from_millis(750);

/// The prompts this session knows of, by record id.
#[derive(Clone, Debug, Default)]
pub(super) struct Prompts {
    /// For the open thread, waiting for the screen, oldest first.
    waiting: VecDeque<Prompt>,
    /// Left pending with Escape, or after a resolve call that failed: not
    /// opened again this session.
    left: HashSet<String>,
    /// Answered from here: the line of its end names no one.
    answered: HashSet<String>,
    /// Its outcome line was printed.
    said: HashSet<String>,
    /// Waiting on another thread, and said so.
    told: HashSet<String>,
}

impl Prompts {
    /// Another thread is open: what waited for the one left goes.
    pub(super) fn left_thread(&mut self, thread_id: &str) {
        self.waiting
            .retain(|prompt| prompt.thread_id() == thread_id);
    }
}

impl Chat {
    /// A prompt or a prompt's end on the feed, for any thread: `false` for
    /// any other event.
    pub(super) fn prompt_event(&mut self, parsed: &Parsed, now: Duration) -> bool {
        if let Some(prompt) = Prompt::from_event(&parsed.event) {
            self.prompt_arrived(prompt, now);
            return true;
        }
        if let Some(resolved) = Resolved::from_event(&parsed.event) {
            self.prompt_resolved(resolved, parsed.thread_id.as_deref());
            return true;
        }
        false
    }

    /// A prompt waiting for this user, from the feed or the lists.
    pub(super) fn prompt_arrived(&mut self, prompt: Prompt, now: Duration) {
        let record = prompt.record_id().to_owned();
        let here = self
            .thread
            .as_ref()
            .is_some_and(|thread| thread.id == prompt.thread_id());
        if !here {
            if self.prompts.told.insert(record) {
                self.say(&prompt.elsewhere(), now);
            }
            return;
        }
        let known = self.prompts.left.contains(&record)
            || self.prompts.answered.contains(&record)
            || self.prompts.said.contains(&record)
            || self.prompt_open() == Some(record.as_str())
            || self
                .prompts
                .waiting
                .iter()
                .any(|waiting| waiting.record_id() == record);
        if known {
            return;
        }
        if !self.screen_free() {
            self.say(
                &format!("{}. It opens when this closes.", prompt.arrival()),
                now,
            );
        }
        self.prompts.waiting.push_back(prompt);
    }

    /// The record of the prompt whose form is open.
    fn prompt_open(&self) -> Option<&str> {
        match self.form.as_ref().and_then(|open| open.local.as_ref()) {
            Some(Local::Prompt { prompt, .. }) => Some(prompt.record_id()),
            _ => None,
        }
    }

    /// Nothing else is in the way of a form: no form, no panel, no menu,
    /// no search, not leaving.
    fn screen_free(&mut self) -> bool {
        self.form.is_none()
            && self.quitting.is_none()
            && self.composer.completion_menu().is_none()
            && self.composer.search_status().is_none()
            && !self.panel_open()
    }

    /// Opens the oldest prompt waiting, when the screen is free.
    pub(super) fn open_waiting_prompt(&mut self, now: Duration) {
        if self.prompts.waiting.is_empty() || !self.screen_free() {
            return;
        }
        let Some(prompt) = self.prompts.waiting.pop_front() else {
            return;
        };
        self.note_in_transcript(&prompt.arrival());
        let form = prompt.form();
        self.open_form_asking(
            form,
            Some(Local::Prompt {
                prompt,
                opened: now,
            }),
        );
    }

    /// A form replaced the prompt's (a command's result, the question
    /// about leaving): the prompt waits again, first in line.
    pub(super) fn prompt_put_back(&mut self, prompt: Prompt) {
        self.prompts.waiting.push_front(prompt);
    }

    /// The terminal was away (an editor, a pager): the prompt's form counts
    /// its guard from now, as if it had just opened.
    pub(super) fn prompt_guard_from(&mut self, now: Duration) {
        if let Some(Local::Prompt { opened, .. }) =
            self.form.as_mut().and_then(|open| open.local.as_mut())
        {
            *opened = now;
        }
    }

    /// Enter on a prompt's form: the row under the cursor is the answer,
    /// sent off the loop; the form closes and the draft comes back. Within
    /// the guard nothing happens.
    pub(super) fn answer_prompt(&mut self, now: Duration) -> Vec<Effect> {
        let Some(open) = &mut self.form else {
            return Vec::new();
        };
        let Some(Local::Prompt { prompt, opened }) = &open.local else {
            return Vec::new();
        };
        if now < *opened + ENTER_GUARD {
            return Vec::new();
        }
        let prompt = prompt.clone();
        let row = match open.form.submit(self.composer.text()) {
            Submit::Send(line) => line.strip_prefix("/answer ").map(str::to_owned),
            Submit::Close | Submit::Busy => None,
        };
        let Some(answer) = row.and_then(|row| prompt.answer(&row)) else {
            return Vec::new();
        };
        self.close_form();
        self.prompts.answered.insert(prompt.record_id().to_owned());
        let effects = vec![Effect::Watch(WatchEffect::Answer { prompt, answer })];
        self.open_waiting_prompt(now);
        effects
    }

    /// Escape on a prompt's form: it stays pending on the server, to be
    /// answered with the commands named, and is not opened again here.
    pub(super) fn prompt_left(&mut self, prompt: &Prompt, now: Duration) {
        self.prompts.left.insert(prompt.record_id().to_owned());
        let command = match prompt {
            Prompt::Hook(_) => "/hooks approvals",
            Prompt::Swap(_) => "/fallback approvals",
        };
        self.say(&format!("Left pending: answer it with {command}."), now);
    }

    /// How the resolve call came out: its line, unless the outcome was
    /// said already. A call that failed says why; the prompt is still
    /// pending, and its end can still be told.
    pub(super) fn prompt_answered(&mut self, prompt: &Prompt, answer: Answer, sent: &Sent) {
        let record = prompt.record_id();
        if let Sent::Failed(_) = sent {
            self.prompts.answered.remove(record);
            self.prompts.left.insert(record.to_owned());
            self.note_in_transcript(&prompt.sent(answer, sent));
            return;
        }
        if self.prompts.said.insert(record.to_owned()) {
            self.note_in_transcript(&prompt.sent(answer, sent));
        }
    }

    /// A prompt ended, on any surface: its form closes and the draft comes
    /// back, and the line says how it ended, once. Another thread's end is
    /// not this screen's.
    fn prompt_resolved(&mut self, mut resolved: Resolved, thread_id: Option<&str>) {
        let record = resolved.record_id.clone();
        if self.prompt_open() == Some(record.as_str()) {
            self.close_form();
        }
        self.prompts
            .waiting
            .retain(|waiting| waiting.record_id() != record);
        let mine = self.prompts.answered.contains(&record);
        let here = thread_id.is_some_and(|thread_id| {
            self.thread
                .as_ref()
                .is_some_and(|thread| thread.id == thread_id)
        });
        if !(here || mine) || !self.prompts.said.insert(record) {
            return;
        }
        if mine {
            resolved.resolved_by.clear();
        }
        self.note_in_transcript(&resolved.line());
    }
}
