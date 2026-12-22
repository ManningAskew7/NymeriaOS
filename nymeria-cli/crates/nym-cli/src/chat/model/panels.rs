//! The two panels under the composer that take some of its keys: the slash
//! panel (the commands a draft starting with `/` matches) and an open form
//! (a command's question). One shows at a time: a form hides the slash
//! panel.
//!
//! The composer stays the only place text is typed. With the slash panel
//! up, Up and Down move its selection, Tab writes the selected row in,
//! Enter runs what was typed when it is a command's exact spelling (else
//! the selected row, or writes in one that needs arguments), and Escape
//! closes it until the draft changes. With a form open the composer's text
//! is the form's filter or value (a prompt's form takes none): the chat
//! draft is put aside when the form opens and comes back when it closes,
//! its caret where it was, with whatever was handed back while it was open;
//! a secret step is masked, and nothing typed in any step reaches the
//! history.

use std::time::Duration;

use nym_core::command::{Enter, OnEnter, usage_hint};
use nym_core::composer::{Action, Context, Draft, Outcome as KeyOutcome};
use nym_core::form::{Form, Input, Submit};
use nym_core::prompt::Prompt;
use nym_core::state::{CommandExchange, CommandLevel};
use nym_render::form_panel::{FormBody, FormFilter, FormList, FormOptionView, FormText, FormView};
use nym_render::slash_panel::{MarkerKind, SlashPanelView, SlashRow};

use super::commands::Origin;
use super::link::Ask;
use super::{Chat, Effect};

/// A form on screen.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(in crate::chat) struct OpenForm {
    pub(super) form: Form,
    /// Its number, so the result of its submit knows it is still open.
    pub(super) id: u64,
    /// The chat draft put aside when the form (or the chain it belongs to)
    /// opened.
    stash: Draft,
    /// A question of this client's own: what is typed never goes to the
    /// server as a command.
    pub(super) local: Option<Local>,
    /// A later step of a chain: the step before it was sent.
    later: bool,
}

/// A question of this client's own.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum Local {
    /// `/login`'s address or token.
    Login(Ask),
    /// Leaving while a turn runs (`model/leave.rs`): `returned` is what
    /// came back while it is open, kept if the session leaves.
    Leave { returned: Vec<String> },
    /// `/undo` without `--yes` (`model/rewind.rs`): `echo` is the line the
    /// answer is shown under, `message_id` the message the question quotes.
    Undo { echo: String, message_id: String },
    /// A prompt a turn waits on (`model/prompts.rs`), its form opened at
    /// `opened` (the session's clock), from when Enter is counted.
    Prompt { prompt: Prompt, opened: Duration },
}

impl OpenForm {
    /// `texts` join the chat draft put aside, as the composer joins what it
    /// is handed back.
    pub(super) fn hand_back(&mut self, texts: &[String]) {
        self.stash.restore(texts);
        if let Some(Local::Leave { returned }) = &mut self.local {
            returned.extend(
                texts
                    .iter()
                    .map(|text| text.trim())
                    .filter(|text| !text.is_empty())
                    .map(str::to_owned),
            );
        }
    }
}

impl Chat {
    /// The form on screen.
    pub fn form(&self) -> Option<&Form> {
        self.form.as_ref().map(|open| &open.form)
    }

    /// The number of the form on screen.
    pub(super) fn form_id(&self) -> Option<u64> {
        self.form.as_ref().map(|open| open.id)
    }

    /// Text typed into the chat draft that reached it only after the open
    /// form put it aside (keys the paste detector held): it joins the
    /// draft where it was typed, at the caret.
    pub(super) fn join_put_aside(&mut self, text: &str) {
        if let Some(open) = &mut self.form {
            open.stash.insert(text);
        }
    }

    /// Whether the slash panel is up.
    pub(super) fn panel_open(&mut self) -> bool {
        self.form.is_none()
            && self
                .panel
                .view(self.composer.text(), &self.catalog)
                .is_some()
    }

