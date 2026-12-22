//! Prompts a turn waits on: a hook holding a tool call for approval
//! (`hook_approval`) and a model swap waiting for consent
//! (`fallback_prompt`), answered from a form over REST (plan-m5 decision 9,
//! behaviors P1, P2, P5, P7, P8).
//!
//! Pure: what the form shows, what its rows answer, and the one line each
//! outcome is said with. The words are the Python client's
//! (`repl_runtime.py`, its `require_approval` and fallback consent
//! handlers), with server text cleaned and folded onto one line (D54).
//! Three differences: a swap row answers its hold in seconds, exactly
//! (Python sends minutes, so a 0 s "this turn" hold became 60 s); holds the
//! server would refuse are not offered; both hints use the `·` separator.
//!
//! The feed's events and the pending lists (`GET /hooks/approvals`, `GET
//! /llm/fallback-approvals`) carry the same fields, so one reading serves
//! both.

use serde_json::{Value, json};

use crate::event::{Event, InteractiveKind, JsonMap, boolean, first, opt_int, text};
use crate::form::Form;
use crate::state::copy::hold_phrase;
use crate::text::{one_line, prefix_fitting, width};

/// The widest arguments preview beside the approve row, in cells.
pub const PREVIEW_CELLS: usize = 60;
/// The most of the arguments the note above the form shows, in characters:
/// all the server sends (`hook_approvals.py` `_ARGS_PREVIEW_CAP`). A record
/// the list reads from disk is not cut by the server.
pub const ARGUMENTS_CHARS: usize = 2000;
/// The holds offered when the prompt names none (the server's presets).
pub const HOLD_PRESETS: [u64; 4] = [600, 3600, 7200, 28800];
/// The hold marked when the prompt's default is not offered.
const PREFERRED_HOLD: u64 = 7200;
/// The longest hold the resolve call takes.
const LONGEST_HOLD: u64 = 604_800;

const HOOK_HINT: &str = "Enter decide · Esc later (/hooks approvals) · no answer = deny";
const SWAP_HINT: &str = "Enter decide · Esc later (/fallback approvals) · no answer = auto-swap";

/// A prompt waiting for this user's answer.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Prompt {
    Hook(HookApproval),
    Swap(ModelSwap),
}

/// A tool call a hook holds. Text fields are cleaned, one line each; ids
/// are exact.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HookApproval {
    pub record_id: String,
    pub thread_id: String,
    /// The account whose turn waits, as the server named it; "" when none.
    pub user_id: String,
    /// "" when the server named none.
    pub tool_name: String,
    /// The hook's question, "" when none.
    pub prompt: String,
    /// The call's arguments, cut to [`PREVIEW_CELLS`].
    pub preview: String,
    /// The call's arguments, cut to [`ARGUMENTS_CHARS`].
    pub arguments: String,
}

/// A model swap waiting for consent.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ModelSwap {
    pub record_id: String,
    pub thread_id: String,
    /// The account whose turn waits, as the server named it; "" when none.
    pub user_id: String,
    /// The model refused the turn (`kind == "refusal"`), rather than failed.
    pub refusal: bool,
    pub from_model: String,
    pub to_model: String,
    pub reason: String,
    pub http_status: Option<i64>,
    /// The holds offered, in seconds, in the server's order.
    pub holds: Vec<u64>,
    /// The hold marked as the default: always one of `holds`.
    pub default_hold: u64,
    /// "Swap until reverted" is offered.
    pub allow_permanent: bool,
}

/// What a row of the form answers.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Answer {
    /// `POST /hooks/approvals/{id}/resolve`.
    Hook { approved: bool },
    /// `POST /llm/fallback-approvals/{id}/resolve`; the hold is `None` and
    /// not permanent on a decline.
    Swap {
        approved: bool,
        hold_seconds: Option<u64>,
        hold_permanent: bool,
    },
}

/// How the resolve call answered.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Sent {
    /// The waiting turn took the answer.
    Taken,
    /// 404: nothing waits for it any more.
    Gone,
    /// 409: it was on record with nothing waiting for it.
    Stale,
    /// The call failed otherwise; why, in words.
    Failed(String),
}

impl Prompt {
    /// The prompt a `hook_approval` or `fallback_prompt` event asks; `None`
    /// for any other event, or one without a record id.
    #[must_use]
    pub fn from_event(event: &Event) -> Option<Self> {
        match event {
            Event::Interactive {
                kind: InteractiveKind::HookApproval,
                payload,
            } => hook(payload),
            Event::Interactive {
                kind: InteractiveKind::FallbackPrompt,
                payload,
            } => swap(payload),
            _ => None,
        }
    }

