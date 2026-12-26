//! The commands that change the connection: `/login`, `/logout`,
//! `/reconnect` and `/account switch` (the Python client's
//! `commands/connection.py`, and `account.py`'s `switch`).
//!
//! A change is proven before anything changes here. The loop does the work
//! ([`Effect::Link`], [`Effect::Logout`]) while the session goes on as it
//! is; until it answers, nothing is sent and no other change starts. A
//! failure leaves the session exactly as it was. `/login`'s address and
//! token steps are forms of this client's own: what is typed in them never
//! goes to the server as a command, and the token step is masked.

use std::time::Duration;

use nym_core::command::{Owned, split_words};
use nym_core::form::Form;
use nym_core::state::{CommandExchange, CommandLevel, Session};
use nym_core::steering::Steering;
use nym_core::text::sanitize;
use nym_protocol::{check_base_url, is_loopback_url};
use serde_json::json;

use super::launch::shown;
use super::panels::Local;
use super::{Chat, Connected, Effect, NOT_CONNECTED, Phase, Running, STILL_TRYING};
use crate::login::{Place, Said, Secret, saved_token_cancel_note, saved_token_refused};
use crate::nearby::same_place;

const LOGIN_USAGE: &str = "Usage: /login [address] [--user-id <id>]";

/// A connection change for the loop to make. `first`: the session never
/// connected, so the thread the launch asked for (`-r`, `-c`) opens with it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Link {
    /// `/login`. `token`: as typed; `None`: the one saved for this very
    /// address, if there is one.
    Login {
        place: Place,
        token: Option<Secret>,
        first: bool,
    },
    /// `/reconnect`: the session's own token, else the saved login, else
    /// this machine's own sign-in (D101).
    Reconnect { first: bool },
    /// `/account switch`: the same backend and token, acting as `user_id`.
    Switch { user_id: String },
}

impl Link {
    /// Asked for before the session's first connection: the launch's own
    /// attempt gives way to it.
    pub const fn first(&self) -> bool {
        match self {
            Self::Login { first, .. } | Self::Reconnect { first } => *first,
            Self::Switch { .. } => false,
        }
    }
}

/// How a connection change went.
#[derive(Debug)]
pub enum LinkOutcome {
    Linked(Box<Linked>),
    /// `/login` has no saved token for this address, or the backend refused
    /// it (`Some`: its status and reason): ask for one.
    AskToken {
        place: Place,
        refused: Option<(u16, String)>,
    },
    /// Why not; the session stays as it was.
    Failed(String),
}

/// A connection that was proven and is now the session's.
#[derive(Debug)]
pub struct Linked {
    pub place: Place,
    pub connected: Connected,
    /// What to say, in order.
    pub said: Vec<Said>,
}

/// A question `/login` asks in a form of its own. `echo` is the line the
/// answer is shown under.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(in crate::chat) enum Ask {
    /// The backend's address; empty takes `default`.
    Address {
        user_id: String,
        default: String,
        echo: String,
    },
    /// The token for `place`. `cancel_note`: what a cancel adds after the
    /// saved token was refused.
    Token {
        place: Place,
        cancel_note: String,
        echo: String,
    },
}

impl Ask {
    /// What the step's row says while nothing is typed.
    pub(super) fn instruction(&self) -> String {
        match self {
            Self::Address { default, .. } => {
                format!("type or paste the address above · Enter alone keeps {default}")
            }
            Self::Token { .. } => "type or paste the token above".to_owned(),
        }
    }
}

