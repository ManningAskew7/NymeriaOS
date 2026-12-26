//! Slash commands in the session: where a submitted line goes (PLAN 4.12),
//! the client's own commands, the forwarded ones, and what their results
//! bring.
//!
//! A forwarded line is sent exactly as typed (its ends trimmed), with the
//! thread it runs on. Commands run one at a time in the order they were
//! typed, also while a turn streams: a command does not go through the turn.
//! Its result becomes one transcript entry (the line, the output, the
//! level), once the state hints it carries are applied and the form it
//! carries is open. A line that may carry a secret is echoed, named on the
//! bar and kept out of the history by its command words only.

use std::time::Duration;

use nym_core::command::{
    Catalog, MAX_CATALOG_ENTRIES, Owned, Route, may_carry_secret, route, split_words,
};
use nym_core::form::Form;
use nym_core::hints::{self, Hint};
use nym_core::state::{CommandExchange, CommandLevel, Session};
use nym_core::steering::Message;
use nym_core::text::counted;
use nym_protocol::{CommandLevel as WireLevel, CommandOutcome, Overview};
use serde_json::Value;

use super::turn::keeps_running;
use super::{Arrival, Chat, Effect, KEY_HELP, Note, Opened, Phase, Unstarted, thread_exists};
use crate::chat::help;

/// A failed catalog fetch is tried again when the slash panel next shows an
/// empty catalog, at most this often.
const CATALOG_RETRY: Duration = Duration::from_secs(5);

/// A command line for the server. Its `Debug` leaves out a line that may
/// hold a secret, so no log or failed test prints one.
#[derive(Clone, PartialEq, Eq)]
pub struct CommandLine {
    text: String,
    /// The line may hold a secret: echoed by its words only, and never sent
    /// again as a chat message.
    secret: bool,
}

impl CommandLine {
    /// The line exactly as it is sent.
    pub fn as_str(&self) -> &str {
        &self.text
    }
}

impl std::fmt::Debug for CommandLine {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        if self.secret {
            f.write_str("CommandLine(<may hold a secret>)")
        } else {
            f.debug_tuple("CommandLine").field(&self.text).finish()
        }
    }
}

/// A command on its way: waiting, or out on the server.
#[derive(Clone, PartialEq, Eq)]
pub(in crate::chat) struct Pending {
    /// Sent exactly as is.
    line: CommandLine,
    /// What the transcript echoes above the output.
    echo: String,
    /// The words that name the command, never an argument: for the bar
    /// and the exit lines.
    pub(super) words: String,
    pub(super) origin: Origin,
}

/// The line as its own `Debug` shows it: never one that may hold a secret.
impl std::fmt::Debug for Pending {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("Pending")
            .field("line", &self.line)
            .field("echo", &self.echo)
            .field("origin", &self.origin)
            .finish_non_exhaustive()
    }
}

/// Where a command line came from.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum Origin {
    Typed,
    /// `/help` or `/help all ...`: this client's own commands are added to
    /// the server's listing.
    Help,
    /// The submit of the form with this number.
    Form(u64),
}

/// A thread a command's result switched to, while it loads.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(in crate::chat) struct Switching {
    pub(super) thread_id: String,
    label: Option<String>,
    /// The result that asked for it, shown once the switch has happened (on
    /// the thread it leads to) or failed (on the thread it came from).
    exchange: CommandExchange,
}

/// Where the catalog stands.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(in crate::chat) struct CatalogState {
    /// The identity and backend version of a catalog read from the disk
    /// cache at launch, to check once the backend has said who and which.
    cached: Option<(String, String)>,
    fetching: bool,
    /// The fetch out was sent for the connection before: its answer is
    /// dropped.
    stale: bool,
    /// Something changed the catalog while a fetch was out: fetch again
    /// once it answers.
    again: bool,
    /// When the last fetch failed, while no catalog has arrived since.
    failed_at: Option<Duration>,
    /// A catalog over [`MAX_CATALOG_ENTRIES`] was refused, and said so.
    refused: bool,
}