    /// The command's argument hint after an exact spelling, drawn as ghost
    /// text no key accepts; empty when there is none to show (a form is
    /// open, the caret is not at the end).
    pub fn usage_hint(&self) -> &str {
        let text = self.composer.text();
        if self.form.is_some() || self.composer.caret() != text.len() {
            return "";
        }
        usage_hint(text, &self.catalog)
    }

    /// A key the slash panel takes, when it is up: `None` leaves the key to
    /// the composer.
    pub(super) fn panel_key(&mut self, action: &Action, now: Duration) -> Option<Vec<Effect>> {
        // The panel's keys only while the composer is plain editing.
        if !self.composer.text().starts_with('/')
            || self.composer.search_status().is_some()
            || self.composer.completion_menu().is_some()
        {
            return None;
        }
        let draft = self.composer.text().to_owned();
        match action {
            // A recalled entry that spells a command shows the panel too,
            // but there the arrows keep walking the history.
            Action::Up | Action::Down if !self.composer.browsing_history() => {
                let delta = if *action == Action::Up { -1 } else { 1 };
                self.panel.step(&draft, &self.catalog, delta).then(Vec::new)
            }
            Action::Complete => {
                let text = self.panel.tab(&draft, &self.catalog)?;
                self.composer.set_text(&text);
                Some(Vec::new())
            }
            Action::Enter => match self.panel.enter(&draft, &self.catalog)? {
                Enter::Fill(text) => {
                    self.composer.set_text(&text);
                    Some(Vec::new())
                }
                Enter::Send(line) => {
                    if line != draft {
                        self.composer.set_text(&line);
                    }
                    let text = self.composer.text().to_owned();
                    Some(self.submit(&text, now))
                }
            },
            // Closes the panel and stops nothing.
            Action::Escape => self.panel.dismiss(&draft).then(Vec::new),
            _ => None,
        }
    }

    /// A key while a form is open.
    pub(super) fn form_key(
        &mut self,
        action: Action,
        context: &Context,
        now: Duration,
    ) -> Vec<Effect> {
        let Some(open) = &mut self.form else {
            return Vec::new();
        };
        let leave = matches!(open.local, Some(Local::Leave { .. }));
        if let Some(Local::Prompt { prompt, opened }) = &mut open.local {
            // Only the keys the form names choose and answer: it takes no
            // text, so nothing typed can pick a row, and none is lost from
            // the draft it put aside.
            return match action {
                Action::Escape | Action::Abort => {
                    let prompt = prompt.clone();
                    self.close_form();
                    self.prompt_left(&prompt, now);
                    Vec::new()
                }
                Action::Enter => self.answer_prompt(now),
                Action::Up | Action::Down => {
                    open.form
                        .move_selection(if action == Action::Up { -1 } else { 1 });
                    Vec::new()
                }
                // As on a busy form: leaving, redrawing and stopping the
                // turn still work, and none of them answers.
                Action::Interrupt | Action::DeleteOrExit | Action::Redraw => {
                    let outcome = self.composer.apply(action, context);
                    self.outcome(outcome, now)
                }
                Action::None => Vec::new(),
                // A line is being typed: the Enter that ends it is not an
                // answer either.
                _ => {
                    *opened = now;
                    Vec::new()
                }
            };
        }
        // Ctrl+C on the question about leaving is "stay", not a stop.
        if matches!(action, Action::Escape | Action::Abort)
            || (leave && action == Action::Interrupt)
        {
            let local = open.local.is_some();
            self.dismiss_form();
            return if local { self.resume(now) } else { Vec::new() };
        }
        match (&open.local, &action) {
            (Some(Local::Login(_)), Action::Enter) => return self.answer_ask(now),
            (Some(Local::Leave { .. }), Action::Enter) => return self.answer_leave(now),
            (Some(Local::Undo { .. }), Action::Enter) => return self.answer_undo(),
            _ => {}
        }
        if open.form.is_busy() {
            // Frozen until the step's answer arrives: only leaving,
            // redrawing and stopping a turn still work.
            return match action {
                Action::Interrupt | Action::DeleteOrExit | Action::Redraw => {
                    let outcome = self.composer.apply(action, context);
                    self.outcome(outcome, now)
                }
                _ => Vec::new(),
            };
        }
        let several_tabs = open.form.tabs().len() > 1;
        let caret = self.composer.caret();
        let at_end = caret == self.composer.text().len();
        let list = open.form.list().map(|list| list.multiple);
        let tab = match action {
            Action::Enter => return self.submit_form(),
            Action::Up | Action::Down if list.is_some() => {
                open.form
                    .move_selection(if action == Action::Up { -1 } else { 1 });
                return Vec::new();
            }
            Action::Insert(' ') if list == Some(true) => {
                open.form.toggle();
                return Vec::new();
            }
            Action::Left if several_tabs && caret == 0 => Some(-1),
            Action::Right if several_tabs && at_end => Some(1),
            Action::Complete if several_tabs => Some(1),
            Action::CompletePrev if several_tabs => Some(-1),
            _ => None,
        };
        if let Some(delta) = tab {
            if let Some(draft) = open.form.move_tab(delta, self.composer.text()) {
                // Nothing to undo: a secret step's value leaves no trace.
                self.composer.load(&draft);
            }
            return Vec::new();
        }
        let outcome = self.composer.apply(action, context);
        if let Some(open) = &mut self.form {
            open.form.set_input(self.composer.text());
        }
        match outcome {
            // Neither the editor nor a path completion fills a form's step.
            KeyOutcome::OpenEditor | KeyOutcome::Complete(_) | KeyOutcome::Submit(_) => Vec::new(),
            other => self.outcome(other, now),
        }
    }