    /// One entry of `GET /hooks/approvals`.
    #[must_use]
    pub fn hook_entry(entry: &Value) -> Option<Self> {
        hook(entry.as_object()?)
    }

    /// One entry of `GET /llm/fallback-approvals`.
    #[must_use]
    pub fn swap_entry(entry: &Value) -> Option<Self> {
        swap(entry.as_object()?)
    }

    #[must_use]
    pub fn record_id(&self) -> &str {
        match self {
            Self::Hook(hook) => &hook.record_id,
            Self::Swap(swap) => &swap.record_id,
        }
    }

    /// The thread whose turn waits, as the server named it.
    #[must_use]
    pub fn thread_id(&self) -> &str {
        match self {
            Self::Hook(hook) => &hook.thread_id,
            Self::Swap(swap) => &swap.thread_id,
        }
    }

    /// The account whose turn waits, as the server named it; "" when none.
    #[must_use]
    pub fn user_id(&self) -> &str {
        match self {
            Self::Hook(hook) => &hook.user_id,
            Self::Swap(swap) => &swap.user_id,
        }
    }

    /// The note printed above the form as it opens: the arrival, and for
    /// a tool call all of its arguments, which the approve row can only
    /// begin.
    #[must_use]
    pub fn note(&self) -> String {
        match self {
            Self::Hook(hook) if !hook.arguments.is_empty() => {
                format!("{}\nArguments: {}", self.arrival(), hook.arguments)
            }
            _ => self.arrival(),
        }
    }

    /// The one line that says it arrived.
    #[must_use]
    pub fn arrival(&self) -> String {
        match self {
            Self::Hook(hook) => {
                let tool = or(&hook.tool_name, "a tool");
                match hook.prompt.as_str() {
                    "" => format!("Approval needed: {tool}"),
                    prompt => format!("Approval needed: {tool} ({prompt})"),
                }
            }
            Self::Swap(swap) if swap.refusal => format!(
                "Swap models? {} refused this turn (a safety filter, often a false positive)",
                swap.from()
            ),
            Self::Swap(swap) => format!("Swap models? {} is failing", swap.from()),
        }
    }

    /// The notice for a prompt waiting on another thread: no form opens
    /// for it here. The command that answers it comes first, where the bar
    /// never cuts it; the thread's first characters are enough to know it
    /// by, and leave the rest its room.
    #[must_use]
    pub fn elsewhere(&self) -> String {
        let thread: String = one_line(self.thread_id()).chars().take(8).collect();
        format!(
            "{}: {} waits on thread {thread}.",
            self.command(),
            match self {
                Self::Hook(hook) => or(&hook.tool_name, "a tool call"),
                Self::Swap(_) => "a model swap",
            },
        )
    }

    /// What it asks, for a line that says it is next.
    #[must_use]
    pub fn asks(&self) -> String {
        match self {
            Self::Hook(hook) => format!("approve {}", or(&hook.tool_name, "a tool call")),
            Self::Swap(_) => "swap models".to_owned(),
        }
    }