impl Chat {
    /// `/login [address] [--user-id <id>]`.
    pub(super) fn login(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        if self.link_refused(Owned::Login, now) {
            return Vec::new();
        }
        // A line that cannot be read may hold a token typed in the wrong
        // place: it is not kept, and the transcript shows `/login` only.
        let words = match split_words(args) {
            Ok(words) => words,
            Err(output) => return self.answer_unkept(text, "/login", output, CommandLevel::Error),
        };
        let (url, user) = match login_args(&words) {
            Ok(parsed) => parsed,
            Err(output) => return self.answer_unkept(text, "/login", output, CommandLevel::Error),
        };
        let user_id = user.unwrap_or_else(|| self.user_id.clone());
        let Some(url) = url else {
            let effects = self.accept(text);
            let default = self.api_url.clone();
            let form = local_form("Backend address", "Enter continue · Esc cancel", false);
            self.open_form_asking(
                form,
                Some(Local::Login(Ask::Address {
                    user_id,
                    default,
                    echo: text.trim().to_owned(),
                })),
            );
            return effects;
        };
        match check_base_url(&url) {
            // Never echoed: an address may carry a password.
            Err(error) => self.answer_unkept(
                text,
                "/login",
                format!("Cannot use that address: {error}."),
                CommandLevel::Error,
            ),
            Ok(api_url) => {
                let mut effects = self.accept(text);
                effects.extend(self.login_at(Place { api_url, user_id }, text.trim().to_owned()));
                effects
            }
        }
    }

    /// Logs in at `place`: on this machine a token saved for this very
    /// address is tried first, else the token step opens. A token is never
    /// sent to an address it was not saved for.
    fn login_at(&mut self, place: Place, echo: String) -> Vec<Effect> {
        if is_loopback_url(&place.api_url) {
            let first = self.identity.is_none();
            return self.start_link(
                Owned::Login,
                echo,
                Link::Login {
                    place,
                    token: None,
                    first,
                },
            );
        }
        self.ask_token(place, None, echo);
        Vec::new()
    }

    /// Opens the masked token step, saying first why the saved token did
    /// not do when it was refused.
    fn ask_token(&mut self, place: Place, refused: Option<(u16, String)>, echo: String) {
        let url = shown(&place.api_url);
        let user = sanitize(&place.user_id).into_owned();
        let cancel_note = match &refused {
            Some((status, detail)) => {
                self.note_where_shown(saved_token_refused(&url, *status, detail, &user));
                saved_token_cancel_note(&url, *status, &user)
            }
            None => String::new(),
        };
        let form = local_form("Token", "Enter sign in · Esc cancel", true);
        self.open_form_asking(
            form,
            Some(Local::Login(Ask::Token {
                place,
                cancel_note,
                echo,
            })),
        );
    }

    /// Enter on one of `/login`'s steps. The token goes straight from the
    /// composer into a [`Secret`]; the composer gets the chat draft back
    /// with nothing to undo.
    pub(super) fn answer_ask(&mut self, now: Duration) -> Vec<Effect> {
        if self.link_refused(Owned::Login, now) {
            return Vec::new();
        }
        let typed = Secret::new(self.composer.text().trim().to_owned());
        let Some(Some(Local::Login(ask))) = self.close_form().map(|open| open.local) else {
            return Vec::new();
        };
        let mut effects = self.ask_answered(ask, typed);
        // Unless a change or another step started: then that waits.
        effects.extend(self.resume(now));
        effects
    }

    fn ask_answered(&mut self, ask: Ask, typed: Secret) -> Vec<Effect> {
        match ask {
            Ask::Address {
                user_id,
                default,
                echo,
            } => {
                let url = if typed.is_empty() {
                    default
                } else {
                    typed.expose().to_owned()
                };
                match check_base_url(&url) {
                    Err(error) => {
                        self.show_answer(
                            &echo,
                            format!("Cannot use that address: {error}."),
                            CommandLevel::Error,
                        );
                        Vec::new()
                    }
                    Ok(api_url) => self.login_at(Place { api_url, user_id }, echo),
                }
            }
            Ask::Token {
                place,
                cancel_note,
                echo,
            } => {
                if typed.is_empty() {
                    self.login_cancelled(&echo, &cancel_note);
                    return Vec::new();
                }
                let first = self.identity.is_none();
                self.start_link(
                    Owned::Login,
                    echo,
                    Link::Login {
                        place,
                        token: Some(typed),
                        first,
                    },
                )
            }
        }
    }

