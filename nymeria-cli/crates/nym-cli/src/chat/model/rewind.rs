//! `/retry` and `/undo` (behaviors R1 to R3; the Python client's
//! `commands/conversation.py`): the thread is taken back on the server to
//! before the last exchange's message (`POST /threads/{id}/rewind`, by
//! `to_message_id`), then the state drops the exchange. Scrollback is never
//! touched: the rows stay printed, and `/redraw` draws the transcript
//! without them (D125).
//!
//! Only the exchange named is ever taken back (D124, D125). Its message
//! must be one the server holds ([`OnServer`]) and must have run on this
//! thread; otherwise nothing is asked. Then the thread's history is read
//! (with its hidden anchors, off the loop), and the rewind goes ahead only
//! when the thread still ends with that message
//! ([`nym_core::anchor::rewind_target`]). The rewind names the message by
//! its id, so a message that went meanwhile is the server's 404, never
//! another exchange.
//!
//! Both are refused while a turn runs or messages wait, which the rewind
//! would race; while the history is read or the rewind is out nothing typed
//! starts and no command runs. A refused rewind (409, 404) says the
//! server's sentence and changes nothing; so does one that removed nothing.
//! `/retry` sends the last message again, its files read again from the
//! paths it was sent with and checked before anything is rewound, or a new
//! prompt typed after the command word, read as a typed message (D124).
//! `/undo` asks first, quoting the message the history named, in a step of
//! this client's own, unless given `--yes`; once answered, the history is
//! read again, so a message that is no longer the thread's last is not
//! taken back.
//!
//! The server takes an exchange back by itself when the provider refused
//! the message (`turn_rewound`): the state drops the exchange, and the
//! message comes back to be edited ([`Chat::messages_refused`]).

use std::path::PathBuf;
use std::time::Duration;

use nym_core::anchor;
use nym_core::attach;
use nym_core::command::Owned;
use nym_core::form::Form;
use nym_core::state::{CommandLevel, Entry, NoticeKind, OnServer, UserMessage};
use nym_core::steering::Message;
use nym_core::text::{self, sentence};
use nym_protocol::{Delivery, Error};
use serde_json::{Value, json};

use super::attach::{Check, Checked, Checking};
use super::link::running;
use super::panels::Local;
use super::{Chat, Effect, NO_THREAD};
use crate::login::request_failed;
use crate::turn_io::delivery;