    /// Enter on a form: its command goes down the forward path, never into
    /// the history.
    fn submit_form(&mut self) -> Vec<Effect> {
        let Some(open) = &mut self.form else {
            return Vec::new();
        };
        let secret = open.form.is_secret();
        let id = open.id;
        match open.form.submit(self.composer.text()) {
            Submit::Send(line) => {
                self.composer.load("");
                let pending = self.pending(&line, Origin::Form(id), secret);
                self.commands.push_back(pending);
                self.next_command()
            }
            Submit::Close => {
                self.close_form();
                Vec::new()
            }
            Submit::Busy => Vec::new(),
        }
    }

    /// Escape or Ctrl+G (or a switch to another thread): the form closes
    /// and nothing more is sent. A step waiting behind another command is
    /// dropped; one the backend has goes on there. The transcript says so
    /// only when there is something to say: a step was submitted, or the
    /// user had begun to fill the form in. A menu opened to look at closes
    /// without a word.
    pub(super) fn dismiss_form(&mut self) {
        let Some(open) = self.close_form() else {
            return;
        };
        match open.local {
            Some(Local::Login(ask)) => {
                self.ask_cancelled(&ask);
                return;
            }
            // Staying needs no note.
            Some(Local::Leave { .. }) => return,
            Some(Local::Undo { echo, .. }) => {
                self.show_answer(&echo, "Nothing was removed.".to_owned(), CommandLevel::Info);
                return;
            }
            // Another question needs the screen, or its thread is left: it
            // waits again (a switch then lets it go with its thread).
            Some(Local::Prompt { prompt, .. }) => {
                self.prompt_put_back(prompt);
                return;
            }
            None => {}
        }
        let origin = Origin::Form(open.id);
        self.commands.retain(|pending| pending.origin != origin);
        let sent = self
            .command_out
            .as_ref()
            .is_some_and(|out| out.origin == origin);
        let note = if sent {
            "Closed. The step already sent finishes on the backend."
        } else if !(open.form.is_busy() || open.form.is_started()) {
            return;
        } else if open.later {
            "Closed. This step was not sent."
        } else {
            "Closed. Nothing was sent."
        };
        self.session.command(CommandExchange::note(note));
    }

