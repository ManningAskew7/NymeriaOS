//! Leaving while a turn runs (deviation D16). Ctrl+D, `/exit` and the bare
//! words ask once, in a question of this client's own under the composer:
//! leave the turn running, stop it and leave, or stay, and either way of
//! leaving can be kept as the answer from then on (`cli.json`, a key of
//! this client's own). A signal never asks. Stopping first waits for the
//! stop's answer, and what it hands back goes to the history file. The
//! lines printed on the way out say what is still queued on the server and
//! what came back.

use std::time::Duration;

use nym_core::form::Form;
use serde_json::json;

use super::panels::Local;
use super::{Chat, Effect};
use crate::config::LeaveChoice;

/// Leaving with a stop: waiting for its answer.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(super) struct Quitting {
    /// Texts the stop handed back, kept in the history file.
    pub(super) returned: usize,
    /// What became of the turn, once answered.
    pub(super) outcome: Option<String>,
}

impl Chat {
    /// Ctrl+D on an empty draft, `/exit`, or a bare `exit`, `quit` or `q`.
    /// A second one while the question is open, or while a stop is being
    /// asked on the way out, leaves at once.
    pub(super) fn leave(&mut self, now: Duration) -> Vec<Effect> {
        if self.busy.is_none() || self.quitting.is_some() || self.leave_asked() {
            return vec![Effect::Quit];
        }
        match self.leave_default {
            Some(LeaveChoice::Running) => vec![Effect::Quit],
            Some(LeaveChoice::Stop) => self.stop_and_leave(now),
            None => {
                // A form already open gives way, as a thread switch closes
                // it.
                self.dismiss_form();
                self.open_form_asking(leave_form(), Some(Local::Leave));
                Vec::new()
            }
        }
    }

    pub(super) fn leave_asked(&self) -> bool {
        self.form
            .as_ref()
            .is_some_and(|open| matches!(open.local, Some(Local::Leave)))
    }

    /// Enter on the question: the row under the cursor.
    pub(super) fn answer_leave(&mut self, now: Duration) -> Vec<Effect> {
        let chosen = self
            .form
            .as_ref()
            .and_then(|open| open.form.list())
            .and_then(|list| list.rows.get(list.cursor).map(|row| row.id.to_owned()));
        self.close_form();
        let (choice, keep) = match chosen.as_deref() {
            Some("running") => (LeaveChoice::Running, false),
            Some("stop") => (LeaveChoice::Stop, false),
            Some("always-running") => (LeaveChoice::Running, true),
            Some("always-stop") => (LeaveChoice::Stop, true),
            _ => return self.resume(now),
        };
        let mut effects = Vec::new();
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
        self.quitting = Some(Quitting::default());
        let mut effects = self.request_stop(now);
        effects.extend(self.leave_once_answered());
        effects
    }

    /// Leaving with a stop goes once the stop is answered.
    pub(super) fn leave_once_answered(&self) -> Vec<Effect> {
        if self.quitting.is_some() && self.steering.stop_out().is_none() {
            vec![Effect::Quit]
        } else {
            Vec::new()
        }
    }

    /// The lines to print on the way out, before how to resume.
    pub fn farewell(&self) -> Vec<String> {
        let mut lines = Vec::new();
        match self
            .quitting
            .as_ref()
            .and_then(|quitting| quitting.outcome.clone())
        {
            Some(outcome) => lines.push(outcome),
            None if self.busy.is_some() => lines.push(
                "The turn is still running on the server; its reply will be in the thread."
                    .to_owned(),
            ),
            None => {}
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
        let unsent = rows.len() - on_server;
        if unsent > 0 {
            // Typed and never left this client: kept in the history file
            // when they were submitted.
            lines.push(format!(
                "{} not sent. Up recalls {} in the next session.",
                counted(unsent, "queued message was", "queued messages were"),
                if unsent == 1 { "it" } else { "them" },
            ));
        }
        let returned = self
            .quitting
            .as_ref()
            .map_or(0, |quitting| quitting.returned);
        if returned > 0 {
            lines.push(format!(
                "{} back from the queue. Up recalls {} in the next session.",
                counted(returned, "message came", "messages came"),
                if returned == 1 { "it" } else { "them" },
            ));
        }
        lines.extend(self.saved_note.clone());
        lines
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
