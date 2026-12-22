//! Prompts a turn waits on, answered from a form (plan-m5 decision 9,
//! behaviors P1 to P8): a hook holding a tool call for approval, and a
//! model swap waiting for consent (`nym_core::prompt` builds the form and
//! words the lines).
//!
//! - Only the signed-in account's prompts: the feed carries no other, but
//!   an admin's waiting lists hold every account's.
//! - One form at a time: a prompt for the open thread waits while any other
//!   form or panel is up (a status notice says so), while the terminal is
//!   handed to the editor or a pager, and while keys are held to see
//!   whether they are a paste (D139), and opens when the screen is free.
//!   One on another thread is a status notice, never a form.
//! - Enter does nothing for [`ENTER_GUARD`] after the form opens (on the
//!   session's clock), so a line being typed cannot answer it by accident;
//!   a form that waited for the terminal opens, and counts, from its
//!   return. Nothing typed reaches the form (`panels.rs`): only the keys it
//!   names choose and answer.
//! - The answer goes over REST, off the loop; the form closes at once and
//!   the draft comes back. Escape leaves the prompt pending.
//! - One outcome line per record. The resolve call's answer says whose
//!   answer took effect: this client's names no one; when another surface
//!   (or the turn's end) got there first, the feed's `*_resolved` event
//!   says who, and one that arrives while the call is out waits for it. A
//!   call that failed says why, and the event can still tell the outcome
//!   later. A line about a prompt on another thread than the open one
//!   names its thread.
//! - Prompts already waiting are read when a thread is opened and when the
//!   feed comes back: the feed has no replay.

use std::collections::{HashMap, HashSet, VecDeque};
use std::time::Duration;

use nym_core::event::Parsed;
use nym_core::form::Submit;
use nym_core::prompt::{Answer, Prompt, Resolved, Sent, told_elsewhere};
use nym_core::text::{one_line, prefix_fitting, width};
use nym_render::status::NOTICE_MAX_CELLS;

use super::panels::Local;
use super::{Chat, Effect, WatchEffect};

/// How long a prompt's form ignores Enter after it opens.
pub(super) const ENTER_GUARD: Duration = Duration::from_millis(750);

/// The prompts this session knows of, by record id.
#[derive(Clone, Debug, Default)]
pub(super) struct Prompts {
    /// For the open thread, waiting for the screen, in the order they came
    /// (a list's in its own order: newest first, approvals before swaps).
    waiting: VecDeque<Prompt>,
    /// Its arrival note was printed: a form opened again prints none.
    noted: HashSet<String>,
    /// Left pending with Escape, or after a resolve call that failed: not
    /// opened again this session.
    left: HashSet<String>,
    /// Answered from here, the resolve call still out; with the feed's end
    /// when that came first, held until the call says whose answer took
    /// effect.
    answering: HashMap<String, Option<Resolved>>,
    /// Its outcome line was printed.
    said: HashSet<String>,
    /// Waiting on another thread, and said so.
    told: HashSet<String>,
    /// The notice that names the next question, while it may still show.
    next_said: Option<String>,
    /// The notice telling prompts on other threads, and those it tells,
    /// while it may still show: one told meanwhile joins it.
    telling: Option<(String, Vec<Prompt>)>,
}

impl Chat {
    /// A prompt or a prompt's end on the feed, for any thread: `false` for
    /// any other event. The feed carries only this account's events.
    pub(super) fn prompt_event(&mut self, parsed: &Parsed, now: Duration) -> bool {
        if let Some(prompt) = Prompt::from_event(&parsed.event) {
            self.prompt_for(prompt, now);
            return true;
        }
        if let Some(resolved) = Resolved::from_event(&parsed.event) {
            self.prompt_resolved(resolved, parsed.thread_id.as_deref());
            return true;
        }
        false
    }

    /// A prompt from the waiting lists. An admin's lists hold every
    /// account's prompts: only the signed-in account's is this session's,
    /// and an entry that names no account could be anyone's.
    pub(super) fn prompt_arrived(&mut self, prompt: Prompt, now: Duration) {
        let ours = self
            .identity
            .as_ref()
            .is_some_and(|identity| !identity.id.is_empty() && prompt.user_id() == identity.id);
        if ours {
            self.prompt_for(prompt, now);
        }
    }

