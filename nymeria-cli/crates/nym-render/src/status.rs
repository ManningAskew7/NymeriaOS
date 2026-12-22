//! The status bars: the bar above the composer, the optional bar under it,
//! and the end-of-turn summary line (PLAN 4.7; inventory section 6; the
//! Python client's `rendering/status_bar.py`).
//!
//! A bar is an ordered list of segments, most important first. Fitting
//! keeps the longest leading run that fits and drops the rest whole, with
//! two exceptions: a notice is cut rather than dropped, and the first
//! segment is cut rather than leaving the bar blank. A segment whose data is
//! missing (`None` in [`StatusInput`]) is left out.
//!
//! Everything comes in through [`StatusInput`], plain data the app fills
//! from the session state, the thread overview and its own clocks; nothing
//! here reads a clock or the environment.
//!
//! Which segments each bar shows is a [`StatusBarLayout`], the `status_bar`
//! section of `cli.json` that the Python client's `statusbar_config.py`
//! reads and writes too, so its grammar and JSON shape are that module's.
//! An agent changes it through the `cli_config` commands of the feed
//! ([`cli_config_command`], the Python client's `repl_runtime.py`
//! `_execute_cli_config_command`).

use std::fmt;
use std::time::Duration;

use nym_core::event::JsonMap;
use nym_core::pyjson::float_repr;
use nym_core::row::{Row, Span, Style};
use nym_core::state::{Outcome, TurnSummary};
use nym_core::text;
use serde_json::{Value, json};

use crate::overview::{first_number, number, truthy};
use crate::plain::{ELLIPSIS, collapse, fit_row, truncate};
use crate::theme::{RenderCaps, Theme};

/// Built-in segments, by their `cli.json` names.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum SegmentKey {
    /// `activity`: spinner, phase label, elapsed time, detail; or `Ready`.
    Activity,
    /// `notice`: a warning or error for a few seconds. Cut, never dropped.
    Notice,
    /// `context_percent`: `ctx 45%`.
    ContextPercent,
    /// `queued`: `queued 2`.
    Queued,
    /// `thread`: the thread title.
    Thread,
    /// `model`: the model id; left out while disconnected.
    Model,
    /// `reasoning`: the thinking label.
    Reasoning,
    /// `context_tokens`: `181k/400k`.
    ContextTokens,
    /// `tps`: `45 t/s`.
    Tps,
    /// `connection`: `api 249ms`, `api error`, `disconnected`, `local`.
    Connection,
    /// `cwd`: the working directory, home as `~`, its end kept.
    Cwd,
    /// `turn_time`: the last turn's length (extra).
    TurnTime,
    /// `cost`: the last turn's price (extra).
    Cost,
    /// `context_window`: `18% of 1M` (extra).
    ContextWindow,
    /// `context_bar`: `[███░░░░░░░]` (extra).
    ContextBar,
    /// `brand`: `Nymeria` (extra).
    Brand,
}

/// The default bar above the composer, most important first. A broken
/// connection moves up to right after the activity.
pub const DEFAULT_TOP: [SegmentKey; 11] = [
    SegmentKey::Activity,
    SegmentKey::Notice,
    SegmentKey::ContextPercent,
    SegmentKey::Queued,
    SegmentKey::Thread,
    SegmentKey::Model,
    SegmentKey::Reasoning,
    SegmentKey::ContextTokens,
    SegmentKey::Tps,
    SegmentKey::Connection,
    SegmentKey::Cwd,
];

/// The default end-of-turn summary line.
pub const DEFAULT_TURN: [SegmentKey; 2] = [SegmentKey::TurnTime, SegmentKey::Tps];

/// Segments a pinned layout can name that the default bar never shows: the
/// summary line's defaults, figures that repeat the default ones, the brand.
pub const EXTRA_SEGMENTS: [SegmentKey; 5] = [
    SegmentKey::TurnTime,
    SegmentKey::Cost,
    SegmentKey::ContextWindow,
    SegmentKey::ContextBar,
    SegmentKey::Brand,
];

impl SegmentKey {
    /// The name `cli.json` and the `cli_config` commands use.
    #[must_use]
    pub const fn name(self) -> &'static str {
        match self {
            Self::Activity => "activity",
            Self::Notice => "notice",
            Self::ContextPercent => "context_percent",
            Self::Queued => "queued",
            Self::Thread => "thread",
            Self::Model => "model",
            Self::Reasoning => "reasoning",
            Self::ContextTokens => "context_tokens",
            Self::Tps => "tps",
            Self::Connection => "connection",
            Self::Cwd => "cwd",
            Self::TurnTime => "turn_time",
            Self::Cost => "cost",
            Self::ContextWindow => "context_window",
            Self::ContextBar => "context_bar",
            Self::Brand => "brand",
        }
    }

    /// The segment a name stands for, exactly as [`Self::name`] spells it.
    #[must_use]
    pub fn from_name(name: &str) -> Option<Self> {
        DEFAULT_TOP
            .into_iter()
            .chain(EXTRA_SEGMENTS)
            .find(|key| key.name() == name)
    }
}

/// A layout name that expands, in place, to several segments. `context` was
/// one segment before it was split, so a layout saved with it still shows
/// every context figure.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum SegmentGroup {
    Context,
}

impl SegmentGroup {
    #[must_use]
    pub const fn name(self) -> &'static str {
        match self {
            Self::Context => "context",
        }
    }

    /// The segments it expands to, in order.
    #[must_use]
    pub const fn members(self) -> &'static [SegmentKey] {
        match self {
            Self::Context => &[
                SegmentKey::ContextPercent,
                SegmentKey::ContextWindow,
                SegmentKey::ContextTokens,
                SegmentKey::ContextBar,
            ],
        }
    }
}

const TEXT_PREFIX: &str = "text:";
const SCRIPT_PREFIX: &str = "script:";

/// One entry of a configured layout (`cli.json` `status_bar`). A key named
/// twice (directly or through a group) shows once, at its first place.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SegmentRef {
    Key(SegmentKey),
    Group(SegmentGroup),
    /// `text:<literal>`: the literal as written after the prefix.
    Text(String),
    /// `script:<command>`: the whole rest of the ref is the command; shows
    /// its last line from [`StatusInput::scripts`].
    Script(String),
}