    /// Opens a command's `form`, or puts it in place of the open one.
    /// `later`: it is a chain's next step, the one before it sent; the chat
    /// draft the chain put aside stays there.
    pub(super) fn open_form(&mut self, form: Form, later: bool) {
        self.open_form_asking(form, None);
        if let Some(open) = &mut self.form {
            open.later = later;
        }
    }

    /// Opens `form`, for a question of this client's own when `local`. A
    /// prompt's form it replaces waits to open again.
    pub(super) fn open_form_asking(&mut self, form: Form, local: Option<Local>) {
        let stash = match self.form.take() {
            Some(open) => {
                if let Some(Local::Prompt { prompt, .. }) = open.local {
                    self.prompt_put_back(prompt);
                }
                open.stash
            }
            None => self.composer.draft(),
        };
        self.composer.load("");
        self.forms_opened += 1;
        self.form = Some(OpenForm {
            form,
            id: self.forms_opened,
            stash,
            local,
            later: false,
        });
    }

    /// Whether the chat draft can take a text in its place: the composer's,
    /// or, while a form has the composer, the one it put aside. Not while
    /// keys typed into it are held to see whether they are a paste, nor
    /// while a history walk or a search is over it: both would go on in
    /// the text.
    pub(super) fn draft_is_blank(&self) -> bool {
        let holding = self.bursts.deadline().is_some();
        match &self.form {
            Some(open) => open.stash.is_blank() && !(holding && self.held_in.is_none()),
            None => {
                !holding
                    && !self.composer.browsing_history()
                    && self.composer.search_status().is_none()
                    && self.composer.text().trim().is_empty()
            }
        }
    }

    /// Puts `text` in place of the chat draft: the composer's, or, while a
    /// form has the composer, the one it put aside. A form's own field is
    /// never touched.
    pub(super) fn set_draft(&mut self, text: &str) {
        match &mut self.form {
            Some(open) => open.stash = Draft::new(text),
            None => self.composer.set_text(text),
        }
    }

    /// Closes the open form: the step's value goes and the chat draft comes
    /// back, its caret where it was, with nothing to undo.
    pub(super) fn close_form(&mut self) -> Option<OpenForm> {
        let open = self.form.take()?;
        self.composer.take_back(&open.stash);
        Some(open)
    }

    /// Closes the form a command came from, when it is still open.
    pub(super) fn close_form_of(&mut self, origin: Origin) {
        if let Origin::Form(id) = origin
            && self.form.as_ref().is_some_and(|open| open.id == id)
        {
            self.close_form();
        }
    }

    /// The slash panel's rows as the renderer draws them, or `None` when it
    /// is not up.
    pub fn slash_panel(&mut self) -> Option<SlashPanelView> {
        if self.form.is_some() {
            return None;
        }
        let draft = self.composer.text();
        let enter = self.panel.enter(draft, &self.catalog);
        let view = self.panel.view(draft, &self.catalog)?;
        // During a history search the keys are the search's.
        let searching = self.composer.search_status().is_some();
        let keys = match view.rows.get(view.selected).filter(|_| !searching) {
            None => String::new(),
            Some(_) if view.typing => "Enter run · Esc close".to_owned(),
            // Enter first: a narrow terminal cuts the end.
            Some(row) => {
                let enter = match &enter {
                    Some(enter) => enter_word(row.on_enter, enter),
                    // Without the server's catalog the draft may be a
                    // command of its, so the row is not taken for it.
                    None => "send as typed",
                };
                // On a recalled entry the arrows walk the history.
                let arrows = if self.composer.browsing_history() {
                    ""
                } else {
                    " · ↑↓ move"
                };
                format!("Enter {enter} · Tab complete{arrows} · Esc close")
            }
        };
        let rows = view
            .rows
            .iter()
            .map(|row| {
                let (marker, kind) = tag(row.on_enter);
                SlashRow {
                    command: row.text.clone(),
                    hint: row.hint.clone(),
                    marker: marker.to_owned(),
                    kind,
                    description: row.description.clone(),
                    alias_of: row.target.clone(),
                }
            })
            .collect();
        Some(SlashPanelView {
            rows,
            selected: view.selected,
            keys,
        })
    }