type Handler = fn(&mut Chat, &str, &str, Duration) -> Vec<Effect>;

/// The handler of each command this client owns.
fn handler(command: Owned) -> Handler {
    match command {
        Owned::Help => Chat::help,
        Owned::Cls => Chat::cls,
        Owned::Exit => Chat::exit_command,
        Owned::Redraw => Chat::redraw,
        Owned::Verbose => Chat::verbose,
        Owned::Details => Chat::details,
        Owned::Transcript => Chat::transcript,
        Owned::Theme => Chat::theme_command,
        Owned::Toolicon => Chat::toolicon,
        Owned::Statusbar => Chat::statusbar,
        Owned::Copy => Chat::copy,
        Owned::Login => Chat::login,
        Owned::Logout => Chat::logout,
        Owned::Reconnect => Chat::reconnect,
        Owned::AccountSwitch => Chat::account_switch,
        Owned::Export => Chat::export,
        Owned::Import => Chat::import,
        Owned::ArtifactsOpen => Chat::artifacts_open,
        Owned::ArtifactsDownload => Chat::artifacts_download,
        Owned::DoctorTerminal => Chat::doctor_terminal,
        Owned::DoctorApi => Chat::doctor_api,
        Owned::Retry => Chat::retry,
        Owned::Undo => Chat::undo,
    }
}

impl Chat {
    /// A line the composer submitted (`text`, as typed).
    pub(super) fn submit(&mut self, text: &str, now: Duration) -> Vec<Effect> {
        let line = text.trim();
        self.submit_refused = false;
        match route(line, &self.catalog) {
            Route::Message => match line.to_ascii_lowercase().as_str() {
                "exit" | "quit" | "q" => {
                    let mut effects = self.accept(text);
                    effects.extend(self.leave(now));
                    effects
                }
                "clear" => self.accepted(text, Effect::Clear),
                "help" => self.answer(text, KEY_HELP.to_owned(), CommandLevel::Info),
                _ => self.message(text, line, now),
            },
            Route::ChatStream => self.message(text, line, now),
            Route::Stop => {
                let mut effects = self.accept(text);
                effects.extend(self.request_stop(now));
                effects
            }
            Route::Owned { command, args } => handler(command)(self, args, text, now),
            Route::Forward => self.forward(text, line, Origin::Typed, now),
        }
    }

    /// The submit is taken: the composer lets the text go, and keeps it for
    /// Up and the history file unless it may carry a secret.
    pub(super) fn accept(&mut self, text: &str) -> Vec<Effect> {
        let remember = self.may_keep(text);
        if self.composer.finish_submit(text, remember) {
            vec![Effect::Remember(text.to_owned())]
        } else {
            Vec::new()
        }
    }

    /// The history rule: a line that may carry a secret is never kept, in
    /// memory or in the file, so Up does not find it.
    pub(super) fn may_keep(&self, text: &str) -> bool {
        !may_carry_secret(text, &self.catalog)
    }

    /// Keeps texts that came back and cannot go into the composer (or not
    /// be sent from it any more) for Up and the history file, except those
    /// [`Self::may_keep`] rules out and those there already.
    pub(super) fn keep_for_up(&mut self, texts: &[String]) -> Vec<Effect> {
        texts
            .iter()
            .filter(|text| !may_carry_secret(text, &self.catalog) && self.composer.remember(text))
            .map(|text| Effect::Remember(text.clone()))
            .collect()
    }

    fn accepted(&mut self, text: &str, effect: Effect) -> Vec<Effect> {
        let mut effects = self.accept(text);
        effects.push(effect);
        effects
    }

    /// A command of this client's answered on the spot: the line leaves the
    /// composer and `output` shows under its echo ([`Self::show_answer`]).
    pub(super) fn answer(
        &mut self,
        text: &str,
        output: String,
        level: CommandLevel,
    ) -> Vec<Effect> {
        let effects = self.accept(text);
        self.show_answer(text.trim(), output, level);
        effects
    }

