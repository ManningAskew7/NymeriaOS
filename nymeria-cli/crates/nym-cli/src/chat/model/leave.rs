//! Leaving while a turn runs (deviation D16). Ctrl+D, `/exit` and the bare
//! words ask once, in a question of this client's own under the composer:
//! leave the turn running, stop it and leave, or stay, and either way of
//! leaving can be kept as the answer from then on (`cli.json`, a key of
//! this client's own). A signal never asks. Stopping first waits until
//! nothing of the stop is outstanding: its answer, or the stop the machine
//! still means to send when the turn takes the thread. What comes back on
//! the way out, or while the question is open, goes to the history file,
//! unless it may carry a secret; the last lines say which.
//! The lines printed on the way out say what became of the turn, what is
//! still queued on the server and what came back. Two turns never ask: one
//! this client did not start (it runs on, plan-m5 decision 7), and one
//! whose message's files are still being read (nothing was sent: the
//! message stays in the history file).

use std::time::Duration;

use nym_core::form::Form;
use nym_core::steering::Ticket;
use serde_json::json;

use super::panels::Local;
use super::{Chat, Effect};
use crate::config::LeaveChoice;

/// Leaving: what the way out waits for, and what came back.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(super) struct Quitting {
    /// Texts that came back on the way out.
    returned: Vec<String>,
    /// The user's stop (or the withdrawal it became) the way out waits
    /// for. Kept here as well as in the machine: a switch that lands
    /// meanwhile leaves it to the thread left, and its answer still says
    /// what became of the turn.
    waiting: Option<Ticket>,
}

/// The way out's first line while the turn on screen runs on.
const RUNNING: &str = "The turn is still running on the server; its reply will be in the thread.";
/// ...while the turn on screen is one this client did not start.
const WATCHED: &str =
    "The turn started elsewhere is still running on the server; its reply will be in the thread.";
/// ...while the message's files were still being read.
const READING: &str = "The message was not sent: its files were still being read.";
const UNANSWERED: &str =
    "A stop was asked and not answered before leaving; the turn may still be running.";

impl Chat {
    /// Ctrl+D on an empty draft, `/exit`, or a bare `exit`, `quit` or `q`.
    /// A second one while the question is open, or while a stop is being
    /// asked on the way out, leaves at once.
    pub(super) fn leave(&mut self, now: Duration) -> Vec<Effect> {
        if self.leave_asked() {
            let mut effects = self.keep_what_came_back();
            effects.push(Effect::Quit);
            return effects;
        }
        if self.busy.as_ref().is_none_or(|busy| busy.reading) || self.quitting.is_some() {
            return vec![Effect::Quit];
        }
        match self.leave_default {
            Some(LeaveChoice::Running) => vec![Effect::Quit],
            Some(LeaveChoice::Stop) => self.stop_and_leave(now),
            None => {
                // A form already open gives way, as a thread switch closes
                // it.
                self.dismiss_form();
                let question = Local::Leave {
                    returned: Vec::new(),
                };
                self.open_form_asking(leave_form(), Some(question));
                Vec::new()
            }
        }
    }

    pub(super) fn leave_asked(&self) -> bool {
        self.form
            .as_ref()
            .is_some_and(|open| matches!(open.local, Some(Local::Leave { .. })))
    }

    /// Enter on the question: the row under the cursor.
    pub(super) fn answer_leave(&mut self, now: Duration) -> Vec<Effect> {
        let chosen = self
            .form
            .as_ref()
            .and_then(|open| open.form.list())
            .and_then(|list| list.rows.get(list.cursor).map(|row| row.id.to_owned()));
        let (choice, keep) = match chosen.as_deref() {
            Some("running") => (LeaveChoice::Running, false),
            Some("stop") => (LeaveChoice::Stop, false),
            Some("always-running") => (LeaveChoice::Running, true),
            Some("always-stop") => (LeaveChoice::Stop, true),
            _ => {
                self.close_form();
                return self.resume(now);
            }
        };
        let mut effects = self.keep_what_came_back();
        self.close_form();
        if keep {
            effects.push(Effect::SaveLeaving(choice));
        }
        match choice {
            LeaveChoice::Running => effects.push(Effect::Quit),
            LeaveChoice::Stop => effects.extend(self.stop_and_leave(now)),
        }
        effects
    }

    /// `choice` was kept in `cli.json` (`None`: there is none to keep it
    /// in; `Err`: why it could not be written). Said on the way out.
    pub fn leave_choice_saved(&mut self, choice: LeaveChoice, saved: Option<Result<(), String>>) {
        let what = match choice {
            LeaveChoice::Running => "leaves it running",
            LeaveChoice::Stop => "stops it first",
        };
        self.saved_note = Some(match saved {
            Some(Ok(())) => format!("Saved in cli.json: leaving during a turn now {what}."),
            Some(Err(reason)) => format!("The choice was not saved: {reason}"),
            None => "The choice was not saved: this session has no cli.json.".to_owned(),
        });
    }

    fn stop_and_leave(&mut self, now: Duration) -> Vec<Effect> {
        self.quitting.get_or_insert_default();
        let mut effects = self.request_stop(now);
        effects.extend(self.leave_once_answered());
        effects
    }

    /// Leaving with a stop goes once nothing of it is outstanding: no stop
    /// or withdrawal out (also one a switch left to the thread left), and
    /// none the machine still means to send. Called after every input that
    /// may settle it.
    pub(super) fn leave_once_answered(&mut self) -> Vec<Effect> {
        let Some(quitting) = &mut self.quitting else {
            return Vec::new();
        };
        if let Some(ticket) = self.steering.stop_out() {
            quitting.waiting = Some(ticket);
        }
        if quitting.waiting.is_some() || self.steering.stop_wanted() {
            Vec::new()
        } else {
            vec![Effect::Quit]
        }
    }