impl SegmentRef {
    /// One ref of the layout grammar, as the Python client's
    /// `normalize_segment_ref` reads it: surrounding whitespace ignored, a
    /// segment or group name in any case, `text:` and `script:` refs with
    /// something after the prefix.
    ///
    /// # Errors
    /// An empty ref, a prefix with nothing after it, or an unknown name.
    pub fn parse(raw: &str) -> Result<Self, String> {
        let trimmed = py_strip(raw);
        if trimmed.is_empty() {
            return Err("A segment name is missing.".to_owned());
        }
        if let Some(literal) = trimmed.strip_prefix(TEXT_PREFIX) {
            return if py_strip(literal).is_empty() {
                Err("text: needs some text, e.g. text:hello".to_owned())
            } else {
                Ok(Self::Text(literal.to_owned()))
            };
        }
        if let Some(command) = trimmed.strip_prefix(SCRIPT_PREFIX) {
            return if py_strip(command).is_empty() {
                Err("script: needs a command, e.g. script:~/bin/statusline.sh".to_owned())
            } else {
                Ok(Self::Script(command.to_owned()))
            };
        }
        let name = trimmed.to_lowercase();
        if let Some(key) = SegmentKey::from_name(&name) {
            return Ok(Self::Key(key));
        }
        if name == SegmentGroup::Context.name() {
            return Ok(Self::Group(SegmentGroup::Context));
        }
        Err(format!(
            "Unknown segment: {raw}. The segments are {}. text:<words> shows words of your own, \
             script:<command> the first line it prints.",
            all_ref_names().join(", ")
        ))
    }
}

/// The stored spelling: what [`SegmentRef::parse`] reads back.
impl fmt::Display for SegmentRef {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Key(key) => f.write_str(key.name()),
            Self::Group(group) => f.write_str(group.name()),
            Self::Text(literal) => write!(f, "{TEXT_PREFIX}{literal}"),
            Self::Script(command) => write!(f, "{SCRIPT_PREFIX}{command}"),
        }
    }
}

/// Every name a ref may use, in the Python client's order: the default
/// segments, the extras, the groups.
fn all_ref_names() -> Vec<&'static str> {
    DEFAULT_TOP
        .iter()
        .chain(&EXTRA_SEGMENTS)
        .map(|key| key.name())
        .chain([SegmentGroup::Context.name()])
        .collect()
}

/// Python's `str.strip()`: Unicode whitespace plus the four information
/// separators Python also counts as space.
pub(crate) fn py_strip(text: &str) -> &str {
    text.trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
}

/// The layout of the three bars, the `status_bar` section of `cli.json`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct StatusBarLayout {
    /// The bar above the composer. `None` is the default order
    /// ([`DEFAULT_TOP`]), which picks up segments added in later versions;
    /// a list pins exactly those segments.
    pub top: Option<Vec<SegmentRef>>,
    /// The bar under the composer (`under_prompt`); empty hides it.
    pub under: Vec<SegmentRef>,
    /// The end-of-turn summary line. `None` is [`DEFAULT_TURN`]; an empty
    /// list hides the line.
    pub turn: Option<Vec<SegmentRef>>,
}

/// The bars a layout change names (`/statusbar`, `statusbar_set`), under
/// any of the Python client's spellings.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Bar {
    Top,
    Under,
    Turn,
}

impl Bar {
    /// A bar name as typed, as the Python client's `normalize_bar_name`
    /// reads it.
    ///
    /// # Errors
    /// An unknown name, with the Python client's message.
    pub fn parse(raw: &str) -> Result<Self, String> {
        match py_strip(raw).to_lowercase().as_str() {
            "top" => Ok(Self::Top),
            "under" | "under_prompt" | "bottom" => Ok(Self::Under),
            "turn" | "summary" => Ok(Self::Turn),
            _ => Err(format!("Unknown bar: {raw}. Use one of: top, under, turn")),
        }
    }

    /// How a message names it: `top bar`, `under bar`, `turn line`.
    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Top => "top bar",
            Self::Under => "under bar",
            Self::Turn => "turn line",
        }
    }
}

impl StatusBarLayout {
    /// The layout of a `status_bar` section, read as the Python client's
    /// `load_statusbar_layout` reads it. Refs that do not parse are dropped.
    /// A `top` or `turn` whose refs were all dropped, or that is not a list,
    /// is the default; a stored empty list stays empty (a hidden summary
    /// line, or a blank top bar). Anything but an object is the default
    /// layout.
    #[must_use]
    pub fn from_section(section: &Value) -> Self {
        let Some(section) = section.as_object() else {
            return Self::default();
        };
        let pinned = |raw: Option<&Value>| match raw? {
            Value::Array(items) => {
                let refs = refs_of(items);
                (!refs.is_empty() || items.is_empty()).then_some(refs)
            }
            _ => None,
        };
        Self {
            top: pinned(section.get("top")),
            under: match section.get("under_prompt") {
                Some(Value::Array(items)) => refs_of(items),
                _ => Vec::new(),
            },
            turn: pinned(section.get("turn")),
        }
    }

    /// The `status_bar` section to store, as the Python client's
    /// `save_statusbar_layout` writes it, or `None` for the default layout,
    /// whose section is removed.
    #[must_use]
    pub fn to_section(&self) -> Option<Value> {
        if self.is_default() {
            return None;
        }
        let mut section = JsonMap::new();
        if let Some(top) = &self.top {
            section.insert("top".into(), ref_list(top));
        }
        if !self.under.is_empty() {
            section.insert("under_prompt".into(), ref_list(&self.under));
        }
        if let Some(turn) = &self.turn {
            section.insert("turn".into(), ref_list(turn));
        }
        Some(Value::Object(section))
    }

    #[must_use]
    pub fn is_default(&self) -> bool {
        self.top.is_none() && self.under.is_empty() && self.turn.is_none()
    }

    /// Pins `bar` to `refs`; an empty list hides the under bar and the
    /// summary line (and would blank the top bar, which callers refuse).
    pub fn set(&mut self, bar: Bar, refs: Vec<SegmentRef>) {
        match bar {
            Bar::Top => self.top = Some(refs),
            Bar::Under => self.under = refs,
            Bar::Turn => self.turn = Some(refs),
        }
    }