/// What a rewind on its way is for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct Rewinding {
    thread_id: String,
    /// The line the answer is shown under.
    echo: String,
    /// `/retry`'s message, sent once the rewind holds; `None` for `/undo`.
    retry: Option<Retry>,
    /// While the history is read: what follows. `None` once the rewind is
    /// out.
    reading: Option<Reading>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Reading {
    /// `/undo`'s question comes next.
    ask: bool,
    /// The message the user agreed to take back: the thread must still end
    /// with it.
    agreed: Option<String>,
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
            return self.answer(text, NO_THREAD.to_owned(), CommandLevel::Error);
        }
        let Some(user) = self.last_message().cloned() else {
            let output = "There is no message to send again.".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        };
        if let Some(why) = self.kept_back() {
            return self.answer(text, why, CommandLevel::Error);
        }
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
                let output = "The last message is empty, so it cannot be sent again.".to_owned();
                return self.answer(text, output, CommandLevel::Error);
            }
            let message = if files.is_empty() {
                Message::new(&user.text)
            } else {
                Message {
                    text: user.text.clone(),
                    typed: user.typed.clone(),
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
                // The problem first: cut to fit, it keeps the file's name.
                self.warn(&format!("{} Nothing was removed.", sentence(&reason)), now);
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
        effects.extend(self.read_history(text.trim().to_owned(), Some(retry), false, None));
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
            return self.answer(text, NO_THREAD.to_owned(), CommandLevel::Error);
        }
        if self.last_message().is_none() {
            let output = "There is nothing to undo.".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        }
        if let Some(why) = self.kept_back() {
            return self.answer(text, why, CommandLevel::Error);
        }
        let mut effects = self.accept(text);
        effects.extend(self.read_history(text.trim().to_owned(), None, !confirmed, None));
        effects
    }

    /// Enter on `/undo`'s question. A thread switch would have closed it,
    /// so the thread is the one it asked about; whether it still ends with
    /// the message quoted is read again.
    pub(super) fn answer_undo(&mut self) -> Vec<Effect> {
        let Some(Some(Local::Undo { echo, message_id })) = self.close_form().map(|open| open.local)
        else {
            return Vec::new();
        };
        self.read_history(echo, None, false, Some(message_id))
    }

    /// The provider refused what the turn on screen ends on, and the server
    /// took it out of the thread: the messages the state says it was
    /// ([`nym_core::state::Session::take_refused`]) come back, once, as they
    /// were typed, and only the user sends them again. Of a turn started
    /// elsewhere, only those sent from here do. They go into a blank draft;
    /// a draft typed since stays, and a notice says where they are. One the
    /// history may not keep joins that draft below instead, or it would be
    /// nowhere.
    ///
    /// `prompt` is the server's copy of what it took out. A message it does
    /// not name was not refused: an input this client draws as a notice was,
    /// after a message that had its reply.
    pub(super) fn messages_refused(&mut self, prompt: &str, now: Duration) -> Vec<Effect> {
        let named = text::sanitize(prompt.trim());
        let own = self.busy.is_some();
        let texts: Vec<String> = self
            .session
            .take_refused()
            .iter()
            .filter(|user| named.is_empty() || named.contains(user.text.trim()))
            .filter(|user| own || self.steering.sent_from_here(&user.prompt_id, &user.text))
            .map(|user| user.to_edit().to_owned())
            .filter(|text| !text.trim().is_empty())
            .collect();
        if texts.is_empty() {
            return Vec::new();
        }
        let one = texts.len() == 1;
        let joined = [texts.join("\n\n")];
        if self.draft_is_blank() {
            if !self.waits_for_the_editor(&joined) {
                self.set_draft(&joined[0]);
            }
            return Vec::new();
        }
        if !texts.iter().all(|text| self.may_keep(text)) {
            self.hand_back(&joined);
            self.say(
                if one {
                    "The refused message is back in the composer."
                } else {
                    "The refused messages are back in the composer."
                },
                now,
            );
            return Vec::new();
        }
        self.say(
            if one {
                "Your draft stayed; Up finds the refused message."
            } else {
                "Your draft stayed; Up finds the refused messages."
            },
            now,
        );
        self.keep_for_up(&texts)
    }

    /// The last exchange's message.
    fn last_message(&self) -> Option<&UserMessage> {
        let range = self.session.last_exchange()?;
        match &self.session.transcript[range.start] {
            Entry::User(user) => Some(user),
            _ => None,
        }
    }

    /// Why the last exchange cannot be taken back, known without asking
    /// the server: its message is not in this thread, or may not be, or a
    /// background task drawn here ran after it (the thread no longer ends
    /// with it, and the screen already shows what ran).
    fn kept_back(&self) -> Option<String> {
        let range = self.session.last_exchange()?;
        let Entry::User(user) = &self.session.transcript[range.start] else {
            return None;
        };
        let exchange = &self.session.transcript[range];
        let elsewhere = exchange.iter().find_map(|entry| match entry {
            Entry::Assistant(reply) => reply.dispatch.as_ref(),
            _ => None,
        });
        let background = exchange.iter().any(
            |entry| matches!(entry, Entry::Notice(notice) if notice.kind == NoticeKind::Autonomous),
        );
        let thread = self.thread.as_ref().map_or("", |thread| thread.id.as_str());
        match (user.on_server, elsewhere) {
            (OnServer::No, _) => Some(
                "Nothing was removed: the last message was never sent. It went back to the \
                 composer when it failed."
                    .to_owned(),
            ),
            _ if background => Some(
                "Nothing was removed: a background task ran after the last message.".to_owned(),
            ),
            (OnServer::Unsure | OnServer::Sending, _) => Some(format!(
                "Nothing was removed: the last message may not be in the thread, since no turn of \
                 its own ran it here. /thread switch {} opens the thread again and shows what it \
                 holds.",
                text::sanitize(thread)
            )),
            (OnServer::Yes, Some(dispatch)) => {
                let name = [&dispatch.title, &dispatch.thread_id]
                    .into_iter()
                    .find(|name| !name.is_empty())
                    .map_or("another thread", String::as_str);
                Some(format!(
                    "Nothing was removed: the last message ran on thread {name}, not on this one."
                ))
            }
            (OnServer::Yes, None) => None,
        }
    }

    /// Reads the thread's history for the message a rewind would take back;
    /// [`Chat::history_read`] goes on.
    fn read_history(
        &mut self,
        echo: String,
        retry: Option<Retry>,
        ask: bool,
        agreed: Option<String>,
    ) -> Vec<Effect> {
        let Some(thread) = &self.thread else {
            return Vec::new();
        };
        let thread_id = thread.id.clone();
        self.local = Some(running(command_of(retry.as_ref()), &echo));
        self.rewinding = Some(Rewinding {
            thread_id: thread_id.clone(),
            echo,
            retry,
            reading: Some(Reading { ask, agreed }),
        });
        vec![Effect::ReadHistory { thread_id }]
    }

    /// The thread's history, read with its hidden anchors (`Err`: why it
    /// could not be). The rewind goes ahead (or `/undo` asks) only when the
    /// thread ends with the last exchange's message.
    pub fn history_read(&mut self, answer: Result<Value, String>, now: Duration) -> Vec<Effect> {
        let Some(Rewinding {
            thread_id,
            echo,
            retry,
            reading: Some(Reading { ask, agreed }),
        }) = self.rewinding.take_if(|out| out.reading.is_some())
        else {
            return Vec::new();
        };
        self.local = None;
        let target = match answer {
            Err(reason) => Err(format!(
                "Nothing was removed: the thread could not be read ({reason})."
            )),
            Ok(history) => self
                .last_message()
                .and_then(|user| anchor::rewind_target(&history, user))
                .filter(|id| agreed.as_ref().is_none_or(|agreed| agreed == id))
                .ok_or_else(|| {
                    format!(
                        "Nothing was removed: something ran in the thread after that message. \
                         /thread switch {} opens the thread again and shows it.",
                        text::sanitize(&thread_id)
                    )
                }),
        };
        let message_id = match target {
            Ok(message_id) => message_id,
            Err(why) => {
                self.show_answer(&echo, why, CommandLevel::Error);
                return self.resume(now);
            }
        };
        if ask {
            let said = self
                .last_message()
                .map(|user| head(&user.text))
                .unwrap_or_default();
            self.open_form_asking(undo_form(&said), Some(Local::Undo { echo, message_id }));
            return Vec::new();
        }
        self.local = Some(running(command_of(retry.as_ref()), &echo));
        self.rewinding = Some(Rewinding {
            thread_id: thread_id.clone(),
            echo,
            retry,
            reading: None,
        });
        vec![Effect::Rewind {
            thread_id,
            message_id,
        }]
    }

    /// The server answered the rewind: how many messages of the thread's
    /// state it removed, or (`Err`) its sentence, and then nothing changed.
    pub fn rewound(&mut self, answer: Result<u64, String>, now: Duration) -> Vec<Effect> {
        let Some(Rewinding { echo, retry, .. }) =
            self.rewinding.take_if(|out| out.reading.is_none())
        else {
            return Vec::new();
        };
        self.local = None;
        let mut effects = Vec::new();
        match answer {
            Err(reason) => self.show_answer(&echo, reason, CommandLevel::Error),
            // Nothing went (compaction took it, say): nothing changes here
            // either, and nothing is sent again.
            Ok(0) => {
                let sent = if retry.is_some() {
                    " Nothing was sent again."
                } else {
                    ""
                };
                self.show_answer(
                    &echo,
                    format!("Nothing was removed: the backend had nothing to take back.{sent}"),
                    CommandLevel::Warning,
                );
            }
            Ok(removed) => {
                if let Some(range) = self.session.remove_last_exchange() {
                    effects.push(Effect::Removed(range));
                }
                let count = usize::try_from(removed).unwrap_or(usize::MAX);
                let count = text::counted(count, "message", "messages");
                match retry {
                    None => self.show_answer(
                        &echo,
                        format!(
                            "Removed the last exchange from the thread ({count}). Its rows stay \
                             on screen; /redraw prints the transcript without it."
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
            "a message is being sent".to_owned()
        } else if self.steering.stop_out().is_some() {
            "a stop is on its way".to_owned()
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

impl Rewinding {
    /// What holds a message typed meanwhile, for the bar.
    pub(super) const fn under_way(&self) -> &'static str {
        match (&self.reading, &self.retry) {
            (Some(_), Some(_)) => "/retry is reading the thread",
            (Some(_), None) => "/undo is reading the thread",
            (None, _) => "the last exchange is being removed",
        }
    }
}

fn command_of(retry: Option<&Retry>) -> Owned {
    if retry.is_some() {
        Owned::Retry
    } else {
        Owned::Undo
    }
}

/// Why the last exchange was not removed: what became of the thread first
/// (a refusal changed nothing; a request without an answer may have), then
/// the backend's own sentence for a refusal (409 while a turn holds the
/// thread, 404 when the message is gone) or why there was no answer.
pub fn rewind_failed(api_url: &str, error: &Error) -> String {
    let why = match error {
        Error::Rejected(rejection) if rejection.status != 401 => {
            let said = rejection.message.trim();
            let sentence = (400..500).contains(&rejection.status) && rejection.code.is_none();
            if sentence && !said.is_empty() {
                text::sanitize(said).into_owned()
            } else {
                format!("HTTP {}", rejection.status)
            }
        }
        _ => request_failed(api_url, error),
    };
    let lead = if delivery(error) == Delivery::NotSent {
        "Nothing was removed"
    } else {
        "Could not confirm the removal"
    };
    sentence(&format!("{lead}: {why}"))
}

/// The start of a message for `/undo`'s question: one line, at most
/// [`HEAD_CELLS`] cells, so the question fits an 80-column row.
fn head(message: &str) -> String {
    let line = text::one_line(message);
    if text::width(&line) <= HEAD_CELLS {
        return line;
    }
    let (cut, _) = text::prefix_fitting(&line, HEAD_CELLS - 3);
    format!("{}...", cut.trim_end())
}

const HEAD_CELLS: usize = 40;

/// `/undo`'s question, a step of this client's own: Enter is answered
/// here, never sent.
fn undo_form(said: &str) -> Form {
    let description = if said.is_empty() {
        "Remove your last message and its reply from the thread?".to_owned()
    } else {
        format!("Remove \"{said}\" and its reply?")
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