    /// As [`Self::answer`], for a line that may hold what should not be
    /// kept (a token typed in the wrong place): it is not remembered, and
    /// the transcript echoes `echo` in its place.
    pub(super) fn answer_unkept(
        &mut self,
        text: &str,
        echo: &str,
        output: String,
        level: CommandLevel,
    ) -> Vec<Effect> {
        self.composer.finish_submit(text, false);
        self.show_answer(echo, output, level);
        Vec::new()
    }

    /// Whether this session's transcript is on screen: connected, or
    /// signed out after it was.
    pub(super) fn shows_transcript(&self) -> bool {
        matches!(self.phase, Phase::Ready | Phase::SignedOut)
    }

    /// A command exchange in the transcript; before the connection, the
    /// output alone as a launch note, printed above the welcome and outside
    /// the transcript (which the thread's history replaces once connected).
    pub(super) fn show_answer(&mut self, line: &str, output: String, level: CommandLevel) {
        if self.shows_transcript() {
            self.session.command(CommandExchange {
                line: line.to_owned(),
                output,
                level,
                notes: Vec::new(),
            });
        } else {
            self.push_note(Note::Answer { output, level });
        }
    }

    /// The arguments of a command of this client's as words, read as the
    /// Python client reads its own commands (`shlex.split`, so quotes group
    /// words). Arguments that cannot be read are answered here: `Err`
    /// carries what the submit did.
    pub(super) fn words(&mut self, args: &str, text: &str) -> Result<Vec<String>, Vec<Effect>> {
        split_words(args).map_err(|error| self.answer(text, error, CommandLevel::Error))
    }

    /// `/help`: this client's card for one of its own commands; else the
    /// server's cards, with this client's commands added to the listings,
    /// or, with no connection, the same made from the catalog at hand.
    fn help(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        let line = text.trim();
        if let Some(command) = self.owned_named(args) {
            let card = help::card(command);
            return self.answer(text, card, CommandLevel::Info);
        }
        if self.phase != Phase::Ready {
            // The server's cards cannot be had: what the catalog at hand
            // says, or the keys at least.
            if !self.catalog.is_empty() {
                let listing = help::from_catalog(&self.catalog, args);
                return self.answer(text, listing, CommandLevel::Info);
            }
            return self.answer(text, KEY_HELP.to_owned(), CommandLevel::Info);
        }
        let listing = args
            .split_whitespace()
            .next()
            .is_none_or(|word| word.eq_ignore_ascii_case("all"));
        let origin = if listing { Origin::Help } else { Origin::Typed };
        self.forward(text, line, origin, now)
    }

    /// The command of this client's that `/help`'s arguments name (`theme`,
    /// `/theme set`, `acct su`). `/help` itself is the server's.
    fn owned_named(&self, args: &str) -> Option<Owned> {
        let name = args.trim().trim_start_matches('/');
        if name.is_empty() {
            return None;
        }
        match route(&format!("/{name}"), &self.catalog) {
            Route::Owned { command, .. } if command != Owned::Help => Some(command),
            _ => None,
        }
    }

    fn cls(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        self.without_arguments(Owned::Cls, args, text, now, Effect::Clear)
    }

    fn exit_command(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        if !args.is_empty() {
            self.warn(&format!("Usage: {}", Owned::Exit.spec().usage), now);
            return Vec::new();
        }
        let mut effects = self.accept(text);
        effects.extend(self.leave(now));
        effects
    }

    fn redraw(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        self.without_arguments(Owned::Redraw, args, text, now, Effect::Replay)
    }

    /// A command that takes no arguments; with some it is a usage error and
    /// the text stays for correcting.
    fn without_arguments(
        &mut self,
        command: Owned,
        args: &str,
        text: &str,
        now: Duration,
        effect: Effect,
    ) -> Vec<Effect> {
        if !args.is_empty() {
            self.warn(&format!("Usage: {}", command.spec().usage), now);
            return Vec::new();
        }
        self.accepted(text, effect)
    }