    /// Puts `bar` back to its default (the under bar's is hidden).
    pub fn reset(&mut self, bar: Bar) {
        match bar {
            Bar::Top => self.top = None,
            Bar::Under => self.under.clear(),
            Bar::Turn => self.turn = None,
        }
    }

    /// The commands of its `script:` segments, each once, in the order the
    /// top bar, the under bar and the summary line first name them (the
    /// Python client's `script_commands`).
    #[must_use]
    pub fn script_commands(&self) -> Vec<&str> {
        let mut commands: Vec<&str> = Vec::new();
        let bars = [self.top.as_deref(), Some(&self.under), self.turn.as_deref()];
        for item in bars.into_iter().flatten().flatten() {
            if let SegmentRef::Script(command) = item
                && !commands.contains(&command.as_str())
            {
                commands.push(command);
            }
        }
        commands
    }

    /// The layout for `/statusbar show`, the Python client's
    /// `format_statusbar_show`.
    #[must_use]
    pub fn describe(&self) -> String {
        let names = |keys: &[SegmentKey]| keys.iter().map(|key| key.name()).collect::<Vec<_>>();
        let refs = |refs: &[SegmentRef]| {
            refs.iter()
                .map(ToString::to_string)
                .collect::<Vec<_>>()
                .join(" ")
        };
        let top = self.top.as_deref().map_or_else(
            || format!("(default) {}", names(&DEFAULT_TOP).join(" ")),
            refs,
        );
        let under = if self.under.is_empty() {
            "(hidden)".to_owned()
        } else {
            refs(&self.under)
        };
        let turn = match self.turn.as_deref() {
            None => format!("(default) {}", names(&DEFAULT_TURN).join(" ")),
            Some([]) => "(hidden)".to_owned(),
            Some(pinned) => refs(pinned),
        };
        let group = SegmentGroup::Context;
        [
            "Status bars".to_owned(),
            format!("  top    {top}"),
            format!("  under  {under}"),
            format!("  turn   {turn}  (after each turn)"),
            String::new(),
            "The first segment matters most: a narrow terminal drops them from the right."
                .to_owned(),
            format!("Default segments: {}", names(&DEFAULT_TOP).join(", ")),
            format!("More segments: {}", names(&EXTRA_SEGMENTS).join(", ")),
            format!(
                "{} = all four context figures ({})",
                group.name(),
                names(group.members()).join(" ")
            ),
            "text:<words> shows words of your own".to_owned(),
            "script:<command> shows the first line it prints".to_owned(),
            "/statusbar set <under|turn> off hides that bar; /statusbar reset <bar> restores one."
                .to_owned(),
        ]
        .join("\n")
    }
}

/// The refs of a stored list that parse. Only strings can: Python reads each
/// item through `str()`, and no other JSON value's `str()` is a ref.
fn refs_of(items: &[Value]) -> Vec<SegmentRef> {
    items
        .iter()
        .filter_map(|item| SegmentRef::parse(item.as_str()?).ok())
        .collect()
}

fn ref_list(refs: &[SegmentRef]) -> Value {
    Value::Array(refs.iter().map(|item| item.to_string().into()).collect())
}

/// An accepted `statusbar_set`: the layout to save and apply, and the
/// status notice to show once it is saved.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct LayoutChange {
    pub layout: StatusBarLayout,
    /// `Agent set top bar: model tps`, at most 70 columns.
    pub notice: String,
}

/// Runs one agent-pushed `cli_config` command (`statusbar_get` or
/// `statusbar_set`) against `current`, the layout as `cli.json` holds it now
/// (the Python client reads the file again before a set, so a change the
/// other client saved meanwhile is kept). Returns the result body to POST
/// back to `/cli-config/{command_id}/result`, built as the Python client
/// builds it (`{"ok", "status", "data"}` or `{"ok", "status", "error"}`),
/// and, for an accepted set, the change to save and apply. If saving fails,
/// POST [`cli_config_save_failed`] instead and apply nothing.
///
/// A set is refused when `segments` is not a list, when any segment is a
/// `script:` ref (a pushed one would make this machine run a command every
/// few seconds; script segments are installed locally only), when the bar is
/// unknown, when it would hide the top bar, or when a segment does not
/// parse. An `off`, `none` or `hidden` segment alone hides the bar; an empty
/// list resets it to the default. Any other command type is an error result.
#[must_use]
pub fn cli_config_command(
    command_type: &str,
    args: &JsonMap,
    current: &StatusBarLayout,
) -> (Value, Option<LayoutChange>) {
    match command_type {
        "statusbar_get" => (success(current), None),
        "statusbar_set" => match statusbar_set(args, current) {
            Ok(change) => (success(&change.layout), Some(change)),
            Err(error) => (failure(&error), None),
        },
        other => {
            let named = if other.is_empty() { "(missing)" } else { other };
            (
                failure(&format!("Unknown cli_config command type: {named}")),
                None,
            )
        }
    }
}

/// The result body for an accepted set that could not be saved.
#[must_use]
pub fn cli_config_save_failed(error: &impl fmt::Display) -> Value {
    failure(&format!("Could not save the layout: {error}"))
}

