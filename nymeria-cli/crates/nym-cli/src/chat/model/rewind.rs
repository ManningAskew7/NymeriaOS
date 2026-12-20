//! `/retry` and `/undo` (behaviors R1 to R3; the Python client's
//! `commands/conversation.py`): the thread is rewound one step on the
//! server (`POST /threads/{id}/rewind`), then the state drops the exchange
//! the server dropped. Scrollback is never touched: the rows stay printed,
//! and `/redraw` draws the transcript without them (D125).
//!
//! Both are refused while a turn runs or messages wait, which the rewind
//! would race; while it is out nothing typed starts and no command runs. A
//! refused rewind (409, 404) says the server's sentence and changes
//! nothing. `/retry` sends the last message again, its files read again
//! from the paths it was sent with and checked before anything is rewound,
//! or a new prompt typed after the command word, read as a typed message
//! (D124). `/undo` asks first, in a step of this client's own, unless given
//! `--yes`.

use std::path::{Path, PathBuf};
use std::time::Duration;

use nym_core::attach;
use nym_core::command::Owned;
use nym_core::form::Form;
use nym_core::state::{CommandLevel, Entry};
use nym_core::steering::Message;
use nym_protocol::Error;
use serde_json::json;

use super::attach::{Check, Checked, Checking};
use super::link::running;
use super::panels::Local;
use super::{Chat, Effect};

/// What a rewind on its way is for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct Rewinding {
    /// The line the answer is shown under.
    echo: String,
    /// `/retry`'s message, sent once the rewind holds; `None` for `/undo`.
    retry: Option<Retry>,
}

/// What `/retry` sends once the thread is rewound.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(in crate::chat) struct Retry {
    message: Message,
    files: Vec<PathBuf>,
    /// A new prompt in place of the last message.
    replaced: bool,
}

impl Chat {
    /// `/retry [new prompt]`.
    pub(super) fn retry(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        if self.rewind_refused(Owned::Retry, now) {
            return Vec::new();
        }
        if let Some(effects) = self.local_refused(Owned::Retry, text, now) {
            return effects;
        }
        if self.thread.is_none() {
            let output = "No active thread is selected.".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        }
        let last = self.session.last_exchange().and_then(|range| {
            match &self.session.transcript[range.start] {
                Entry::User(user) => Some(user.clone()),
                _ => None,
            }
        });
        let Some(user) = last else {
            let output = "No user message found to retry.".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        };
        let (retry, check) = if args.is_empty() {
            let files: Option<Vec<PathBuf>> = user
                .attachments
                .iter()
                .map(|attachment| attachment.path.clone())
                .collect();
            let Some(files) = files else {
                let output = "The last message carried files this session did not send, so \
                              /retry cannot send them again. Type it again with its files, or \
                              give /retry a new prompt."
                    .to_owned();
                return self.answer(text, output, CommandLevel::Error);
            };
            if user.text.trim().is_empty() && files.is_empty() {
                let output = "Cannot retry with an empty message.".to_owned();
                return self.answer(text, output, CommandLevel::Error);
            }
            let message = if files.is_empty() {
                Message::new(&user.text)
            } else {
                Message {
                    text: user.text.clone(),
                    typed: typed_with_files(&user.text, &files),
                    attachments: true,
                }
            };
            let check = (!files.is_empty()).then(|| Check::Files(files.clone()));
            let retry = Retry {
                message,
                files,
                replaced: false,
            };
            (retry, check)
        } else {
            let check = attach::may_name_files(args).then(|| Check::Line(args.to_owned()));
            let retry = Retry {
                message: Message::new(args),
                files: Vec::new(),
                replaced: true,
            };
            (retry, check)
        };
        let Some(check) = check else {
            return self.start_retry(text, retry);
        };
        // The bar names it from here, and nothing else of this client's
        // starts meanwhile.
        self.local = Some(running(Owned::Retry, text.trim()));
        self.check(
            Checking::Retry {
                text: text.to_owned(),
                retry,
            },
            check,
        )
    }