    /// The answer to `ticket` is the one leaving waits for: it waits for it
    /// no more.
    pub(super) fn answered_for_leaving(&mut self, ticket: Ticket) -> bool {
        match &mut self.quitting {
            Some(quitting) if quitting.waiting == Some(ticket) => {
                quitting.waiting = None;
                true
            }
            _ => false,
        }
    }

    /// `texts` came back on the way out: told in the last lines, and kept
    /// for the next session.
    pub(super) fn kept(&mut self, texts: &[String]) -> Vec<Effect> {
        self.quitting
            .get_or_insert_default()
            .returned
            .extend_from_slice(texts);
        self.keep_for_up(texts)
    }

    /// Leaving from the question: what came back while it was open is kept.
    fn keep_what_came_back(&mut self) -> Vec<Effect> {
        let texts = match self.form.as_mut().and_then(|open| open.local.as_mut()) {
            Some(Local::Leave { returned }) => std::mem::take(returned),
            _ => Vec::new(),
        };
        self.kept(&texts)
    }

    /// The lines to print on the way out, before how to resume.
    pub fn farewell(&self) -> Vec<String> {
        let mut lines = Vec::new();
        if let Some(busy) = self.busy.as_ref().filter(|busy| busy.reading) {
            let next_time = self.next_time(std::iter::once(busy.message.as_str()));
            lines.extend(next_time.map(|(_, what)| format!("{READING} {what}")));
        } else if self.running() || self.quitting.is_some() {
            let unanswered = self.steering.stop_out().is_some()
                || self
                    .quitting
                    .as_ref()
                    .is_some_and(|quitting| quitting.waiting.is_some());
            if unanswered {
                lines.push(UNANSWERED.to_owned());
            } else if let Some(said) = &self.stop_said {
                lines.push(said.clone());
            } else if self.busy.is_some() {
                lines.push(RUNNING.to_owned());
            } else if self.watched.is_some() {
                lines.push(WATCHED.to_owned());
            }
        }
        let rows = self.steering.rows();
        let on_server = rows.iter().filter(|row| row.sent).count();
        if on_server > 0 {
            lines.push(format!(
                "{} still queued on the server; the turn will pick {} up.",
                counted(on_server, "sent message is", "sent messages are"),
                if on_server == 1 { "it" } else { "them" },
            ));
        }
        if let Some(words) = self.command_running() {
            // Sent, and the server finishes it: only its answer is lost.
            lines.push(format!(
                "{words} is still running on the server; its result is not shown."
            ));
        }
        let commands = self.commands_waiting();
        if commands > 0 {
            lines.push(format!(
                "{} typed and not sent.",
                counted(commands, "command was", "commands were")
            ));
        }
        // Typed and never left this client: kept, or not, when they were
        // submitted.
        let unsent = rows.iter().filter(|row| !row.sent).map(|row| {
            self.attached
                .get(&row.id)
                .map_or(row.text, |attached| &attached.typed)
        });
        lines.extend(self.next_time(unsent).map(|(count, what)| {
            let messages = counted(count, "queued message was", "queued messages were");
            format!("{messages} not sent. {what}")
        }));
        let returned = self.quitting.iter().flat_map(|out| &out.returned);
        lines.extend(
            self.next_time(returned.map(String::as_str))
                .map(|(count, what)| {
                    let messages = counted(count, "message came", "messages came");
                    format!("{messages} back from the queue. {what}")
                }),
        );
        lines.extend(self.saved_note.clone());
        lines
    }

    /// Of messages that stay unsent, how many Up recalls in the next
    /// session and how many it does not, with the words for each.
    fn next_time<'a>(
        &self,
        texts: impl Iterator<Item = &'a str>,
    ) -> impl Iterator<Item = (usize, &'static str)> {
        let (kept, secret): (Vec<&str>, Vec<&str>) = texts.partition(|text| self.may_keep(text));
        let kept = match kept.len() {
            1 => (1, "Up recalls it in the next session."),
            count => (count, "Up recalls them in the next session."),
        };
        let secret = match secret.len() {
            1 => (1, "It may hold a secret, so it was not kept."),
            count => (count, "They may hold secrets, so they were not kept."),
        };
        [kept, secret].into_iter().filter(|(count, _)| *count > 0)
    }
}

/// "1 thing is", "2 things are".
fn counted(count: usize, one: &str, many: &str) -> String {
    if count == 1 {
        format!("1 {one}")
    } else {
        format!("{count} {many}")
    }
}

/// The question, as a list of this client's own: Enter is answered here,
/// never sent.
fn leave_form() -> Form {
    let option = |id: &str, label: &str, description: &str| json!({"id": id, "label": label, "description": description});
    let payload = json!({
        "version": 1,
        "title": "A turn is running",
        "submit": {"command": "exit {choice}"},
        "footer_hint": "↑↓ move · Enter choose · Esc stay",
        "tabs": [{
            "label": "Leave",
            "fields": [{
                "kind": "radio",
                "key": "choice",
                "options": [
                    option("running", "Leave it running", "its reply will be in the thread"),
                    option("stop", "Stop it and leave", "what was queued comes back for next time"),
                    option("stay", "Stay", ""),
                    option("always-running", "Always leave it running", "saved, not asked again"),
                    option("always-stop", "Always stop it and leave", "saved, not asked again"),
                ],
            }],
        }],
    });
    Form::from_payload(&payload).unwrap_or_else(|| unreachable!("a valid version 1 form"))
}