fn statusbar_set(args: &JsonMap, current: &StatusBarLayout) -> Result<LayoutChange, String> {
    let Some(Value::Array(raw)) = args.get("segments") else {
        return Err("segments must be a list of segment refs".to_owned());
    };
    let segments: Vec<String> = raw.iter().map(py_str).collect();
    if segments
        .iter()
        .any(|segment| py_strip(segment).starts_with(SCRIPT_PREFIX))
    {
        return Err(
            "script: segments cannot be pushed remotely; add them locally with /statusbar set"
                .to_owned(),
        );
    }
    let bar = Bar::parse(&args.get("bar").map_or_else(String::new, py_str))?;
    let present: Vec<String> = segments
        .iter()
        .map(|segment| py_strip(segment).to_lowercase())
        .filter(|segment| !segment.is_empty())
        .collect();
    let off =
        matches!(present.as_slice(), [only] if ["off", "none", "hidden"].contains(&only.as_str()));
    if off && bar == Bar::Top {
        return Err(
            "The top bar cannot be hidden; send an empty segments list to reset it \
                    to the defaults instead."
                .to_owned(),
        );
    }
    let refs = if off {
        Vec::new()
    } else {
        segments
            .iter()
            .map(|segment| SegmentRef::parse(segment))
            .collect::<Result<Vec<_>, _>>()?
    };
    let mut layout = current.clone();
    if refs.is_empty() && !off {
        layout.reset(bar);
    } else {
        layout.set(bar, refs);
    }
    let label = bar.label();
    let summary = if segments.is_empty() {
        "defaults".to_owned()
    } else {
        segments.join(" ")
    };
    Ok(LayoutChange {
        layout,
        notice: truncate(&collapse(&format!("Agent set {label}: {summary}")), 70),
    })
}

/// Python's `str()` of a JSON value, which is how the Python client reads
/// every argument. Lists and objects come out as JSON text rather than
/// Python's repr; that only changes the wording of an error.
fn py_str(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Null => "None".to_owned(),
        Value::Bool(true) => "True".to_owned(),
        Value::Bool(false) => "False".to_owned(),
        Value::Number(number) => match number.as_f64() {
            Some(float) if number.is_f64() => float_repr(float),
            _ => number.to_string(),
        },
        other => other.to_string(),
    }
}

/// Python's `_statusbar_layout_payload`, key for key, as a success body.
fn success(layout: &StatusBarLayout) -> Value {
    let names = |keys: &[SegmentKey]| keys.iter().map(|key| key.name()).collect::<Vec<_>>();
    let group = SegmentGroup::Context;
    json!({
        "ok": true,
        "status": "success",
        "data": {
            "top": layout.top.as_deref().map(ref_list),
            "under_prompt": ref_list(&layout.under),
            // None is the default summary line, [] hides it.
            "turn": layout.turn.as_deref().map(ref_list),
            "turn_default_segments": names(&DEFAULT_TURN),
            // Priority order: a narrow terminal drops from the end.
            "builtin_segments": names(&DEFAULT_TOP),
            "extra_segments": names(&EXTRA_SEGMENTS),
            "segment_groups": { group.name(): names(group.members()) },
        },
    })
}

fn failure(error: &str) -> Value {
    json!({"ok": false, "status": "error", "error": error})
}

/// What the app is doing, for the `activity` segment.
#[derive(Clone, Debug, Default, PartialEq)]
pub enum Activity {
    /// Idle: `Ready`.
    #[default]
    Ready,
    /// Busy with no phase known yet: `Processing...`.
    Busy,
    Working {
        phase: ActivityPhase,
        /// Time since the turn started, in every phase (D186).
        elapsed: Duration,
        /// Extra words after the time (`for holder` while queued).
        detail: String,
    },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ActivityPhase {
    Processing,
    Thinking,
    Typing,
    Formulating,
    Finalizing,
    Compacting,
    ProcessingResults,
    Waiting,
}

impl ActivityPhase {
    #[must_use]
    pub const fn label(self) -> &'static str {
        match self {
            Self::Processing => "Processing...",
            Self::Thinking => "Thinking...",
            Self::Typing => "Streaming...",
            Self::Formulating => "Formulating...",
            Self::Finalizing => "Finalizing...",
            Self::Compacting => "Compacting...",
            Self::ProcessingResults => "Processing results...",
            Self::Waiting => "Waiting...",
        }
    }
}

/// A notice for the `notice` segment. Its time to live is the app's: pass
/// it while it should show.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct StatusNotice {
    pub text: String,
    pub level: NoticeLevel,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum NoticeLevel {
    #[default]
    Info,
    Warning,
    Error,
}

/// The backend connection as the last health check saw it.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Connection {
    /// The check has not answered yet.
    #[default]
    Unknown,
    Ok {
        latency_ms: Option<u64>,
    },
    Error,
    Disconnected,
    Local,
}

impl Connection {
    /// The status bar label: `api 24ms`, `api error`, `disconnected`.
    #[must_use]
    pub fn bar_label(self) -> String {
        match self {
            Self::Ok {
                latency_ms: Some(ms),
            } => format!("api {ms}ms"),
            other => other.label(),
        }
    }

    /// The welcome panel's fuller label: `api ok 24ms`.
    #[must_use]
    pub fn label(self) -> String {
        match self {
            Self::Ok { latency_ms } => match latency_ms {
                Some(ms) => format!("api ok {ms}ms"),
                None => "api ok".to_owned(),
            },
            Self::Error => "api error".to_owned(),
            Self::Disconnected => "disconnected".to_owned(),
            Self::Local => "local".to_owned(),
            Self::Unknown => "api".to_owned(),
        }
    }

    /// A broken connection, which the default bar ranks up.
    #[must_use]
    pub const fn unhealthy(self) -> bool {
        matches!(self, Self::Error | Self::Disconnected)
    }
}

/// The compaction trigger as the context statistics state it.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub enum Trigger {
    /// The statistics do not say (the Python client then derives one from
    /// its local settings; this client does not, deviation D30).
    #[default]
    Unknown,
    /// Auto-compaction is off.
    Off,
    Tokens(f64),
}

/// The context window figures: tokens in use, the window, the share in use
/// and the compaction trigger.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct ContextFigures {
    pub used: Option<f64>,
    pub limit: Option<f64>,
    /// Percent of the window in use, 0 to 100.
    pub percent: Option<f64>,
    pub trigger: Trigger,
}