    /// A prompt waiting for this account's answer.
    fn prompt_for(&mut self, prompt: Prompt, now: Duration) {
        if !self.is_open(prompt.thread_id()) {
            self.tell_elsewhere(prompt, now);
            return;
        }
        let record = prompt.record_id();
        let known = self.prompts.left.contains(record)
            || self.prompts.answering.contains_key(record)
            || self.prompts.said.contains(record)
            || self.prompt_open() == Some(record)
            || self
                .prompts
                .waiting
                .iter()
                .any(|waiting| waiting.record_id() == record);
        if known {
            return;
        }
        self.prompts.waiting.push_back(prompt);
        if !self.screen_free() {
            self.say_next_question(now);
        }
    }

    /// Says which question opens once what holds the screen is gone.
    fn say_next_question(&mut self, now: Duration) {
        let Some(next) = self.prompts.waiting.front() else {
            return;
        };
        let then = if self.prompt_open().is_some() {
            "Answer this one first."
        } else {
            "It opens when this closes."
        };
        let text = next_question(&next.asks(), then);
        self.say(&text, now);
        self.prompts.next_said = Some(text);
    }

    /// Another thread is open: what waited for the one left goes.
    pub(super) fn prompts_thread_opened(&mut self, thread_id: &str) {
        self.keep_waiting(|prompt| prompt.thread_id() == thread_id);
    }

    fn keep_waiting(&mut self, keep: impl Fn(&Prompt) -> bool) {
        if self.prompts.waiting.front().is_some_and(|next| !keep(next)) {
            self.unsay_next_question();
        }
        self.prompts.waiting.retain(keep);
    }

    /// The question named as the next one is on screen, or is not the next
    /// one any more: the notice that named it goes, also one that nobody saw
    /// yet.
    fn unsay_next_question(&mut self) {
        let Some(text) = self.prompts.next_said.take() else {
            return;
        };
        if let Some(away) = &mut self.away {
            away.unsay(&text);
        }
        self.unseen.retain(|notice| notice.text != text);
        if self
            .notice
            .as_ref()
            .is_some_and(|timed| timed.notice.text == text)
        {
            self.notice = None;
        }
    }

    /// A prompt on another thread: said once per record. Those told while
    /// the notice telling the last ones still shows join it, counted.
    fn tell_elsewhere(&mut self, prompt: Prompt, now: Duration) {
        if !self.prompts.told.insert(prompt.record_id().to_owned()) {
            return;
        }
        let mut told = match self.prompts.telling.take() {
            Some((text, told)) if self.notice(now).is_some_and(|shown| shown.text == text) => told,
            _ => Vec::new(),
        };
        told.push(prompt);
        let text = told_elsewhere(&told);
        self.say(&text, now);
        self.prompts.telling = Some((text, told));
    }

    /// Whether `thread_id` is the thread on screen.
    fn is_open(&self, thread_id: &str) -> bool {
        self.thread
            .as_ref()
            .is_some_and(|thread| thread.id == thread_id)
    }

    /// The record of the prompt whose form is open.
    fn prompt_open(&self) -> Option<&str> {
        match self.form.as_ref().and_then(|open| open.local.as_ref()) {
            Some(Local::Prompt { prompt, .. }) => Some(prompt.record_id()),
            _ => None,
        }
    }

    /// Nothing else is in the way of a form: the terminal is here, and no
    /// form, panel, menu or search is up, nor is the session leaving.
    fn screen_free(&mut self) -> bool {
        self.away.is_none()
            && self.form.is_none()
            && self.quitting.is_none()
            && self.composer.completion_menu().is_none()
            && self.composer.search_status().is_none()
            && !self.panel_open()
    }