    /// `/verbose [on|off|status]`.
    fn verbose(&mut self, args: &str, text: &str, now: Duration) -> Vec<Effect> {
        let choice = match args.to_ascii_lowercase().as_str() {
            "" | "status" => None,
            "on" => Some(true),
            "off" => Some(false),
            _ => {
                self.warn("Usage: /verbose [on|off|status]", now);
                return Vec::new();
            }
        };
        if let Some(verbose) = choice {
            self.options.verbose = verbose;
        }
        let said = if self.options.verbose {
            "Verbose is on: thinking is shown in full."
        } else {
            "Verbose is off: thinking is shown as a preview line."
        };
        self.answer(text, said.to_owned(), CommandLevel::Info)
    }

    /// A line for the server: it runs once nothing else is out.
    pub(super) fn forward(
        &mut self,
        text: &str,
        line: &str,
        origin: Origin,
        now: Duration,
    ) -> Vec<Effect> {
        if self.cannot_send(now) {
            return Vec::new();
        }
        let mut effects = self.accept(text);
        let pending = self.pending(line, origin, false);
        self.commands.push_back(pending);
        effects.extend(self.next_command());
        effects
    }

    /// `line` as a command on its way. `secret`: it holds a value typed in
    /// a secret form step.
    pub(super) fn pending(&self, line: &str, origin: Origin, secret: bool) -> Pending {
        let secret = secret || may_carry_secret(line, &self.catalog);
        let words = command_words(line, &self.catalog);
        Pending {
            echo: if secret {
                words.clone()
            } else {
                line.to_owned()
            },
            line: CommandLine {
                text: line.to_owned(),
                secret,
            },
            words,
            origin,
        }
    }

    /// Sends the oldest waiting command when nothing stands in the way:
    /// connected, no command out, no thread switch loading, no message's
    /// files being checked, no `/retry` or `/undo` under way (a command
    /// could change the thread beneath it).
    pub(super) fn next_command(&mut self) -> Vec<Effect> {
        if self.phase != Phase::Ready
            || self.command_out.is_some()
            || self.switching.is_some()
            || self.linking.is_some()
            || self.asking()
            || self.checking.is_some()
            || self.rewinding.is_some()
        {
            return Vec::new();
        }
        let Some(pending) = self.commands.pop_front() else {
            return Vec::new();
        };
        let thread_id = self.command_thread();
        let line = pending.line.clone();
        self.command_out = Some(pending);
        vec![Effect::Execute { line, thread_id }]
    }

    /// Typed commands that waited go back into the composer (a launch that
    /// cannot connect, before any form could open); returns how many.
    pub(super) fn recall_commands(&mut self) -> usize {
        let lines: Vec<String> = self
            .commands
            .drain(..)
            .map(|pending| pending.line.text)
            .collect();
        self.hand_back(&lines);
        lines.len()
    }

    /// The words of the command the server is running, if one is out.
    pub fn command_running(&self) -> Option<&str> {
        self.command_out.as_ref().map(|out| out.words.as_str())
    }

    /// Commands typed and not yet sent.
    pub fn commands_waiting(&self) -> usize {
        self.commands.len()
    }

    /// The server answered the command that was out (`Err`: the call
    /// itself failed, with why).
    pub fn command_done(
        &mut self,
        result: Result<CommandOutcome, String>,
        now: Duration,
    ) -> Vec<Effect> {
        let Some(pending) = self.command_out.take() else {
            return Vec::new();
        };
        if result.is_ok() {
            self.failing = false;
        }
        let mut effects = match result {
            Err(reason) => {
                self.close_form_of(pending.origin);
                self.session.command(CommandExchange {
                    line: pending.echo,
                    output: format!("The command could not be run: {reason}"),
                    level: CommandLevel::Error,
                    notes: Vec::new(),
                });
                Vec::new()
            }
            // The server says the line runs inside a turn (D79): it goes
            // again as a chat message, once. Never one that may hold a
            // secret: a message is kept in the thread's history.
            Ok(outcome) if outcome.runs_as_chat() && !pending.line.secret => {
                self.close_form_of(pending.origin);
                self.submit_message(Message::new(&pending.line.text), Vec::new(), now)
            }
            Ok(outcome) => self.result(pending, &outcome, now),
        };
        effects.extend(self.next_command());
        self.open_waiting_prompt(now);
        effects
    }