    /// Escape on one of `/login`'s steps.
    pub(super) fn ask_cancelled(&mut self, ask: &Ask) {
        let (echo, note) = match ask {
            Ask::Address { echo, .. } => (echo, ""),
            Ask::Token {
                echo, cancel_note, ..
            } => (echo, cancel_note.as_str()),
        };
        self.login_cancelled(echo, note);
    }

    /// Escape on a step, or Enter on an empty token: the user's choice, so
    /// not an error.
    fn login_cancelled(&mut self, echo: &str, note: &str) {
        let output = if note.is_empty() {
            "Login cancelled.".to_owned()
        } else {
            format!("Login cancelled. {note}")
        };
        self.show_answer(echo, output, CommandLevel::Info);
    }

    /// `/logout`.
    pub(super) fn logout(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        if !args.is_empty() {
            self.warn("Usage: /logout", now);
            return Vec::new();
        }
        if self.link_refused(Owned::Logout, now) {
            return Vec::new();
        }
        let mut effects = self.accept(text);
        self.linking = Some(running(Owned::Logout, text.trim()));
        effects.push(Effect::Logout);
        effects
    }

    /// `/reconnect`.
    pub(super) fn reconnect(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        if !args.is_empty() {
            self.warn("Usage: /reconnect", now);
            return Vec::new();
        }
        if self.link_refused(Owned::Reconnect, now) {
            return Vec::new();
        }
        let mut effects = self.accept(text);
        let first = self.identity.is_none();
        effects.extend(self.start_link(
            Owned::Reconnect,
            text.trim().to_owned(),
            Link::Reconnect { first },
        ));
        effects
    }

    /// `/account switch <user-id>`.
    pub(super) fn account_switch(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        let words = match self.words(args, text) {
            Ok(words) => words,
            Err(effects) => return effects,
        };
        let Some(user_id) = words.first().cloned() else {
            let output = "Usage: /account switch <user-id>".to_owned();
            return self.answer(text, output, CommandLevel::Error);
        };
        if self.link_refused(Owned::AccountSwitch, now) {
            return Vec::new();
        }
        if self.phase != Phase::Ready {
            let output = match self.phase {
                Phase::Connecting | Phase::Waiting => STILL_TRYING,
                _ => NOT_CONNECTED,
            };
            return self.answer(text, output.to_owned(), CommandLevel::Error);
        }
        let mut effects = self.accept(text);
        effects.extend(self.start_link(
            Owned::AccountSwitch,
            text.trim().to_owned(),
            Link::Switch { user_id },
        ));
        effects
    }

    /// Says why a connection change cannot start now, keeping the line;
    /// true when it cannot.
    fn link_refused(&mut self, command: Owned, now: Duration) -> bool {
        let what = if self.busy.is_some() || self.steering.busy() {
            "a turn is running".to_owned()
        } else if self.left_turn.is_some() {
            "a message is being sent".to_owned()
        } else if self.steering.stop_out().is_some() {
            "a stop is on its way".to_owned()
        } else if let Some(out) = &self.command_out {
            format!("{} is running", out.words)
        } else if self.switching.is_some() {
            "a thread is opening".to_owned()
        } else if let Some(running) = self.linking.as_ref().or(self.local.as_ref()) {
            format!("{} is running", running.words)
        } else {
            return false;
        };
        let name = command.spec().name;
        self.warn(&format!("/{name} has to wait: {what}."), now);
        true
    }

    fn start_link(&mut self, command: Owned, echo: String, link: Link) -> Vec<Effect> {
        self.linking = Some(Running {
            echo,
            words: format!("/{}", command.spec().name),
        });
        vec![Effect::Link(link)]
    }