    /// `/retry`'s files were checked (`Err`: the first problem). Nothing
    /// was rewound yet: a problem stops it there, the line kept.
    pub(super) fn retry_checked(
        &mut self,
        text: &str,
        mut retry: Retry,
        answer: Result<Checked, String>,
        now: Duration,
    ) -> Vec<Effect> {
        match answer {
            Err(reason) => {
                self.local = None;
                self.warn(
                    &format!("/retry stopped, nothing was removed: {reason}"),
                    now,
                );
                return Vec::new();
            }
            Ok(checked) if retry.replaced && !checked.files.is_empty() => {
                retry.message = Message {
                    text: checked.message,
                    typed: retry.message.typed,
                    attachments: true,
                };
                retry.files = checked.files;
            }
            Ok(_) => {}
        }
        self.start_retry(text, retry)
    }

    fn start_retry(&mut self, text: &str, retry: Retry) -> Vec<Effect> {
        let mut effects = self.accept(text);
        effects.extend(self.rewind(text.trim().to_owned(), Some(retry)));
        effects
    }

    /// `/undo [--yes]`.
    pub(super) fn undo(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let confirmed = match words.as_slice() {
            [] => false,
            [word] if matches!(word.to_lowercase().as_str(), "--yes" | "-y") => true,
            _ => {
                let output = format!("Usage: {}", Owned::Undo.spec().usage);
                return self.answer(text, output, CommandLevel::Error);
            }
        };
        if self.rewind_refused(Owned::Undo, now) {
            return Vec::new();
        }
        if let Some(effects) = self.local_refused(Owned::Undo, text, now) {
            return effects;
        }
        if self.thread.is_none() {
            let output = "No active thread is selected.".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        }
        let Some(range) = self.session.last_exchange() else {
            let output = "No exchange to undo.".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        };
        let mut effects = self.accept(text);
        let echo = text.trim().to_owned();
        if confirmed {
            effects.extend(self.rewind(echo, None));
            return effects;
        }
        let said = match &self.session.transcript[range.start] {
            Entry::User(user) => preview(&user.text),
            _ => String::new(),
        };
        self.open_form_asking(undo_form(&said), Some(Local::Undo { echo }));
        effects
    }

    /// Enter on `/undo`'s question. A thread switch would have closed it,
    /// so the thread is the one it asked about.
    pub(super) fn answer_undo(&mut self) -> Vec<Effect> {
        let Some(Some(Local::Undo { echo })) = self.close_form().map(|open| open.local) else {
            return Vec::new();
        };
        self.rewind(echo, None)
    }

    /// Asks for the rewind; `retry` follows it.
    fn rewind(&mut self, echo: String, retry: Option<Retry>) -> Vec<Effect> {
        let Some(thread) = &self.thread else {
            return Vec::new();
        };
        let thread_id = thread.id.clone();
        let command = if retry.is_some() {
            Owned::Retry
        } else {
            Owned::Undo
        };
        self.local = Some(running(command, &echo));
        self.rewinding = Some(Rewinding { echo, retry });
        vec![Effect::Rewind { thread_id }]
    }

    /// The server answered the rewind: how many messages of the thread's
    /// state it removed, or (`Err`) its sentence, and then nothing changed.
    pub fn rewound(&mut self, answer: Result<u64, String>, now: Duration) -> Vec<Effect> {
        let Some(Rewinding { echo, retry }) = self.rewinding.take() else {
            return Vec::new();
        };
        self.local = None;
        let mut effects = Vec::new();
        match answer {
            Err(reason) => self.show_answer(&echo, reason, CommandLevel::Error),
            Ok(removed) => {
                if let Some(range) = self.session.remove_last_exchange() {
                    effects.push(Effect::Removed(range));
                }
                let count = if removed == 1 {
                    "1 message".to_owned()
                } else {
                    format!("{removed} messages")
                };
                match retry {
                    None => self.show_answer(
                        &echo,
                        format!(
                            "Removed the last exchange from the thread ({count}). Its rows stay \
                             on screen; /redraw draws the transcript without it."
                        ),
                        CommandLevel::Success,
                    ),
                    Some(retry) => {
                        let what = if retry.replaced {
                            "sending the new prompt in its place"
                        } else {
                            "sending its message again"
                        };
                        self.show_answer(
                            &echo,
                            format!("Removed the last exchange from the thread ({count}); {what}."),
                            CommandLevel::Info,
                        );
                        effects.extend(self.submit_message(retry.message, retry.files, now));
                    }
                }
            }
        }
        effects.extend(self.resume(now));
        effects
    }