    /// The command that lists it and answers it.
    #[must_use]
    pub fn command(&self) -> &'static str {
        match self {
            Self::Hook(_) => "/hooks approvals",
            Self::Swap(_) => "/fallback approvals",
        }
    }

    /// The form that asks it. A row's id goes to [`Prompt::answer`]; the
    /// form's own command is never sent.
    #[must_use]
    pub fn form(&self) -> Form {
        let (title, tab, hint, rows) = match self {
            Self::Hook(hook) => (hook.title(), "Approval", HOOK_HINT, hook.rows()),
            Self::Swap(swap) => (swap.title(), "Model swap", SWAP_HINT, swap.rows()),
        };
        let payload = json!({
            "version": 1,
            "title": title,
            "submit": {"command": "answer {decision}"},
            "footer_hint": hint,
            "tabs": [{
                "label": tab,
                "fields": [{"kind": "radio", "key": "decision", "options": rows}],
            }],
        });
        Form::from_payload(&payload).unwrap_or_else(|| unreachable!("a valid version 1 form"))
    }

    /// What the form's row `row_id` answers; `None` for an id it does not
    /// offer.
    #[must_use]
    pub fn answer(&self, row_id: &str) -> Option<Answer> {
        match self {
            Self::Hook(_) => match row_id {
                "approve" => Some(Answer::Hook { approved: true }),
                "deny" => Some(Answer::Hook { approved: false }),
                _ => None,
            },
            Self::Swap(swap) => match row_id {
                "deny" => Some(Answer::Swap {
                    approved: false,
                    hold_seconds: None,
                    hold_permanent: false,
                }),
                "permanent" if swap.allow_permanent => Some(Answer::Swap {
                    approved: true,
                    hold_seconds: None,
                    hold_permanent: true,
                }),
                seconds => {
                    let seconds = seconds.parse().ok()?;
                    swap.holds.contains(&seconds).then_some(Answer::Swap {
                        approved: true,
                        hold_seconds: Some(seconds),
                        hold_permanent: false,
                    })
                }
            },
        }
    }

    /// The one line for how the resolve call of `answer` came out: the
    /// outcome itself when it was taken or stale, as the feed's
    /// `*_resolved` event would say it (without who answered: this user),
    /// else why it was not.
    #[must_use]
    pub fn sent(&self, answer: Answer, sent: &Sent) -> String {
        let outcome = match (sent, answer) {
            (Sent::Taken, Answer::Hook { approved: true }) => Outcome::Approved,
            (Sent::Taken, Answer::Hook { approved: false }) => Outcome::Denied,
            (Sent::Taken, Answer::Swap { approved: true, .. }) => Outcome::Approved,
            (
                Sent::Taken,
                Answer::Swap {
                    approved: false, ..
                },
            ) => Outcome::Declined,
            (Sent::Stale, _) => Outcome::Stale,
            (Sent::Gone, _) => {
                return format!(
                    "{} is no longer pending: it was answered elsewhere, timed out, or its turn \
                     ended.",
                    self.named()
                );
            }
            (Sent::Failed(error), _) => {
                let error = one_line(error);
                let error = error.trim_end_matches('.');
                return match self {
                    Self::Hook(hook) => format!(
                        "Could not answer the approval for {}: {error}. If it still waits, /hooks \
                         approvals lists it.",
                        or(&hook.tool_name, "tool call")
                    ),
                    Self::Swap(_) => format!(
                        "Could not answer the model-swap prompt: {error}. If it still waits, \
                         /fallback approvals lists it."
                    ),
                };
            }
        };
        let (hold_seconds, hold_permanent) = match answer {
            Answer::Swap {
                hold_seconds,
                hold_permanent,
                ..
            } => (hold_seconds, hold_permanent),
            Answer::Hook { .. } => (None, false),
        };
        Resolved {
            record_id: self.record_id().to_owned(),
            outcome,
            resolved_by: String::new(),
            what: match self {
                Self::Hook(hook) => What::Hook {
                    tool_name: hook.tool_name.clone(),
                },
                Self::Swap(swap) => What::Swap {
                    refusal: swap.refusal,
                    hold_seconds: hold_seconds.and_then(|seconds| i64::try_from(seconds).ok()),
                    hold_permanent,
                },
            },
        }
        .line()
    }

    /// "Approval for X" or "The model-swap prompt".
    fn named(&self) -> String {
        match self {
            Self::Hook(hook) => format!("Approval for {}", or(&hook.tool_name, "tool call")),
            Self::Swap(_) => "The model-swap prompt".to_owned(),
        }
    }
}

/// The notice for the prompts waiting on other threads that one notice
/// tells: one names itself ([`Prompt::elsewhere`]); several are counted in
/// one line, so a burst never hides one under the next, with the command
/// that lists them. The bar has no room for the names of two.
#[must_use]
pub fn told_elsewhere(prompts: &[Prompt]) -> String {
    if let [prompt] = prompts {
        return prompt.elsewhere();
    }
    let hooks = prompts
        .iter()
        .filter(|prompt| matches!(prompt, Prompt::Hook(_)))
        .count();
    let command = match hooks {
        0 => "/fallback approvals",
        hooks if hooks == prompts.len() => "/hooks approvals",
        _ => "/hooks approvals and more",
    };
    format!("{} prompts wait on other threads: {command}", prompts.len())
}

impl HookApproval {
    fn title(&self) -> String {
        match self.prompt.as_str() {
            "" => format!("Approve tool call {}?", or(&self.tool_name, "a tool")),
            prompt => prompt.to_owned(),
        }
    }

    fn rows(&self) -> Value {
        json!([
            {"id": "approve", "label": format!("Approve {}", or(&self.tool_name, "a tool")),
                "meta": self.preview},
            {"id": "deny", "label": "Deny", "description": "The agent is told not to retry."},
        ])
    }
}

impl ModelSwap {
    fn from(&self) -> &str {
        or(&self.from_model, "the model")
    }