    /// A line in the transcript, or before the first connection a launch
    /// note. A reply still being written stays whole above it.
    pub(super) fn note_where_shown(&mut self, text: String) {
        if self.shows_transcript() {
            self.session.command(CommandExchange::note(text));
        } else {
            self.add_note(text);
        }
    }

    /// The connection change answered. Proven: the session uses it (a
    /// change of backend or identity starts a new thread, see
    /// [`Self::use_link`]). Else the session is as it was. Either way what
    /// waited for it goes on.
    pub fn linked(&mut self, outcome: LinkOutcome, now: Duration) -> Vec<Effect> {
        let Some(running) = self.linking.take() else {
            return Vec::new();
        };
        let mut effects = Vec::new();
        match outcome {
            // What waits stays until the step is answered or closed.
            LinkOutcome::AskToken { place, refused } => {
                self.ask_token(place, refused, running.echo);
                return Vec::new();
            }
            LinkOutcome::Failed(reason) => {
                self.show_answer(&running.echo, reason, CommandLevel::Error);
            }
            LinkOutcome::Linked(linked) => effects = self.use_link(*linked, &running.echo, now),
        }
        effects.extend(self.resume(now));
        effects
    }

    /// Uses a proven connection. The first one is the launch's: what was
    /// typed meanwhile goes out. The same backend and identity keep the
    /// thread, the transcript and the composer. Another backend or identity
    /// is another place: what waited goes back to the composer, the catalog
    /// is fetched again, and a new thread starts from the welcome panel.
    fn use_link(&mut self, linked: Linked, echo: &str, now: Duration) -> Vec<Effect> {
        let Linked {
            place,
            connected,
            said,
        } = linked;
        let mut effects = Vec::new();
        let (mut messages, mut commands) = (0, 0);
        // As the session holds its own, or the launch's address may differ
        // from itself.
        let api_url = shown(&place.api_url);
        let first = self.identity.is_none();
        let moved = !first
            && (!same_place(&self.api_url, &api_url)
                || self.identity.as_ref().map(|identity| &identity.id)
                    != Some(&connected.identity.id));
        if moved {
            // What waits here was meant for the thread on the connection
            // before; nothing was sent, since a change waits for the turn.
            messages = self.steering.count();
            commands = self.recall_commands();
            self.new_thread = None;
            let thread_id = self.new_thread_id();
            effects.extend(self.steer_thread(now, |machine| machine.thread_switched(&thread_id)));
            // Nothing of the thread left is drawn on the new place (W12).
            effects.extend(self.watch_left(now));
            self.prompts_thread_opened(&thread_id);
            self.thread = None;
            self.title = None;
            self.overview = None;
            // Before the session goes: the model hinted is no word on this place.
            self.hints_settled();
            self.session = Session::new(None);
            self.new_thread_written = false;
            self.claiming = None;
            self.catalog_moved();
            effects.push(Effect::NewThread);
        } else if !first {
            // The same place over a new feed: what the change hid is looked
            // for once it is up.
            let lost = self.watch.feed_down();
            effects.extend(self.carry_watch(lost, now));
        }
        if first {
            self.catalog_connected(&connected.identity.id, &connected.backend_version);
        }
        self.phase = Phase::Ready;
        self.feed_down = false;
        self.failing = false;
        self.origin = connected.origin;
        self.api_url = api_url;
        self.user_id = place.user_id;
        self.backend_version = connected.backend_version;
        self.identity = Some(connected.identity);
        self.latency_ms = Some(connected.latency_ms);
        self.poll_later(now);
        // Not read again for a thread that stays open.
        if self.thread.is_none() {
            self.account = connected.account;
        }
        if let Some(opened) = connected.opened {
            effects.extend(self.opened_at_launch(opened, now));
        }
        let warns = said.iter().any(|(_, warns)| *warns) || !connected.warnings.is_empty();
        let output = said
            .into_iter()
            .map(|(line, _)| line)
            .chain(connected.warnings)
            .collect::<Vec<_>>()
            .join("\n");
        let level = if warns {
            CommandLevel::Warning
        } else {
            CommandLevel::Success
        };
        self.show_answer(echo, output, level);
        // Under the answer, in the transcript that is on screen from now on.
        let returned: Vec<String> = [(messages, "queued message"), (commands, "waiting command")]
            .into_iter()
            .filter_map(|(count, what)| match count {
                0 => None,
                1 => Some(format!("a {what}")),
                many => Some(format!("{many} {what}s")),
            })
            .collect();
        if !returned.is_empty() {
            self.note_where_shown(format!(
                "Back in the composer: {}, meant for the connection before.",
                returned.join(" and ")
            ));
        }
        if first || moved {
            effects.extend(self.fetch_catalog());
        }
        effects
    }