    /// Says why a rewind cannot start now, keeping the line; true when it
    /// cannot. A turn, a message waiting or on its way, a stop, a command
    /// or a thread opening would race it.
    fn rewind_refused(&mut self, command: Owned, now: Duration) -> bool {
        let what = if self.busy.is_some() || self.steering.busy() {
            "a turn is running".to_owned()
        } else if self.steering.count() > 0 {
            "messages are waiting to be sent".to_owned()
        } else if self.leaving.is_some() {
            "a message is still on its way to the server".to_owned()
        } else if self.steering.stop_out().is_some() {
            "a stop is on its way".to_owned()
        } else if self.checking.is_some() {
            "a message's files are being checked".to_owned()
        } else if let Some(out) = &self.command_out {
            format!("{} is running", out.words)
        } else if self.switching.is_some() {
            "a thread is opening".to_owned()
        } else {
            return false;
        };
        let name = command.spec().name;
        self.warn(&format!("/{name} has to wait: {what}."), now);
        true
    }
}

/// The server's sentence for a refused rewind: its `detail` (409 while a
/// turn holds the thread, 404 when the exchange is gone), else the Python
/// client's `Rewind failed (HTTP N).`.
pub fn rewind_failed(error: &Error) -> String {
    match error {
        Error::Rejected(rejection)
            if (400..500).contains(&rejection.status)
                && rejection.code.is_none()
                && !rejection.message.trim().is_empty() =>
        {
            nym_core::text::sanitize(rejection.message.trim()).into_owned()
        }
        Error::Rejected(rejection) => format!("Rewind failed (HTTP {}).", rejection.status),
        other => other.to_string(),
    }
}

/// The line a message with files is typed as, so one handed back sends
/// them again: its text, then a token per file (quoted when the path holds
/// white space). A message that was its one file alone is that token.
fn typed_with_files(text: &str, files: &[PathBuf]) -> String {
    let tokens: Vec<String> = files.iter().map(|path| token(path)).collect();
    if text == "[attachment]" && files.len() == 1 {
        return tokens.join(" ");
    }
    std::iter::once(text.to_owned())
        .chain(tokens)
        .collect::<Vec<_>>()
        .join(" ")
}

fn token(path: &Path) -> String {
    let path = path.display().to_string();
    if path.chars().any(char::is_whitespace) {
        format!("@\"{path}\"")
    } else {
        format!("@{path}")
    }
}

/// The start of a message, for `/undo`'s question.
fn preview(text: &str) -> String {
    const LONGEST: usize = 60;
    let line = text.split_whitespace().collect::<Vec<_>>().join(" ");
    if line.chars().count() <= LONGEST {
        line
    } else {
        let cut: String = line.chars().take(LONGEST - 3).collect();
        format!("{}...", cut.trim_end())
    }
}

/// `/undo`'s question, a step of this client's own: Enter is answered
/// here, never sent.
fn undo_form(said: &str) -> Form {
    let description = if said.is_empty() {
        "Remove your last message and its reply from the thread?".to_owned()
    } else {
        format!("Remove your last message (\"{said}\") and its reply from the thread?")
    };
    let payload = json!({
        "version": 1,
        "title": "Undo the last exchange",
        "submit": {"command": "undo --yes"},
        "footer_hint": "Enter remove it · Esc keep it",
        "tabs": [{
            "label": "Undo",
            "description": description,
            "submit": {"command": "undo --yes"},
        }],
    });
    Form::from_payload(&payload).unwrap_or_else(|| unreachable!("a valid version 1 form"))
}