impl ContextFigures {
    /// The figures of a context statistics object: a `done` event's
    /// `context_stats`, merged `context_usage` events, or the overview's
    /// `context` section (the same shape). Python's `select_context_usage`.
    #[must_use]
    pub fn from_stats(stats: &JsonMap) -> Self {
        let used = first_number(stats, &["used_tokens", "total_tokens", "input_tokens"]);
        let limit = first_number(
            stats,
            &["max_tokens", "context_limit", "context_window", "limit"],
        );
        let percent = match (used, limit) {
            (Some(used), Some(limit)) if limit != 0.0 => {
                Some((used / limit * 100.0).clamp(0.0, 100.0))
            }
            _ if stats.contains_key("percent_used") => first_number(stats, &["percent_used"]),
            _ => first_number(stats, &["usage_percentage"]),
        };
        let trigger = match stats.get("compact_trigger_tokens") {
            None => Trigger::Unknown,
            Some(value) => match number(value) {
                Some(tokens) if tokens > 0.0 => Trigger::Tokens(tokens.trunc()),
                _ => Trigger::Off,
            },
        };
        Self {
            used,
            limit,
            percent,
            trigger,
        }
    }
}

/// The figures of one context statistics object the bars read.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct UsageFigures {
    pub context: ContextFigures,
    /// `tokens_per_second`, when positive.
    pub tokens_per_second: Option<f64>,
    /// `cost_usd_last`, when positive and priced (`cost_unavailable` false).
    pub cost_usd: Option<f64>,
}

impl UsageFigures {
    #[must_use]
    pub fn from_stats(stats: &JsonMap) -> Self {
        let positive = |key: &str| stats.get(key).and_then(number).filter(|n| *n > 0.0);
        let unpriced = stats.get("cost_unavailable").is_some_and(truthy);
        Self {
            context: ContextFigures::from_stats(stats),
            tokens_per_second: positive("tokens_per_second"),
            cost_usd: if unpriced {
                None
            } else {
                positive("cost_usd_last")
            },
        }
    }
}

/// The working directory, with the home directory to shorten it to `~`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Cwd {
    pub path: String,
    pub home: Option<String>,
}

/// How the last turn this session saw went, for `turn_time`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct LastTurn {
    pub duration: Duration,
    pub outcome: Outcome,
}

/// Everything a bar shows. `None` (or 0 for `queued`) leaves a segment out.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct StatusInput {
    pub activity: Option<Activity>,
    pub notice: Option<StatusNotice>,
    pub usage: UsageFigures,
    pub queued: usize,
    pub thread: Option<String>,
    pub model: Option<String>,
    pub reasoning: Option<String>,
    pub connection: Option<Connection>,
    pub cwd: Option<Cwd>,
    pub last_turn: Option<LastTurn>,
    /// `(command, the last line it gave)` for `script:` segments; a command
    /// not here shows nothing.
    pub scripts: Vec<(String, String)>,
}

/// What a bar renders into.
#[derive(Clone, Copy)]
pub struct BarCtx<'a> {
    pub width: usize,
    pub theme: &'a Theme,
    pub caps: RenderCaps,
    /// The spinner frame to show (any counter; taken modulo the frame
    /// count), `None` with animation off.
    pub spinner: Option<usize>,
}

const SEPARATOR: &str = " | ";
const THREAD_MAX_CELLS: usize = 30;
const MODEL_MAX_CELLS: usize = 40;
/// The server's words beside the activity (a compaction's message, who holds
/// the thread): with more, an error notice would find no room.
const DETAIL_MAX_CELLS: usize = 30;
/// The widest notice the bar shows whole, its level's word included.
pub const NOTICE_MAX_CELLS: usize = 60;
const NOTICE_MIN_CELLS: usize = 20;
const CWD_MAX_CELLS: usize = 30;
const UNICODE_FRAMES: [&str; 10] = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"];
const ASCII_FRAMES: [&str; 4] = ["|", "/", "-", "\\"];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Look {
    Plain,
    Accent,
    Activity,
    Warning,
    Error,
}

#[derive(Clone, Debug)]
struct Segment {
    text: String,
    look: Look,
    /// Set on the segment that is cut rather than dropped (the notice).
    keep: bool,
}

impl Segment {
    fn new(text: String, look: Look) -> Option<Self> {
        (!text.is_empty()).then_some(Self {
            text,
            look,
            keep: false,
        })
    }
}

/// The bar above (or, with a configured layout, under) the composer.
/// `layout` `None` is the default bar ([`DEFAULT_TOP`]). The row is never
/// wider than `ctx.width`; with no segment to show it is blank.
#[must_use]
pub fn status_bar(input: &StatusInput, layout: Option<&[SegmentRef]>, ctx: &BarCtx<'_>) -> Row {
    let segments = match layout {
        None => {
            let mut keys = DEFAULT_TOP.to_vec();
            if input.connection.is_some_and(Connection::unhealthy) {
                keys.retain(|key| *key != SegmentKey::Connection);
                keys.insert(1, SegmentKey::Connection);
            }
            keys.into_iter()
                .filter_map(|key| segment(key, input, ctx))
                .collect()
        }
        Some(refs) => pinned(refs, input, ctx),
    };
    let fitted = fit(segments, ctx.width.max(1), text::width(SEPARATOR));
    let mut spans = Vec::new();
    for (index, segment) in fitted.iter().enumerate() {
        if index > 0 {
            spans.push(Span::styled(SEPARATOR, Style::fg(ctx.theme.separator)));
        }
        spans.extend(segment_spans(segment, ctx));
    }
    fit_row(spans, ctx.width)
}

/// The end-of-turn summary line of a [`TurnSummary`] (`❋ 12s · 45 t/s`), or
/// `None` when no segment has anything to say. `layout` `None` is
/// [`DEFAULT_TURN`]. A failed turn shows no rate or price: those figures
/// still describe the turn before it.
#[must_use]
pub fn turn_summary(
    summary: &TurnSummary,
    layout: Option<&[SegmentRef]>,
    ctx: &BarCtx<'_>,
) -> Option<Row> {
    let mut stats = summary.context_stats.clone();
    if summary.outcome == Outcome::Error {
        stats.remove("tokens_per_second");
        stats.remove("cost_usd_last");
    }
    let input = StatusInput {
        usage: UsageFigures::from_stats(&stats),
        model: Some(summary.model.clone()).filter(|model| !model.is_empty()),
        last_turn: summary.duration.map(|duration| LastTurn {
            duration,
            outcome: summary.outcome,
        }),
        scripts: summary.scripts.clone(),
        ..StatusInput::default()
    };
    let (glyph, separator) = if ctx.caps.unicode {
        ("❋", " · ")
    } else {
        ("*", " | ")
    };
    let default_refs: Vec<SegmentRef> = DEFAULT_TURN.iter().copied().map(SegmentRef::Key).collect();
    let segments = pinned(layout.unwrap_or(&default_refs), &input, ctx);
    let body = ctx.width.saturating_sub(text::width(glyph) + 1).max(1);
    let fitted = fit(segments, body, text::width(separator));
    if fitted.is_empty() {
        return None;
    }
    let texts: Vec<&str> = fitted.iter().map(|segment| segment.text.as_str()).collect();
    let line = format!("{glyph} {}", texts.join(separator));
    Some(fit_row(
        [Span::styled(line, Style::fg(ctx.theme.diagnostic))],
        ctx.width,
    ))
}