    /// Opens the first prompt waiting, when the screen is free and no keys
    /// are held to see whether they are a paste (they go to the draft they
    /// were typed into first; nobody sees them held, so no notice says the
    /// prompt waits). Its arrival note is printed the first time only.
    pub(super) fn open_waiting_prompt(&mut self, now: Duration) {
        if self.prompts.waiting.is_empty()
            || !self.screen_free()
            || self.bursts.deadline().is_some()
        {
            return;
        }
        let Some(prompt) = self.prompts.waiting.pop_front() else {
            return;
        };
        self.unsay_next_question();
        self.say_unseen(now);
        if self.prompts.noted.insert(prompt.record_id().to_owned()) {
            self.note_in_transcript(&prompt.note());
        }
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
        self.unsay_next_question();
        self.prompts.waiting.push_front(prompt);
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
        self.prompts
            .answering
            .insert(prompt.record_id().to_owned(), None);
        let effects = vec![Effect::Watch(WatchEffect::Answer { prompt, answer })];
        self.open_waiting_prompt(now);
        effects
    }

    /// Escape on a prompt's form: it stays pending on the server, to be
    /// answered with the commands named, and is not opened again here.
    pub(super) fn prompt_left(&mut self, prompt: &Prompt, now: Duration) {
        self.prompts.left.insert(prompt.record_id().to_owned());
        let command = prompt.command();
        self.say(&format!("Left pending: answer it with {command}."), now);
    }

    /// How the resolve call came out: its line, unless the outcome was
    /// said already. Taken, this answer took effect. Otherwise an end the
    /// feed told meanwhile says how it ended and who answered; with none,
    /// the line says why the call did not take. A call that failed leaves
    /// the prompt pending as far as anyone here knows: its end can still
    /// be told.
    pub(super) fn prompt_answered(&mut self, prompt: &Prompt, answer: Answer, sent: &Sent) {
        let record = prompt.record_id().to_owned();
        let ended = self.prompts.answering.remove(&record).flatten();
        let line = match ended {
            Some(ended) if *sent != Sent::Taken => ended.line(),
            None if matches!(sent, Sent::Failed(_)) => {
                self.prompts.left.insert(record);
                self.note_about(prompt.thread_id(), &prompt.sent(answer, sent));
                return;
            }
            _ => prompt.sent(answer, sent),
        };
        if self.prompts.said.insert(record) {
            self.note_about(prompt.thread_id(), &line);
        }
    }

    /// A prompt ended, on any surface: its form closes and the draft comes
    /// back, and the line says how it ended, once. One answered from here
    /// waits for the call's answer; another thread's end is not this
    /// screen's.
    fn prompt_resolved(&mut self, resolved: Resolved, thread_id: Option<&str>) {
        let record = resolved.record_id.clone();
        if self.prompt_open() == Some(record.as_str()) {
            self.close_form();
        }
        self.keep_waiting(|waiting| waiting.record_id() != record);
        if let Some(held) = self.prompts.answering.get_mut(&record) {
            held.get_or_insert(resolved);
            return;
        }
        if thread_id.is_some_and(|thread_id| self.is_open(thread_id))
            && self.prompts.said.insert(record)
        {
            self.note_in_transcript(&resolved.line());
        }
    }

    /// A line about a prompt on `thread_id`: one on another thread than the
    /// open one (a switch came between the answer and its result) names it.
    fn note_about(&mut self, thread_id: &str, line: &str) {
        if self.is_open(thread_id) {
            self.note_in_transcript(line);
        } else {
            self.note_where_shown(format!("Thread {}: {line}", one_line(thread_id)));
        }
    }
}

/// "Next question: {asks}. {then}", with `asks` cut to what the bar has
/// room for: `then` says what to do, and a line the bar cuts would also be
/// written to the transcript, where the question itself comes soon enough.
fn next_question(asks: &str, then: &str) -> String {
    let whole = format!("Next question: {asks}. {then}");
    let over = width(&whole).saturating_sub(NOTICE_MAX_CELLS);
    if over == 0 {
        return whole;
    }
    // The mark is two cells wider than the full stop it stands for.
    let (kept, _) = prefix_fitting(asks, width(asks).saturating_sub(over + 2));
    format!("Next question: {}... {then}", kept.trim_end())
}