    /// A result the server gave: its state hints, then its form, then its
    /// output as a transcript entry.
    fn result(&mut self, pending: Pending, outcome: &CommandOutcome, now: Duration) -> Vec<Effect> {
        let mut effects = Vec::new();
        let mut level = level(&outcome.level);
        if !outcome.success && level == CommandLevel::Info {
            level = CommandLevel::Error;
        }
        let mut output = outcome.markdown.trim().to_owned();
        if output.is_empty() {
            output = if outcome.success {
                "Done."
            } else {
                "Command returned no output."
            }
            .to_owned();
        } else if pending.origin == Origin::Help && outcome.success {
            output = help::merge(&output);
        }
        let mut switch = None;
        let mut form = None;
        // A result's data is read only when it succeeded, as the Python
        // client reads it.
        if outcome.success {
            let state = outcome.data.get("state").unwrap_or(&Value::Null);
            for hint in hints::from_state(state) {
                if let Some(target) = self.hint(hint, &mut effects) {
                    switch = Some(target);
                }
            }
            // Any command may have written to the thread this session will
            // claim, or changed the defaults it starts with.
            if self.thread.is_none()
                && switch.is_none()
                && let Some(thread_id) = self.new_thread.clone()
            {
                // It reads all a poll would but the latency.
                self.poll_later(now);
                self.unstarted_reads += 1;
                effects.push(Effect::ReadUnstarted {
                    thread_id,
                    number: self.unstarted_reads,
                });
            } else if switch.is_none() {
                // Few commands hint at what they changed, and one that ran
                // during a turn is not in that turn's figures.
                self.poll_soon(now);
            }
            form = outcome.data.get("form").and_then(Form::from_payload);
            if outcome.command.trim().to_lowercase().starts_with("alias") {
                // The user's aliases changed: the panel and the routing
                // learn them now, not at the next launch.
                effects.extend(self.fetch_catalog());
            }
        }
        let answers_open_form = matches!(
            pending.origin,
            Origin::Form(id) if self.form.as_ref().is_some_and(|open| open.id == id)
        );
        match form {
            // A chain goes on only while its form is open: one closed while
            // its step was out stays closed, and the output says the rest.
            Some(_) if matches!(pending.origin, Origin::Form(_)) && !answers_open_form => {}
            Some(form) => {
                // A step's notes say what it did; the markdown repeats the
                // rail the panel shows.
                if !form.notes().is_empty() {
                    output = form.notes().join("\n");
                }
                self.open_form(form, answers_open_form);
            }
            None if answers_open_form => {
                self.close_form();
            }
            None => {}
        }
        let exchange = CommandExchange {
            line: pending.echo,
            output,
            level,
            notes: Vec::new(),
        };
        match switch {
            Some((thread_id, label)) => {
                effects.extend(self.switch_to(thread_id, label, exchange));
            }
            None => {
                self.session.command(exchange);
            }
        }
        effects
    }

