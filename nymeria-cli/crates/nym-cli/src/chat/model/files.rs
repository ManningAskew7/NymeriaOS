//! The commands that write or read a file here: `/export`, `/import` (the
//! Python client's `commands/export.py`) and `/artifacts download`
//! (`commands/artifacts.py`, which fetches the file and never saves it;
//! this client saves it, D103). The loop does the file and network work and
//! answers with [`Chat::local_done`] or [`Chat::imported`]; one such
//! command runs at a time.

use std::time::Duration;

use nym_core::command::Owned;
use nym_core::state::{CommandExchange, CommandLevel};
use nym_core::text::sanitize;

use super::link::running;
use super::{Chat, Effect, Phase};
use crate::export::{ExportArgs, Imported, export_args};

/// What `/export` asked the loop for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ExportRequest {
    pub thread_id: String,
    pub args: ExportArgs,
}

/// What `/artifacts download` asked the loop for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DownloadRequest {
    /// The workspace path, as the session knows it.
    pub path: String,
    /// The name to save under before it is made safe.
    pub name: String,
    /// `--output PATH`, as typed.
    pub output: Option<String>,
    pub force: bool,
}

impl Chat {
    /// `/export [json|md|jsonl] [--output PATH] [--sanitize] [--force]`.
    pub(super) fn export(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let args = match export_args(&words) {
            Ok(args) => args,
            Err(output) => return self.answer(text, output, CommandLevel::Error),
        };
        let Some(thread_id) = self.resume_thread().map(str::to_owned) else {
            let output = "No active thread is selected.".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        };
        if args.to_stdout() {
            let output = format!(
                "Standard output is what this session draws on, so an export cannot go there. \
                 Name a file, or run nym --export {} -o - in a shell.",
                sanitize(&thread_id)
            );
            return self.answer(text, output, CommandLevel::Error);
        }
        if let Some(effects) = self.local_refused(Owned::Export, text, now) {
            return effects;
        }
        let mut effects = self.accept(text);
        self.local = Some(running(Owned::Export, text.trim()));
        effects.push(Effect::Export(ExportRequest { thread_id, args }));
        effects
    }

    /// `/import <file>`.
    pub(super) fn import(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let Some(path) = words.first().cloned() else {
            let output = format!("Usage: {}", Owned::Import.spec().usage);
            return self.answer(text, output, CommandLevel::Error);
        };
        if let Some(effects) = self.local_refused(Owned::Import, text, now) {
            return effects;
        }
        if self.switching.is_some() {
            self.warn("/import has to wait: a thread is opening.", now);
            return Vec::new();
        }
        let mut effects = self.accept(text);
        self.local = Some(running(Owned::Import, text.trim()));
        let thread_id = (self.new_id)();
        effects.push(Effect::Import { path, thread_id });
        effects
    }

    /// `/artifacts download <index-or-path> [--output PATH] [--force]`.
    pub(super) fn artifacts_download(
        &mut self,
        args: &str,
        text: &str,
        now: Duration,
    ) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let mut output = None;
        let mut force = false;
        let mut rest = Vec::new();
        let mut index = 0;
        while index < words.len() {
            let word = words[index].as_str();
            if matches!(word, "--output" | "-o") && index + 1 < words.len() {
                output = Some(words[index + 1].clone());
                index += 2;
                continue;
            }
            if let Some(path) = word.strip_prefix("--output=") {
                output = Some(path.to_owned());
            } else if word == "--force" {
                force = true;
            } else {
                rest.push(word);
            }
            index += 1;
        }
        let reference = rest.join(" ");
        let Some((path, name)) = self.artifact_named(&reference) else {
            let output = if reference.is_empty() {
                format!("Usage: {}", Owned::ArtifactsDownload.spec().usage)
            } else {
                format!("No artifact matching '{reference}'.")
            };
            return self.answer(text, output, CommandLevel::Error);
        };
        if let Some(effects) = self.local_refused(Owned::ArtifactsDownload, text, now) {
            return effects;
        }
        let mut effects = self.accept(text);
        self.local = Some(running(Owned::ArtifactsDownload, text.trim()));
        effects.push(Effect::Download(DownloadRequest {
            path,
            name,
            output,
            force,
        }));
        effects
    }

    /// A command of this client's that needs the backend, refused when the
    /// session is not connected (answered) or another such command, a
    /// connection change or a message's file check is out (the line kept).
    /// `None` lets it run.
    pub(super) fn local_refused(
        &mut self,
        command: Owned,
        text: &str,
        now: Duration,
    ) -> Option<Vec<Effect>> {
        if let Some(effects) = self.local_waits(command, now) {
            return Some(effects);
        }
        if self.checking.is_some() {
            // `/import` opens the thread it makes: the message would go
            // there.
            let name = command.spec().name;
            let text = format!("/{name} has to wait: a message's files are being checked.");
            self.warn(&text, now);
            return Some(Vec::new());
        }
        let why = match self.phase {
            Phase::Ready => return None,
            Phase::SignedOut => "Not connected: /login or /reconnect first.",
            Phase::Connecting | Phase::Waiting | Phase::Stuck => {
                "Not connected to the backend yet, so this cannot run."
            }
        };
        Some(self.answer(text, why.to_owned(), CommandLevel::Error))
    }

    /// A command of this client's that runs on its own, refused while
    /// another such command or a connection change is out (the line kept).
    pub(super) fn local_waits(&mut self, command: Owned, now: Duration) -> Option<Vec<Effect>> {
        let running = self.linking.as_ref().or(self.local.as_ref())?;
        let text = format!(
            "/{} has to wait: {} is running.",
            command.spec().name,
            running.words
        );
        self.warn(&text, now);
        Some(Vec::new())
    }

    /// A file command answered: what it did (`Ok`) or why not.
    pub fn local_done(&mut self, result: Result<String, String>) {
        let Some(running) = self.local.take() else {
            return;
        };
        let (output, level) = match result {
            Ok(done) => (done, CommandLevel::Success),
            Err(reason) => (reason, CommandLevel::Error),
        };
        self.show_answer(&running.echo, output, level);
    }

    /// `/import` answered: a new thread was claimed under `thread_id` for
    /// what the file `file_name` held, and the session switches to it as a
    /// thread switch does; or why not.
    pub fn imported(&mut self, result: Result<(String, Imported, String), String>) -> Vec<Effect> {
        let Some(running) = self.local.take() else {
            return Vec::new();
        };
        let (thread_id, imported, file_name) = match result {
            Ok(done) => done,
            Err(reason) => {
                self.show_answer(&running.echo, reason, CommandLevel::Error);
                return Vec::new();
            }
        };
        let short: String = thread_id.chars().take(8).collect();
        let file_name = sanitize(&file_name);
        let (output, level) = if imported.from_user == 0 {
            (
                format!("Created thread {short} from {file_name} (no replayable messages found)"),
                CommandLevel::Warning,
            )
        } else {
            (
                format!(
                    "Imported into new thread {short} \"{}\" ({} messages, {} user). Note: \
                     message history was not replayed; send a message to start the conversation.",
                    sanitize(&imported.title),
                    imported.messages,
                    imported.from_user
                ),
                CommandLevel::Success,
            )
        };
        let exchange = CommandExchange {
            line: running.echo,
            output,
            level,
            notes: Vec::new(),
        };
        if self.switching.is_some() || self.phase != Phase::Ready {
            // Something else moved meanwhile: the thread is made, the
            // session stays where it is.
            self.session.command(exchange);
            return Vec::new();
        }
        self.switch_to(thread_id, Some(imported.title), exchange)
    }
}