fn pinned(refs: &[SegmentRef], input: &StatusInput, ctx: &BarCtx<'_>) -> Vec<Segment> {
    let mut shown: Vec<SegmentKey> = Vec::new();
    let mut segments = Vec::new();
    let mut key_segment = |key: SegmentKey| {
        if shown.contains(&key) {
            return None;
        }
        shown.push(key);
        segment(key, input, ctx)
    };
    for item in refs {
        match item {
            SegmentRef::Key(key) => segments.extend(key_segment(*key)),
            SegmentRef::Group(group) => {
                segments.extend(group.members().iter().filter_map(|key| key_segment(*key)));
            }
            SegmentRef::Text(literal) => {
                segments.extend(Segment::new(collapse(literal), Look::Plain))
            }
            SegmentRef::Script(command) => segments.extend(
                input
                    .scripts
                    .iter()
                    .find(|(cached, _)| cached == command)
                    .and_then(|(_, line)| Segment::new(collapse(line), Look::Plain)),
            ),
        }
    }
    segments
}

fn segment(key: SegmentKey, input: &StatusInput, ctx: &BarCtx<'_>) -> Option<Segment> {
    let usage = &input.usage;
    match key {
        SegmentKey::Activity => {
            Segment::new(activity_text(input.activity.as_ref()?, ctx), Look::Activity)
        }
        SegmentKey::Notice => {
            let notice = input.notice.as_ref()?;
            let text = notice_text(notice)?;
            let look = match notice.level {
                NoticeLevel::Error => Look::Error,
                NoticeLevel::Warning => Look::Warning,
                NoticeLevel::Info => Look::Accent,
            };
            Some(Segment {
                text: truncate(&text, NOTICE_MAX_CELLS),
                look,
                keep: true,
            })
        }
        SegmentKey::ContextPercent => context_piece(&usage.context, Piece::Percent, ctx),
        SegmentKey::ContextWindow => context_piece(&usage.context, Piece::Window, ctx),
        SegmentKey::ContextTokens => context_piece(&usage.context, Piece::Tokens, ctx),
        SegmentKey::ContextBar => context_piece(&usage.context, Piece::Bar, ctx),
        SegmentKey::Queued => (input.queued > 0)
            .then(|| Segment::new(format!("queued {}", input.queued), Look::Plain))?,
        SegmentKey::Thread => Segment::new(
            truncate(&collapse(input.thread.as_deref()?), THREAD_MAX_CELLS),
            Look::Plain,
        ),
        SegmentKey::Model => {
            if input.connection == Some(Connection::Disconnected) {
                return None;
            }
            Segment::new(
                truncate(&collapse(input.model.as_deref()?), MODEL_MAX_CELLS),
                Look::Plain,
            )
        }
        SegmentKey::Reasoning => Segment::new(collapse(input.reasoning.as_deref()?), Look::Accent),
        SegmentKey::Tps => {
            let rate = usage.tokens_per_second?;
            let label = if rate >= 10.0 {
                format!("{rate:.0}")
            } else {
                format!("{rate:.1}")
            };
            Segment::new(format!("{label} t/s"), Look::Plain)
        }
        SegmentKey::Connection => Segment::new(input.connection?.bar_label(), Look::Plain),
        SegmentKey::Cwd => Segment::new(cwd_label(input.cwd.as_ref()?), Look::Plain),
        SegmentKey::TurnTime => {
            let turn = input.last_turn?;
            let time = format_duration(turn.duration);
            let text = match turn.outcome {
                Outcome::Cancelled => format!("stopped after {time}"),
                Outcome::Error => format!("failed after {time}"),
                Outcome::None | Outcome::Complete => time,
            };
            Segment::new(text, Look::Plain)
        }
        SegmentKey::Cost => {
            let cost = usage.cost_usd?;
            let text = if cost < 0.095 {
                let text = format!("${cost:.4}");
                if text == "$0.0000" {
                    "<$0.0001".to_owned()
                } else {
                    text
                }
            } else {
                format!("${cost:.2}")
            };
            Segment::new(text, Look::Plain)
        }
        SegmentKey::Brand => Segment::new("Nymeria".to_owned(), Look::Accent),
    }
}

/// A notice as the bar words it, whole; `None` with nothing to say.
fn notice_text(notice: &StatusNotice) -> Option<String> {
    let message = collapse(&notice.text);
    let lead = match notice.level {
        NoticeLevel::Error => "Error: ",
        NoticeLevel::Warning => "Warning: ",
        NoticeLevel::Info => "",
    };
    (!message.is_empty()).then(|| format!("{lead}{message}"))
}

/// Whether the bar cuts this notice on any terminal, however wide.
#[must_use]
pub fn notice_is_cut(notice: &StatusNotice) -> bool {
    notice_text(notice).is_some_and(|text| text::width(&text) > NOTICE_MAX_CELLS)
}

fn activity_text(activity: &Activity, ctx: &BarCtx<'_>) -> String {
    match activity {
        Activity::Ready => "Ready".to_owned(),
        Activity::Busy => ActivityPhase::Processing.label().to_owned(),
        Activity::Working {
            phase,
            elapsed,
            detail,
        } => {
            let frame = spinner_frame(ctx).unwrap_or("");
            let time = format_duration(*elapsed);
            let detail = truncate(&collapse(detail), DETAIL_MAX_CELLS);
            [frame, phase.label(), time.as_str(), detail.as_str()]
                .into_iter()
                .filter(|part| !part.is_empty())
                .collect::<Vec<_>>()
                .join(" ")
        }
    }
}