    /// Applies one state hint; a thread switch is handed back to the caller.
    /// Every other hint is about the thread it ran on: before the first
    /// message, the one this session will claim. That one may still not
    /// exist (`/think high` hints for the default too), which the read that
    /// follows settles ([`Self::unstarted_read`]).
    fn hint(&mut self, hint: Hint, effects: &mut Vec<Effect>) -> Option<(String, Option<String>)> {
        if let Hint::SwitchThread { thread_id, label } = hint {
            return Some((thread_id, label));
        }
        if self.thread.is_none() {
            self.new_thread_written = true;
        }
        match hint {
            Hint::SwitchThread { .. } => {}
            Hint::Model(model) => self.model_hint = Some(model),
            Hint::Reasoning { enabled, effort } => {
                // As `/think` labels the setting in the bar.
                let effort = effort.trim();
                self.reasoning_hint = Some(enabled.then(|| {
                    if effort.is_empty() {
                        "think on".to_owned()
                    } else {
                        format!("think {effort}")
                    }
                }));
            }
            Hint::ThreadLabel(label) => self.title = Some(label),
            Hint::ThreadMetadataUpdated => self.refresh_overview(false, effects),
            Hint::ThreadContextUpdated => self.refresh_overview(true, effects),
        }
        None
    }

    /// Asks for the open thread's overview again; one read serves both
    /// refresh hints.
    fn refresh_overview(&self, context: bool, effects: &mut Vec<Effect>) {
        let Some(thread) = &self.thread else {
            return;
        };
        for effect in effects.iter_mut() {
            if let Effect::RefreshOverview {
                context: wanted, ..
            } = effect
            {
                *wanted |= context;
                return;
            }
        }
        effects.push(Effect::RefreshOverview {
            thread_id: thread.id.clone(),
            context,
        });
    }

    /// The overview asked for by a refresh hint arrived. True when the
    /// screen changed.
    pub fn overview_refreshed(
        &mut self,
        thread_id: &str,
        context: bool,
        result: Result<Overview, String>,
    ) -> bool {
        let open = self.thread.as_ref().map(|thread| thread.id.as_str());
        let Ok(overview) = result else {
            return false;
        };
        if open != Some(thread_id) {
            return false;
        }
        self.overview = Some(Ok(overview));
        if context {
            // The figures the last turn reported are stale now (a clear, a
            // prune): the overview's are the thread's.
            self.session.context_stats.clear();
        }
        true
    }

    /// What is said of the session's thread before it starts was read again.
    /// True when the screen changed. A thread that was written to has a
    /// panel of its own; else the account's stands.
    pub fn unstarted_read(&mut self, thread_id: &str, number: u64, read: Unstarted) -> bool {
        // The first message has made it a thread, the session moved on, or
        // a later command's read says more.
        if self.thread.is_some()
            || self.new_thread.as_deref() != Some(thread_id)
            || self.unstarted_reads != number
        {
            return false;
        }
        if let Some(exists) = read.thread.as_ref().and_then(thread_exists) {
            self.new_thread_written = exists;
        }
        // A read that failed says nothing new.
        let thread = read.thread.filter(|_| self.new_thread_written);
        let account = read.account.filter(Result::is_ok);
        let changed = thread.is_some() || account.is_some();
        if changed {
            self.hints_settled();
        }
        if let Some(overview) = thread {
            self.overview = Some(Ok(overview));
        } else if let Some(account) = account {
            self.account = Some(account);
        }
        changed
    }

    /// A result asked to open another thread: it is read. Nothing else is
    /// sent until it is open (or failed to open), and nothing is typed for
    /// it meanwhile; what waited for this one comes back once it is open.
    /// The thread already open is not opened again while a turn runs or
    /// what one left is settled: that would let the turn go.
    pub(super) fn switch_to(
        &mut self,
        thread_id: String,
        label: Option<String>,
        mut exchange: CommandExchange,
    ) -> Vec<Effect> {
        let open = self.thread.as_ref().map(|thread| thread.id.as_str());
        if open.or(self.new_thread.as_deref()) == Some(thread_id.as_str())
            && (self.busy.is_some() || self.steering.busy())
        {
            exchange
                .notes
                .push(format!("Thread {thread_id} is already open."));
            self.session.command(exchange);
            return Vec::new();
        }
        self.switching = Some(Switching {
            thread_id: thread_id.clone(),
            label,
            exchange,
        });
        vec![Effect::OpenThread { thread_id }]
    }

