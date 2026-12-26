//! Which segments each bar shows: a [`StatusBarLayout`], the `status_bar`
//! section of `cli.json`. The Python client's `statusbar_config.py` reads and
//! writes it too, so the grammar and the JSON shape are that module's.

use std::fmt;

use nym_core::event::JsonMap;
use nym_core::pytext;
use serde_json::Value;

/// Built-in segments, by their `cli.json` names.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum SegmentKey {
    /// `activity`: spinner, phase label, elapsed time, detail; or `Ready`.
    Activity,
    /// `notice`: a warning or error for a few seconds. Cut, never dropped.
    Notice,
    /// `model_effort`: `claude-opus-5-6/medium`; left out while disconnected.
    ModelEffort,
    /// `context_usage`: `35k/200k/1M [██░░░░░░░░]`, the tokens in use, where
    /// compaction starts, and the model's window.
    ContextUsage,
    /// `queued`: `queued 2`.
    Queued,
    /// `active_threads`: `Active threads 3`, the user's other threads that
    /// are working or worked lately.
    ActiveThreads,
    /// `connection`: `api 249ms`, `api error`, `disconnected`, `local`.
    Connection,
    /// `thread`: the thread title (extra).
    Thread,
    /// `model`: the model id; left out while disconnected (extra).
    Model,
    /// `reasoning`: the thinking label (extra).
    Reasoning,
    /// `context_percent`: `ctx 45%` (extra).
    ContextPercent,
    /// `context_tokens`: `181k/400k` (extra).
    ContextTokens,
    /// `tps`: `45 t/s` (extra).
    Tps,
    /// `cwd`: the working directory, home as `~`, its end kept (extra).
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
pub const DEFAULT_TOP: [SegmentKey; 7] = [
    SegmentKey::Activity,
    SegmentKey::Notice,
    SegmentKey::ModelEffort,
    SegmentKey::ContextUsage,
    SegmentKey::Queued,
    SegmentKey::ActiveThreads,
    SegmentKey::Connection,
];

/// The default end-of-turn summary line.
pub const DEFAULT_TURN: [SegmentKey; 2] = [SegmentKey::TurnTime, SegmentKey::Tps];

/// Segments a pinned layout can name that the default bar never shows: the
/// thread, the directory and the single figures the default ones combine
/// (the Python client's default bar, so layouts saved with them still work),
/// the summary line's defaults, the brand.
pub const EXTRA_SEGMENTS: [SegmentKey; 12] = [
    SegmentKey::Thread,
    SegmentKey::Model,
    SegmentKey::Reasoning,
    SegmentKey::ContextPercent,
    SegmentKey::ContextTokens,
    SegmentKey::Tps,
    SegmentKey::Cwd,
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
            Self::ModelEffort => "model_effort",
            Self::ContextUsage => "context_usage",
            Self::ActiveThreads => "active_threads",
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
pub(super) const SCRIPT_PREFIX: &str = "script:";

/// One entry of a configured layout (`cli.json` `status_bar`). A key named
/// twice (directly or through a group) shows once, at its first place.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SegmentRef {
    Key(SegmentKey),
    Group(SegmentGroup),
    /// `text:<literal>`: the literal as written after the prefix.
    Text(String),
    /// `script:<command>`: the whole rest of the ref is the command; shows
    /// its last line from [`super::StatusInput::scripts`].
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
        let trimmed = pytext::strip(raw);
        if trimmed.is_empty() {
            return Err("A segment name is missing.".to_owned());
        }
        if let Some(literal) = trimmed.strip_prefix(TEXT_PREFIX) {
            return if pytext::strip(literal).is_empty() {
                Err("text: needs some text, e.g. text:hello".to_owned())
            } else {
                Ok(Self::Text(literal.to_owned()))
            };
        }
        if let Some(command) = trimmed.strip_prefix(SCRIPT_PREFIX) {
            return if pytext::strip(command).is_empty() {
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

/// Every name a ref may use: the default segments, the extras, the groups.
fn all_ref_names() -> Vec<&'static str> {
    DEFAULT_TOP
        .iter()
        .chain(&EXTRA_SEGMENTS)
        .map(|key| key.name())
        .chain([SegmentGroup::Context.name()])
        .collect()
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
        match pytext::strip(raw).to_lowercase().as_str() {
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

pub(super) fn ref_list(refs: &[SegmentRef]) -> Value {
    Value::Array(refs.iter().map(|item| item.to_string().into()).collect())
}