fn spinner_frame(ctx: &BarCtx<'_>) -> Option<&'static str> {
    let frames: &[&'static str] = if ctx.caps.unicode {
        &UNICODE_FRAMES
    } else {
        &ASCII_FRAMES
    };
    ctx.spinner.map(|index| frames[index % frames.len()])
}

#[derive(Clone, Copy)]
enum Piece {
    Percent,
    Window,
    Tokens,
    Bar,
}

/// One of the context figures (Python's `context_usage_segments`). With a
/// compaction trigger below the window, `ctx N%` is the way to compaction
/// and the tokens and bar measure up to the trigger; otherwise the window
/// is the only limit and `context_window` stays empty rather than repeat
/// `ctx N%`.
fn context_piece(figures: &ContextFigures, piece: Piece, ctx: &BarCtx<'_>) -> Option<Segment> {
    let percent = figures.percent;
    let limit = figures.limit.filter(|limit| *limit != 0.0);
    let (text, window_percent) = match (figures.used, limit, percent) {
        (Some(used), Some(limit), Some(percent)) => {
            let trigger = match figures.trigger {
                Trigger::Tokens(tokens) => Some(tokens),
                Trigger::Off | Trigger::Unknown => None,
            };
            let fraction = trigger
                .filter(|t| *t > 0.0 && *t < limit)
                .map(|t| t / limit);
            let text = match piece {
                Piece::Percent => match (trigger, fraction) {
                    (Some(trigger), Some(_)) => {
                        format!("ctx {:.0}%", (used / trigger * 100.0).clamp(0.0, 100.0))
                    }
                    _ => format!("ctx {percent:.0}%"),
                },
                Piece::Window if fraction.is_some() => {
                    format!("{percent:.0}% of {}", fmt_tokens(limit))
                }
                Piece::Window => String::new(),
                Piece::Tokens => {
                    let cap = if fraction.is_some() {
                        trigger.unwrap_or(limit)
                    } else {
                        limit
                    };
                    format!("{}/{}", fmt_tokens(used), fmt_tokens(cap))
                }
                Piece::Bar => format!("[{}]", context_bar(percent, fraction, ctx.caps)),
            };
            (text, Some(percent))
        }
        (_, _, Some(percent)) => {
            let text = match piece {
                Piece::Percent => format!("ctx {percent:.0}%"),
                Piece::Bar => format!("[{}]", context_bar(percent, None, ctx.caps)),
                Piece::Window | Piece::Tokens => String::new(),
            };
            (text, Some(percent))
        }
        (Some(used), _, None) => {
            let text = match piece {
                // No percentage beside it to say what a bare count counts.
                Piece::Tokens => format!("ctx {}", fmt_tokens(used)),
                Piece::Percent | Piece::Window | Piece::Bar => String::new(),
            };
            (text, None)
        }
        (None, _, None) => return None,
    };
    let look = match window_percent {
        Some(percent) if percent >= 95.0 => Look::Error,
        Some(percent) if percent >= 80.0 => Look::Warning,
        _ => Look::Plain,
    };
    Segment::new(text, look)
}

fn context_bar(percent: f64, fraction: Option<f64>, caps: RenderCaps) -> String {
    const CELLS: usize = 10;
    let scaled = match fraction {
        Some(fraction) if fraction > 0.0 && fraction < 1.0 => {
            (percent / (fraction * 100.0) * 100.0).clamp(0.0, 100.0)
        }
        _ => percent.clamp(0.0, 100.0),
    };
    // Python's round(): half to even, which `{:.0}` formatting also does.
    let filled: usize = format!("{:.0}", scaled / 100.0 * CELLS as f64)
        .parse()
        .unwrap_or(0);
    let filled = filled.min(CELLS);
    let (full, empty) = if caps.unicode {
        ('█', '░')
    } else {
        ('#', '-')
    };
    std::iter::repeat_n(full, filled)
        .chain(std::iter::repeat_n(empty, CELLS - filled))
        .collect()
}

/// A token count in few cells, digits cut and never rounded up: 999, 4.5k,
/// 381k, 1.2M.
fn fmt_tokens(count: f64) -> String {
    let count = if count.is_finite() && count > 0.0 {
        count.trunc() as u64
    } else {
        0
    };
    let tenths = |tenths: u64| {
        let (whole, tenth) = (tenths / 10, tenths % 10);
        if tenth == 0 {
            whole.to_string()
        } else {
            format!("{whole}.{tenth}")
        }
    };
    if count >= 1_000_000 {
        format!("{}M", tenths(count / 100_000))
    } else if count >= 10_000 {
        format!("{}k", count / 1_000)
    } else if count >= 1_000 {
        format!("{}k", tenths(count / 100))
    } else {
        count.to_string()
    }
}

/// `4.2s`, `12s`, `3m05s`, `1h02m`.
fn format_duration(duration: Duration) -> String {
    let seconds = duration.as_secs_f64();
    if seconds < 10.0 {
        return format!("{seconds:.1}s");
    }
    if seconds < 60.0 {
        return format!("{seconds:.0}s");
    }
    let whole = duration.as_secs();
    let (minutes, rest) = (whole / 60, whole % 60);
    if minutes < 60 {
        return format!("{minutes}m{rest:02}s");
    }
    format!("{}h{:02}m", minutes / 60, minutes % 60)
}

/// The working directory, home as `~`; a path wider than 30 columns keeps
/// its end behind `...`, starting at a separator when one falls inside.
fn cwd_label(cwd: &Cwd) -> String {
    let path = collapse(&cwd.path);
    if path.is_empty() {
        return path;
    }
    let home = cwd
        .home
        .as_deref()
        .map(collapse)
        .filter(|home| !home.is_empty());
    let display = match home {
        Some(home) if path == home => "~".to_owned(),
        Some(home) => match path.strip_prefix(home.as_str()) {
            Some(rest) if rest.starts_with(['/', '\\']) => format!("~{rest}"),
            _ => path,
        },
        None => path,
    };
    if text::width(&display) <= CWD_MAX_CELLS {
        return display;
    }
    let budget = CWD_MAX_CELLS - ELLIPSIS.len();
    let mut tail = "";
    let mut at_separator = "";
    for (at, _) in display.char_indices().rev() {
        let candidate = &display[at..];
        if text::width(candidate) > budget {
            break;
        }
        tail = candidate;
        if candidate.starts_with(['/', '\\']) {
            at_separator = candidate;
        }
    }
    let kept = if at_separator.is_empty() {
        tail
    } else {
        at_separator
    };
    format!("{ELLIPSIS}{kept}")
}

/// Python's `_fit_status_segment_records`: the longest leading run that
/// fits; then the cut-not-dropped segment, if one was left out, after
/// dropping segments before it (never the first) until it has 20 columns
/// or its whole text; a first segment wider than the line is cut.
fn fit(segments: Vec<Segment>, width: usize, joint: usize) -> Vec<Segment> {
    let shown: Vec<Segment> = segments
        .into_iter()
        .filter(|segment| !collapse(&segment.text).is_empty())
        .collect();
    let Some(first) = shown.first() else {
        return Vec::new();
    };
    let mut fitted: Vec<Segment> = Vec::new();
    let mut used = 0;
    for segment in &shown {
        let cost = text::width(&segment.text) + if fitted.is_empty() { 0 } else { joint };
        if used + cost > width {
            break;
        }
        fitted.push(segment.clone());
        used += cost;
    }
    if fitted.is_empty() {
        let mut text = truncate(&first.text, width).trim_end().to_owned();
        if text.is_empty() {
            // A wide first character in a line too narrow for it.
            text = ELLIPSIS[..width.min(ELLIPSIS.len())].to_owned();
        }
        return vec![Segment {
            text,
            ..first.clone()
        }];
    }
    let Some(keeper) = shown[fitted.len()..].iter().find(|segment| segment.keep) else {
        return fitted;
    };
    let room = |run: &[Segment]| {
        let used: usize = run.iter().map(|segment| text::width(&segment.text)).sum();
        width.saturating_sub(used + joint * run.len())
    };
    let wanted = text::width(&keeper.text).min(NOTICE_MIN_CELLS);
    let mut run = fitted.clone();
    while run.len() > 1 && room(&run) < wanted {
        run.pop();
    }
    let space = room(&run);
    // Python also gives up here on a notice of three cells or fewer that
    // fits whole: that one shows.
    if space <= ELLIPSIS.len() && space < text::width(&keeper.text) {
        return fitted;
    }
    run.push(Segment {
        text: truncate(&keeper.text, space),
        ..keeper.clone()
    });
    run
}

fn segment_spans(segment: &Segment, ctx: &BarCtx<'_>) -> Vec<Span> {
    let theme = ctx.theme;
    let style = |color| Style::fg(color);
    match segment.look {
        Look::Plain => vec![Span::styled(segment.text.clone(), style(theme.status_fg))],
        Look::Accent => vec![Span::styled(
            segment.text.clone(),
            style(theme.status_accent),
        )],
        Look::Warning => vec![Span::styled(segment.text.clone(), style(theme.prompt_busy))],
        Look::Error => vec![Span::styled(segment.text.clone(), style(theme.error))],
        Look::Activity => {
            let accent = style(theme.status_accent);
            if let Some(frame) = spinner_frame(ctx) {
                if segment.text == frame {
                    return vec![Span::styled(frame, style(theme.spinner))];
                }
                if let Some(rest) = segment
                    .text
                    .strip_prefix(frame)
                    .and_then(|rest| rest.strip_prefix(' '))
                {
                    return vec![
                        Span::styled(frame, style(theme.spinner)),
                        Span::styled(" ", style(theme.status_fg)),
                        Span::styled(rest, accent),
                    ];
                }
            }
            vec![Span::styled(segment.text.clone(), accent)]
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn token_counts_are_cut_not_rounded() {
        assert_eq!(fmt_tokens(999.0), "999");
        assert_eq!(fmt_tokens(4_560.0), "4.5k");
        assert_eq!(fmt_tokens(9_999.0), "9.9k");
        assert_eq!(fmt_tokens(5_000.0), "5k");
        assert_eq!(fmt_tokens(381_700.0), "381k");
        assert_eq!(fmt_tokens(1_250_000.0), "1.2M");
        assert_eq!(fmt_tokens(1_000_000.0), "1M");
        assert_eq!(fmt_tokens(-3.0), "0");
    }

    #[test]
    fn durations_read_as_python_formats_them() {
        let ms = Duration::from_millis;
        assert_eq!(format_duration(ms(4_250)), "4.2s", "half to even");
        assert_eq!(format_duration(ms(12_400)), "12s");
        assert_eq!(format_duration(ms(185_000)), "3m05s");
        assert_eq!(format_duration(ms(3_725_000)), "1h02m");
    }

    #[test]
    fn long_titles_and_models_are_cut_to_their_caps() {
        let theme = Theme::default();
        let ctx = BarCtx {
            width: 500,
            theme: &theme,
            caps: RenderCaps {
                unicode: true,
                hyperlinks: false,
                color: true,
            },
            spinner: None,
        };
        let input = StatusInput {
            thread: Some("t".repeat(45)),
            model: Some("m".repeat(45)),
            ..StatusInput::default()
        };
        let text = |key| segment(key, &input, &ctx).map(|segment| segment.text);
        assert_eq!(
            text(SegmentKey::Thread),
            Some(format!("{}...", "t".repeat(27)))
        );
        assert_eq!(
            text(SegmentKey::Model),
            Some(format!("{}...", "m".repeat(37)))
        );
    }

    #[test]
    fn cwd_keeps_its_end_from_a_separator() {
        let cwd = |path: &str| Cwd {
            path: path.to_owned(),
            home: Some("/home/me".to_owned()),
        };
        assert_eq!(cwd_label(&cwd("/home/me")), "~");
        assert_eq!(cwd_label(&cwd("/home/me/src")), "~/src");
        assert_eq!(cwd_label(&cwd("/home/meow")), "/home/meow");
        assert_eq!(
            cwd_label(&cwd("/home/me/projects/nymeria/crates/nym-render")),
            ".../nymeria/crates/nym-render"
        );
    }
}