    /// The thread a switch asked for was read (`Err`: why not). On success
    /// it is the session's thread: its history on screen, named in the
    /// bar, where the next message goes. A form open on the thread left
    /// closes. A turn this session was running there goes on on the server,
    /// let go at once when it has reached it, else once it does (nothing is
    /// sent until then, so its request is never cut short); so do messages
    /// sent into it (D106), and what waited for it comes back (D95). The
    /// switch's command and what it says are printed above the thread's
    /// history, and a turn running there is drawn under it, steered and
    /// stopped on that thread. On failure the session stays where it was and
    /// says why.
    pub fn thread_opened(&mut self, result: Result<Opened, String>, now: Duration) -> Vec<Effect> {
        let Some(switching) = self.switching.take() else {
            return Vec::new();
        };
        let mut effects = Vec::new();
        match result {
            Ok(mut opened) => {
                let left = self.busy.take();
                if opened.thread.title.trim().is_empty()
                    && let Some(label) = &switching.label
                {
                    opened.thread.title.clone_from(label);
                }
                let thread_id = opened.thread.id.clone();
                self.thread = Some(opened.thread);
                self.overview = Some(opened.overview);
                self.title = None;
                self.hints_settled();
                self.claiming = None;
                if matches!(&self.notice, Some(timed) if timed.until.is_none()) {
                    self.notice = None;
                }
                // The new screen starts with the switch itself, its history
                // drawn under it.
                self.session = Session::new(Some(thread_id.clone()));
                self.session.command(switching.exchange);
                // A prompt's form it closes was the thread left's: opening
                // the thread forgets that prompt.
                self.dismiss_form();
                match left {
                    Some(left) if left.sent => {
                        effects.push(Effect::Release(left.id));
                        self.note_where_shown(keeps_running(&left.thread_id));
                    }
                    Some(left) => self.left_turn = Some(left),
                    None => {}
                }
                effects.extend(self.open_thread(
                    &thread_id,
                    opened.history,
                    opened.status,
                    Arrival::Switch,
                    now,
                ));
                effects.push(Effect::NewThread);
                effects.extend(self.release(now));
            }
            Err(reason) => {
                self.session.command(switching.exchange);
                self.session.command(CommandExchange {
                    output: format!(
                        "Could not switch to thread {}, so this one stays open: {reason}",
                        switching.thread_id
                    ),
                    level: CommandLevel::Error,
                    ..CommandExchange::default()
                });
                // What waits was typed for this thread, which stays.
                effects.extend(self.release(now));
            }
        }
        effects.extend(self.next_command());
        effects.extend(self.leave_once_answered());
        self.open_waiting_prompt(now);
        effects
    }

    /// The catalog entries read from the disk cache at launch, fetched as
    /// `identity` from a backend at `version`. More than
    /// [`MAX_CATALOG_ENTRIES`] are left unread, as a fetched catalog that
    /// large is.
    pub fn use_cached_catalog(&mut self, entries: &[Value], identity: &str, version: &str) {
        if entries.len() > MAX_CATALOG_ENTRIES {
            return;
        }
        self.catalog = Catalog::new(entries);
        self.catalog_state.cached = Some((identity.to_owned(), version.to_owned()));
    }

    /// Connected as `identity` to a backend at `version`: a cached catalog
    /// of another identity or version is not this session's (it could list
    /// commands this account may not run).
    pub(super) fn catalog_connected(&mut self, identity: &str, version: &str) {
        if let Some((cached_identity, cached_version)) = self.catalog_state.cached.take()
            && (cached_identity != identity || cached_version != version)
        {
            self.catalog = Catalog::default();
        }
    }

    /// The connection moved: the catalog held was another identity's, and
    /// a fetch still out answers for it.
    pub(super) fn catalog_moved(&mut self) {
        self.catalog = Catalog::default();
        let fetching = self.catalog_state.fetching;
        self.catalog_state = CatalogState {
            fetching,
            stale: fetching,
            ..CatalogState::default()
        };
    }