    fn title(&self) -> String {
        let to = or(&self.to_model, "the fallback model");
        if self.refusal {
            return format!("{} refused this turn. Swap to {to}?", self.from());
        }
        let mut detail = or(&self.reason, "provider error").to_owned();
        if let Some(status) = self.http_status {
            detail = format!("{detail}, HTTP {status}");
        }
        format!("{} is failing ({detail}). Swap to {to}?", self.from())
    }

    fn rows(&self) -> Value {
        let mut rows: Vec<Value> = self
            .holds
            .iter()
            .map(|&seconds| {
                json!({
                    "id": seconds.to_string(),
                    "label": format!("Swap {}", hold_phrase(i64::try_from(seconds).ok(), false)),
                    "current": seconds == self.default_hold,
                })
            })
            .collect();
        if self.allow_permanent {
            rows.push(json!({"id": "permanent", "label": "Swap until reverted",
                "description": "Hold the fallback until /fallback revert."}));
        }
        let decline = if self.refusal {
            "Rewind and rephrase; if it still refuses, rewind further, compact the thread, or \
             switch models."
        } else {
            "The turn fails with the original provider error."
        };
        rows.push(json!({"id": "deny", "label": "Don't swap", "description": decline}));
        Value::Array(rows)
    }
}

/// How a prompt ended (`outcome` of `hook_approval_resolved` and
/// `fallback_prompt_resolved`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Outcome {
    Approved,
    /// A hook's no.
    Denied,
    /// A swap's no.
    Declined,
    /// No answer in time: a hook denies, a swap goes ahead.
    Timeout,
    /// The turn was cancelled first.
    Aborted,
    /// Nothing waited for it any more.
    Stale,
    /// A word this client does not know.
    Other(String),
}

impl Outcome {
    fn read(word: &str) -> Self {
        match word {
            "approved" => Self::Approved,
            "denied" => Self::Denied,
            "declined" => Self::Declined,
            "timeout" => Self::Timeout,
            "aborted" => Self::Aborted,
            "stale" => Self::Stale,
            other => Self::Other(other.to_owned()),
        }
    }
}

/// A prompt ended, on any surface.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Resolved {
    pub record_id: String,
    pub outcome: Outcome,
    /// Who answered, as the server names them (the account's id, whatever
    /// surface it answered from); "" when none. Without it the line reads
    /// as [`Prompt::sent`] says this client's own answer.
    pub resolved_by: String,
    what: What,
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum What {
    Hook {
        tool_name: String,
    },
    Swap {
        refusal: bool,
        hold_seconds: Option<i64>,
        hold_permanent: bool,
    },
}

impl Resolved {
    /// The end a `hook_approval_resolved` or `fallback_prompt_resolved`
    /// event tells; `None` for any other event.
    #[must_use]
    pub fn from_event(event: &Event) -> Option<Self> {
        let Event::Interactive { kind, payload } = event else {
            return None;
        };
        let what = match kind {
            InteractiveKind::HookApprovalResolved => What::Hook {
                tool_name: field(payload, "tool_name"),
            },
            InteractiveKind::FallbackPromptResolved => What::Swap {
                refusal: text(first(payload, &["kind"])) == "refusal",
                hold_seconds: opt_int(first(payload, &["hold_seconds"])),
                hold_permanent: boolean(first(payload, &["hold_permanent"]), false),
            },
            _ => return None,
        };
        Some(Self {
            record_id: text(first(payload, &["record_id"])),
            outcome: Outcome::read(&text(first(payload, &["outcome"]))),
            resolved_by: field(payload, "resolved_by"),
            what,
        })
    }