    /// The open form as the renderer draws it.
    pub fn form_view(&self) -> Option<FormView> {
        let form = self.form()?;
        let input = form.input();
        let typed = form.input_text();
        let body = match (form.list(), input) {
            (Some(list), input) => FormBody::List(FormList {
                checkbox: list.multiple,
                filter: match input {
                    Some(Input::Filter { placeholder }) => Some(FormFilter {
                        text: typed.to_owned(),
                        placeholder: placeholder.to_owned(),
                    }),
                    _ => None,
                },
                options: list
                    .rows
                    .iter()
                    .map(|row| FormOptionView {
                        label: row.label.to_owned(),
                        meta: row.meta.to_owned(),
                        description: row.description.to_owned(),
                        current: row.current,
                        checked: row.checked,
                    })
                    .collect(),
                cursor: list.cursor,
            }),
            (
                None,
                Some(Input::Text {
                    label,
                    placeholder,
                    secret,
                }),
            ) => FormBody::Text(FormText {
                label: label.to_owned(),
                placeholder: placeholder.to_owned(),
                instruction: match self.form.as_ref().map(|open| &open.local) {
                    Some(Some(Local::Login(ask))) => ask.instruction(),
                    _ => String::new(),
                },
                secret,
                typed_chars: typed.chars().count(),
            }),
            (None, Some(Input::Action { description })) => FormBody::Action {
                description: description.to_owned(),
            },
            (None, Some(Input::Filter { .. }) | None) => FormBody::Action {
                description: String::new(),
            },
        };
        Some(FormView {
            title: form.title().to_owned(),
            tabs: form.tabs().map(str::to_owned).collect(),
            active_tab: form.active_tab(),
            body,
            footer_hint: form.footer().to_owned(),
            busy: form.is_busy(),
            waiting_for: self.step_waits_for().map(str::to_owned),
        })
    }

    /// What the open form's step waits behind while it is not sent yet
    /// ([`Self::next_command`]): the command that is out, by its name as
    /// typed, or this client's own work. `None`: no step waits.
    fn step_waits_for(&self) -> Option<&str> {
        let origin = Origin::Form(self.form_id()?);
        if !self.commands.iter().any(|pending| pending.origin == origin) {
            return None;
        }
        let linking = self.linking.as_ref().map(|running| running.words.as_str());
        let ahead = self.command_running().or(linking);
        Some(ahead.unwrap_or("what is under way"))
    }
}

/// What Enter does to the selected row, for the panel's row of keys: the
/// row's tag as a verb.
const fn enter_word(on_enter: Option<OnEnter>, enter: &Enter) -> &'static str {
    match (enter, on_enter) {
        (Enter::Fill(_), _) => "fill in",
        (_, Some(OnEnter::Picker | OnEnter::Menu)) => "open",
        (_, Some(OnEnter::Confirm)) => "ask first",
        (_, Some(OnEnter::View)) => "show",
        // A command that takes arguments, written in already, is sent.
        (_, Some(OnEnter::Acts | OnEnter::Args) | None) => "run",
    }
}

/// The tag a slash row carries: whether Enter opens a form, needs
/// arguments, asks first, runs at once or shows something.
fn tag(on_enter: Option<OnEnter>) -> (&'static str, MarkerKind) {
    match on_enter {
        Some(OnEnter::Picker | OnEnter::Menu) => ("form", MarkerKind::Form),
        Some(OnEnter::Args) => ("args", MarkerKind::Args),
        Some(OnEnter::Confirm) => ("asks", MarkerKind::Confirm),
        Some(OnEnter::Acts) => ("runs", MarkerKind::Runs),
        Some(OnEnter::View) => ("shows", MarkerKind::Shows),
        None => ("", MarkerKind::None),
    }
}