    /// Asks for the catalog, or for another fetch after the one out.
    pub(super) fn fetch_catalog(&mut self) -> Vec<Effect> {
        if self.catalog_state.fetching {
            self.catalog_state.again = true;
            return Vec::new();
        }
        self.catalog_state.fetching = true;
        vec![Effect::FetchCatalog]
    }

    /// The fetch answered with the catalog's entries (`Err`: it failed, the
    /// catalog held stays, and the slash panel asks again later). A catalog
    /// of more than [`MAX_CATALOG_ENTRIES`] entries is refused as a failure
    /// would be, said once, and not asked for again. Returns what to do
    /// next and whether the screen changed: only an open slash panel shows
    /// the catalog, so an idle session repaints nothing.
    pub fn catalog_fetched(
        &mut self,
        answer: Result<Vec<Value>, String>,
        now: Duration,
    ) -> (Vec<Effect>, bool) {
        self.catalog_state.fetching = false;
        let mut effects = Vec::new();
        let mut shown = false;
        match answer {
            _ if std::mem::take(&mut self.catalog_state.stale) => {}
            Ok(entries) if entries.len() > MAX_CATALOG_ENTRIES => {
                self.catalog_state.failed_at = None;
                if !std::mem::replace(&mut self.catalog_state.refused, true) {
                    self.warn(
                        &format!(
                            "The backend listed {}, more than nym reads. The list that / opens \
                             holds nym's own.",
                            counted(entries.len(), "command", "commands")
                        ),
                        now,
                    );
                    shown = true;
                }
            }
            Ok(entries) => {
                self.catalog_state.failed_at = None;
                self.catalog = Catalog::new(&entries);
                shown = self.form.is_none() && self.composer.text().starts_with('/');
                effects.push(Effect::SaveCatalog(entries));
            }
            Err(_) => self.catalog_state.failed_at = Some(now),
        }
        if std::mem::take(&mut self.catalog_state.again) {
            effects.extend(self.fetch_catalog());
        }
        (effects, shown)
    }

    /// A fetch that failed is asked again once the slash panel shows an
    /// empty catalog, at most every [`CATALOG_RETRY`].
    pub(super) fn retry_catalog(&mut self, now: Duration) -> Vec<Effect> {
        let state = &self.catalog_state;
        let due = state
            .failed_at
            .is_some_and(|failed| now.saturating_sub(failed) >= CATALOG_RETRY);
        if !due || state.fetching || !self.catalog.is_empty() || !self.panel_open() {
            return Vec::new();
        }
        self.catalog_state.failed_at = Some(now);
        self.fetch_catalog()
    }
}

/// The result's level as the transcript draws it.
fn level(level: &WireLevel) -> CommandLevel {
    match level {
        WireLevel::Info => CommandLevel::Info,
        WireLevel::Success => CommandLevel::Success,
        WireLevel::Warning => CommandLevel::Warning,
        WireLevel::Error => CommandLevel::Error,
        WireLevel::Other(text) => CommandLevel::from_wire(text),
    }
}

/// The words of `line` that name its command, as typed: the first word,
/// and the subcommand words after it that the catalog resolves. Never an
/// argument: `/auth set K7Q2 value` gives `/auth set`, `/title new name`
/// gives `/title`, a word the catalog does not know gives that word.
pub(super) fn command_words(line: &str, catalog: &Catalog) -> String {
    let line = line.trim();
    let mut ends = Vec::new();
    let mut in_word = false;
    for (index, character) in line.char_indices() {
        let space = character.is_whitespace();
        if in_word && space {
            ends.push(index);
        }
        in_word = !space;
    }
    if in_word {
        ends.push(line.len());
    }
    let first = ends.first().map_or(line, |&end| &line[..end]);
    let Some(target) = catalog.lookup(line) else {
        return first.to_owned();
    };
    ends.iter()
        .map(|&end| &line[..end])
        .find(|prefix| {
            catalog
                .lookup(prefix)
                .is_some_and(|found| std::ptr::eq(found, target))
        })
        .unwrap_or(first)
        .to_owned()
}