    /// The one line it is said with.
    #[must_use]
    pub fn line(&self) -> String {
        let by = self.resolved_by.as_str();
        match &self.what {
            What::Hook { tool_name } => {
                let tool = or(tool_name, "tool call");
                let by = if by.is_empty() {
                    String::new()
                } else {
                    format!(" ({by})")
                };
                match self.outcome {
                    Outcome::Approved => format!("Approved {tool}{by}."),
                    Outcome::Denied | Outcome::Declined => format!("Denied {tool}{by}."),
                    Outcome::Timeout => format!("Approval timed out; {tool} was denied."),
                    Outcome::Aborted => format!("Turn cancelled; {tool} was denied."),
                    Outcome::Stale | Outcome::Other(_) => {
                        format!("Approval for {tool} is no longer pending.")
                    }
                }
            }
            What::Swap {
                refusal,
                hold_seconds,
                hold_permanent,
            } => {
                let by = if by.is_empty() {
                    String::new()
                } else {
                    format!(" by {by}")
                };
                match self.outcome {
                    Outcome::Approved => {
                        // No hold named: the server's default applies, and
                        // the `provider_fallback` line names it.
                        let hold = if *hold_permanent || hold_seconds.is_some() {
                            format!(" {}", hold_phrase(*hold_seconds, *hold_permanent))
                        } else {
                            String::new()
                        };
                        format!("Model swap approved{by}; on the fallback{hold}.")
                    }
                    Outcome::Declined | Outcome::Denied if *refusal => {
                        format!("Model swap declined{by}; the refusal stands.")
                    }
                    Outcome::Declined | Outcome::Denied => format!(
                        "Model swap declined{by}; the turn fails with the original provider \
                         error."
                    ),
                    Outcome::Timeout => {
                        "No answer in time; swapped to the fallback model.".to_owned()
                    }
                    Outcome::Aborted => {
                        "Turn cancelled; the model-swap prompt was dropped.".to_owned()
                    }
                    Outcome::Stale | Outcome::Other(_) => {
                        "The model-swap prompt is no longer pending.".to_owned()
                    }
                }
            }
        }
    }
}

fn hook(payload: &JsonMap) -> Option<Prompt> {
    let record_id = record_id(payload)?;
    let arguments = one_line(&text(first(payload, &["tool_args_preview"])));
    Some(Prompt::Hook(HookApproval {
        record_id,
        thread_id: text(first(payload, &["thread_id"])),
        user_id: text(first(payload, &["user_id"])),
        tool_name: field(payload, "tool_name"),
        prompt: field(payload, "prompt"),
        preview: cut(&arguments, PREVIEW_CELLS),
        arguments: cut_chars(arguments, ARGUMENTS_CHARS),
    }))
}

fn swap(payload: &JsonMap) -> Option<Prompt> {
    let record_id = record_id(payload)?;
    let mut holds: Vec<u64> = Vec::new();
    for hold in payload
        .get("hold_options")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        let hold = opt_int(Some(hold)).and_then(|hold| u64::try_from(hold).ok());
        if let Some(hold) = hold.filter(|hold| *hold <= LONGEST_HOLD && !holds.contains(hold)) {
            holds.push(hold);
        }
    }
    if holds.is_empty() {
        holds = HOLD_PRESETS.to_vec();
    }
    // A missing default is the 2 h row; "0" (this turn only) is a real one.
    let wanted = opt_int(first(payload, &["default_hold_seconds"]))
        .map_or(PREFERRED_HOLD, |seconds| {
            u64::try_from(seconds).unwrap_or(0)
        });
    let default_hold = if holds.contains(&wanted) {
        wanted
    } else if holds.contains(&PREFERRED_HOLD) {
        PREFERRED_HOLD
    } else {
        holds[0]
    };
    Some(Prompt::Swap(ModelSwap {
        record_id,
        thread_id: text(first(payload, &["thread_id"])),
        user_id: text(first(payload, &["user_id"])),
        refusal: text(first(payload, &["kind"])) == "refusal",
        from_model: field(payload, "from_model"),
        to_model: field(payload, "to_model"),
        reason: field(payload, "reason"),
        http_status: opt_int(first(payload, &["http_status"])).filter(|status| *status != 0),
        holds,
        default_hold,
        allow_permanent: boolean(first(payload, &["allow_permanent"]), true),
    }))
}

fn record_id(payload: &JsonMap) -> Option<String> {
    Some(text(first(payload, &["record_id"]))).filter(|id| !id.is_empty())
}

/// A text field, cleaned onto one line.
fn field(payload: &JsonMap, key: &str) -> String {
    one_line(&text(first(payload, &[key])))
}

/// `line` cut to `cells` with an ASCII ellipsis, as Python's
/// `truncate_cell_width` cuts the arguments preview.
fn cut(line: &str, cells: usize) -> String {
    if width(line) <= cells {
        return line.to_owned();
    }
    let (kept, _) = prefix_fitting(line, cells - 3);
    format!("{}...", kept.trim_end())
}

/// `line` cut to `chars` characters, an ASCII ellipsis marking the cut.
fn cut_chars(line: String, chars: usize) -> String {
    match line.char_indices().nth(chars) {
        Some((end, _)) => format!("{}...", &line[..end]),
        None => line,
    }
}

fn or<'a>(value: &'a str, default: &'a str) -> &'a str {
    if value.is_empty() { default } else { value }
}

#[cfg(test)]
mod tests;