    /// `/logout` answered: `Ok` says what was removed, and the session is
    /// disconnected now; `Err` says why nothing changed.
    pub fn signed_out(&mut self, result: Result<String, String>, now: Duration) -> Vec<Effect> {
        let Some(running) = self.linking.take() else {
            return Vec::new();
        };
        match result {
            Ok(said) => {
                self.phase = Phase::SignedOut;
                self.feed_down = false;
                self.origin.token = None;
                // No feed until a connection: what it misses meanwhile is
                // looked for when one is up.
                let lost = self.watch.feed_down();
                let mut effects = self.carry_watch(lost, now);
                // Typed while the file was written: nothing can send it now.
                effects.extend(self.steer(now, Steering::recall_asked));
                self.recall_commands();
                self.show_answer(&running.echo, said, CommandLevel::Success);
                effects
            }
            Err(reason) => {
                self.show_answer(&running.echo, reason, CommandLevel::Error);
                self.resume(now)
            }
        }
    }
}

/// A command of this client's out on its own work, as the bar names it.
pub(super) fn running(command: Owned, echo: &str) -> Running {
    Running {
        echo: echo.to_owned(),
        words: format!("/{}", command.spec().name),
    }
}

/// `/login`'s words, read as the Python client reads them: the address and
/// the user, either absent. `Err` is the answer.
fn login_args(words: &[String]) -> Result<(Option<String>, Option<String>), String> {
    let mut url = None;
    let mut user = None;
    let mut index = 0;
    while index < words.len() {
        let word = &words[index];
        if word == "--user-id" {
            let value = words.get(index + 1).ok_or(LOGIN_USAGE)?;
            user = Some(value.clone());
            index += 2;
            continue;
        }
        if let Some(value) = word.strip_prefix("--user-id=") {
            user = Some(value.to_owned());
        } else if word.starts_with("--") {
            // The option's name only: its value may be a token.
            let name = word.split_once('=').map_or(word.as_str(), |(name, _)| name);
            return Err(format!("There is no option {name}. {LOGIN_USAGE}"));
        } else if url.is_some() {
            return Err(LOGIN_USAGE.to_owned());
        } else {
            url = Some(word.clone());
        }
        index += 1;
    }
    let blank = |value: Option<String>| {
        value
            .map(|value| value.trim().to_owned())
            .filter(|value| !value.is_empty())
    };
    Ok((blank(url), blank(user)))
}

/// One of `/login`'s steps: a form of one text field, its row of keys
/// `keys`. What to type is [`Ask::instruction`].
fn local_form(label: &str, keys: &str, secret: bool) -> Form {
    let payload = json!({
        "version": 1,
        "title": "Login",
        // Never sent: Enter on this form is answered here.
        "submit": {"command": "login"},
        "footer_hint": keys,
        "tabs": [{
            "label": label,
            "fields": [{
                "kind": "text",
                "key": "value",
                "label": label,
                "secret": secret,
            }],
        }],
    });
    Form::local(&payload)
}
