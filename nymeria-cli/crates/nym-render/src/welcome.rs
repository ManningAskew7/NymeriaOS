//! The welcome panel printed when a session starts (the Python client's
//! `rendering/welcome.py`, `_render_header_snapshot`): the wolf, the name,
//! then one row per fact about the thread, or while none is open about the
//! account, footers for configuration flags and sections the overview could
//! not build, and how to begin.
//!
//! A fact whose data is missing ([`None`]) has no row: a failed overview
//! leaves the thread, the backend and the warning footer, never zero counts
//! that read as real. The panel is never wider than the terminal at any
//! width; the wolf shows only where it fits and the terminal draws Unicode.

use nym_core::event::JsonMap;
use nym_core::pytext::title_case;
use nym_core::row::{Attrs, Color, Row, Span, Style};
use nym_core::text::{self, ELLIPSIS, one_line, short_id, truncate};

use crate::overview::{adaptive_effort, first_number};
use crate::plain::{fit_row, wrap};
use crate::status::Connection;
use crate::theme::RenderCaps;

/// Everything the panel shows: [`WelcomeInfo::from_overview`] builds it
/// from `GET /threads/{id}/overview` and the health check, and
/// [`WelcomeInfo::from_account`] from `GET /overview` while no thread is
/// open.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct WelcomeInfo {
    pub thread_id: String,
    pub title: Option<String>,
    pub platform: Option<String>,
    pub pinned: bool,
    /// Set when the thread is callable.
    pub callable: Option<CallableInfo>,
    pub provider: Option<String>,
    /// The API mode label shown after the provider: `(Messages)`.
    pub api_mode: Option<String>,
    pub model: Option<String>,
    /// The reasoning setting as the server labels it (`xhigh`,
    /// `adaptive (high)`, `off`).
    pub thinking: Option<String>,
    pub context: Option<WelcomeContext>,
    pub tools: Option<ToolCounts>,
    pub skills: Option<SkillCounts>,
    pub todos: Option<LabelCount>,
    pub triggers: Option<LabelCount>,
    pub user: Option<UserInfo>,
    /// Empty for a local backend.
    pub backend_url: String,
    pub connection: Connection,
    /// Configuration flags for the `Config` footer, most important first.
    pub flags: Vec<String>,
    /// What could not be read of the overview (the names of its sections),
    /// for the `Warning` footer.
    pub failures: Vec<String>,
    /// Set while no thread is open: the panel is about the account then, so
    /// it has no Thread row, and `todos` and `triggers` count those of every
    /// thread.
    pub account: Option<AccountInfo>,
}

/// What the panel shows of the account beside the facts it shares with a
/// thread's.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct AccountInfo {
    pub threads: Option<ThreadCounts>,
    /// The task of the todo that is due next, when one has a time set.
    pub next_todo: Option<String>,
    /// The backend's version; empty when it gave none.
    pub version: String,
    pub starter: Option<Starter>,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ThreadCounts {
    pub total: i64,
    /// Those a turn is running on.
    pub working: i64,
}

/// A way to begin a new thread: a question it asks, and the opening of a
/// message that answers it.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Starter {
    pub question: String,
    pub prompt: String,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct CallableInfo {
    pub name: String,
    pub team: String,
}

/// The context figures as the panel shows them.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct WelcomeContext {
    pub tokens: Option<i64>,
    pub limit: Option<i64>,
    /// Percent of the window in use, 0 to 100.
    pub percent: Option<f64>,
    pub compactions: Option<i64>,
}

impl WelcomeContext {
    /// The figures of the overview's `context` section (Python's
    /// `_snapshot_from_overview` and `_context_percent`).
    #[must_use]
    pub fn from_stats(stats: &JsonMap) -> Self {
        let tokens = first_number(stats, &["total_tokens", "used_tokens", "context_tokens"]);
        let limit = first_number(stats, &["context_limit", "max_tokens", "context_window"]);
        let percent = match first_number(stats, &["usage_percentage", "percent_used", "percent"]) {
            Some(percent) if percent > 0.0 && percent <= 1.0 => Some(percent * 100.0),
            Some(percent) => Some(percent),
            None => match (tokens, limit) {
                (Some(used), Some(limit)) if limit != 0.0 => Some(used / limit * 100.0),
                _ => None,
            },
        };
        Self {
            tokens: tokens.map(whole),
            limit: limit.map(whole),
            percent,
            compactions: first_number(stats, &["compaction_count", "compactions"]).map(whole),
        }
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ToolCounts {
    pub builtin: i64,
    pub mcp: i64,
    pub callable: i64,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct SkillCounts {
    pub skills: i64,
    pub kits: i64,
}

/// A count with the first few labels (`active_count`, `first_labels`).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct LabelCount {
    pub count: i64,
    pub labels: Vec<String>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct UserInfo {
    /// The display name, else the user id.
    pub name: String,
    pub role: String,
}

/// The panel's last lines: how to begin.
const BEGIN: &str = "Type a message. / lists the commands, help lists the keys.";
/// The same while no thread is open.
const BEGIN_NEW: [&str; 2] = [
    "A new thread starts with your first message.",
    "/ lists the commands, help lists the keys.",
];
/// The most columns a starter's question or prompt takes, over all its rows.
const STARTER_WIDTH: usize = 160;
const MAX_WIDTH: usize = 79;
const LABEL_WIDTH: usize = 11;
/// Below this content width the label column drops its indent and narrows.
const WIDE_CONTENT: usize = 30;
const ART_WIDTH: usize = 40;
const BORDER: Color = Color::Indexed(7);
const RULE: Color = Color::Indexed(59);
const VALUE: Color = Color::Indexed(249);

const WOLF: [&str; 16] = [
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⣾⣇⠀⣠⣶⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣼⠟⠀⣿⣼⣿⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠠⣤⣶⣾⣿⡟⣼⡄⠙⠙⠛⠿⣦⣄⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣠⣴⣾⡛⠁⣿⡇⠛⠁⠀⠀⠀⠀⠈⠻⣧⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢉⣽⡿⠛⠁⠠⠋⠀⠀⠀⠀⠀⠀⠙⢷⣆⠻⣧⣄⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠠⠾⣿⣿⠆⠀⠀⣠⠂⢀⣴⠏⠀⠀⠀⠀⠀⠀⠀⠀⠉⠻⣶⣄⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⢀⣼⡟⠁⠀⠀⢰⡇⠐⣹⣏⣀⡄⠀⠀⠀⠀⣀⠀⠀⠀⢈⣿⠏⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⣠⡿⠋⠀⢠⠀⠀⢿⡇⠀⡿⢻⡟⠀⠀⢠⣾⠟⠛⠛⠛⠛⠋⠁⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⢀⡠⠞⠋⠀⠀⠀⠘⣇⠀⠘⣿⡄⠀⠘⣧⠀⠀⣾⡇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⣷⡀⠈⢿⣦⠀⠘⡆⠀⢹⣷⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠈⢻⣦⠀⢻⣧⠀⠙⠀⡈⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠹⣧⠀⢿⡇⠀⢠⣷⣿⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣿⠀⢸⡿⢀⣼⣿⠇⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⣿⠀⣾⣧⡾⠃⠋⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠃⣰⡿⠋⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
    "⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠘⠁⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀⠀",
];

/// The panel's rows at `width`, with a blank row before and after it.
#[must_use]
pub fn welcome_panel(info: &WelcomeInfo, width: usize, caps: RenderCaps) -> Vec<Row> {
    let width = width.max(1);
    let panel = width.min(MAX_WIDTH);
    // A box needs its two borders and two padding columns around content.
    let boxed = panel >= 8;
    let content = if boxed { panel - 4 } else { width };
    let body = body_rows(info, content, caps);
    let mut rows = vec![Row::blank()];
    if boxed {
        rows.extend(framed(body, content, caps));
    } else {
        rows.extend(body);
    }
    rows.push(Row::blank());
    rows
}

fn body_rows(info: &WelcomeInfo, width: usize, caps: RenderCaps) -> Vec<Row> {
    let title = Style::fg(BORDER).attr(Attrs::BOLD);
    let mut rows = Vec::new();
    if caps.unicode && width >= ART_WIDTH {
        for line in WOLF {
            rows.push(centered(line, width, title));
        }
    }
    rows.push(centered("N Y M E R I A", width, title));
    rows.push(rule(width, caps));
    let label_cols = if width >= WIDE_CONTENT {
        LABEL_WIDTH + 2
    } else {
        9
    };
    for (label, value) in facts(info, caps) {
        rows.push(labelled(label, &value, width, label_cols));
    }
    let footers = footers(info, width, label_cols);
    if !footers.is_empty() {
        rows.push(rule(width, caps));
        rows.extend(footers);
    }
    rows.push(rule(width, caps));
    for (text, style) in closing(info) {
        if text.is_empty() {
            rows.push(Row::blank());
        }
        rows.extend(
            wrap(&text, width)
                .iter()
                .map(|line| centered(line, width, style)),
        );
    }
    rows
}

/// How to begin, one text a line, an empty one a blank row. With no thread
/// open: that a message makes one, and one to make it with.
fn closing(info: &WelcomeInfo) -> Vec<(String, Style)> {
    let value = Style::fg(VALUE);
    let Some(account) = &info.account else {
        return vec![(BEGIN.to_owned(), value)];
    };
    let mut lines = BEGIN_NEW.map(|text| (text.to_owned(), value)).to_vec();
    if let Some(starter) = &account.starter {
        // Left open, as a message the user finishes.
        let prompt = format!("{} {ELLIPSIS}", one_line(&starter.prompt));
        lines.extend([
            (String::new(), value),
            (
                truncate(&one_line(&starter.question), STARTER_WIDTH),
                value.attr(Attrs::BOLD),
            ),
            (truncate(&prompt, STARTER_WIDTH), value),
        ]);
    }
    lines
}

/// The fact rows, in the Python client's order.
fn facts(info: &WelcomeInfo, caps: RenderCaps) -> Vec<(&'static str, String)> {
    let dot = if caps.unicode { " · " } else { " - " };
    let disconnected = info.connection == Connection::Disconnected;
    let account = info.account.as_ref();
    let mut out = Vec::new();

    let short = short_id(&one_line(&info.thread_id));
    let callable = info.callable.as_ref().map(|callable| {
        let mut parts = vec!["callable".to_owned()];
        parts.extend(Some(one_line(&callable.name)).filter(|name| !name.is_empty()));
        parts.extend(
            Some(one_line(&callable.team))
                .filter(|team| !team.is_empty())
                .map(|team| format!("team {team}")),
        );
        parts.join(" ")
    });
    let mut thread = vec![
        info.title.as_deref().map(one_line).unwrap_or_default(),
        short,
        info.platform.as_deref().map(one_line).unwrap_or_default(),
        if info.pinned {
            "pinned".to_owned()
        } else {
            String::new()
        },
        callable.unwrap_or_default(),
    ];
    thread.dedup();
    if account.is_none() {
        out.push(("Thread", joined(&thread, dot)));
    }

    if disconnected {
        out.push(("Provider", "not connected".to_owned()));
        out.push(("Model", "not connected".to_owned()));
    } else {
        if let Some(provider) = info.provider.as_deref().map(one_line) {
            out.push(("Provider", with_note(provider, info.api_mode.as_deref())));
        }
        if let Some(model) = info.model.as_deref().map(one_line) {
            let thinking = info.thinking.as_deref().map(thinking_label);
            out.push(("Model", with_note(model, thinking.as_deref())));
        }
    }
    if let Some(context) = &info.context {
        out.push(("Context", context_text(context, dot)));
    }
    if let Some(tools) = &info.tools {
        out.push((
            "Tools",
            format!(
                "{}{dot}{}{dot}{} callable",
                text::counted(tools.builtin, "tool", "tools"),
                text::counted(tools.mcp, "MCP tool", "MCP tools"),
                tools.callable
            ),
        ));
    }
    if let Some(skills) = &info.skills {
        out.push((
            "Skills",
            format!(
                "{}{dot}{}",
                text::counted(skills.skills, "skill", "skills"),
                text::counted(skills.kits, "kit", "kits")
            ),
        ));
    }
    if let Some(threads) = account.and_then(|account| account.threads) {
        out.push(("Threads", threads_text(threads, dot)));
    }
    if let Some(todos) = &info.todos {
        let value = match account {
            Some(account) => account_todos(todos.count, account.next_todo.as_deref(), dot),
            None => label_summary(todos),
        };
        out.push(("Todos", value));
    }
    if let Some(triggers) = &info.triggers {
        let value = match account {
            Some(_) if triggers.count > 0 => format!("{} on", text::grouped(triggers.count)),
            Some(_) => "none".to_owned(),
            None => label_summary(triggers),
        };
        out.push(("Triggers", value));
    }
    if let Some(team) = info
        .callable
        .as_ref()
        .map(|callable| one_line(&callable.team))
        .filter(|team| !team.is_empty())
    {
        out.push(("Team", team));
    }
    if let Some(user) = &info.user {
        out.push((
            "User",
            joined(&[one_line(&user.name), one_line(&user.role)], dot),
        ));
    }
    let url = one_line(&info.backend_url);
    let backend = if url.is_empty() {
        "local".to_owned()
    } else {
        url
    };
    let version = account
        .map(|account| one_line(&account.version))
        .filter(|version| !version.is_empty())
        .map(|version| format!("v{version}"));
    out.push((
        "Backend",
        joined(
            &[
                backend,
                info.connection.label(),
                version.unwrap_or_default(),
            ],
            dot,
        ),
    ));
    out
}

fn footers(info: &WelcomeInfo, width: usize, label_cols: usize) -> Vec<Row> {
    let mut rows = Vec::new();
    let flags: Vec<String> = info
        .flags
        .iter()
        .map(|flag| one_line(flag))
        .filter(|flag| !flag.is_empty())
        .collect();
    // Whole flags only: drop from the end until the rest fits, two columns
    // short of the value column as in the Python client.
    let room = width.saturating_sub(label_cols + 2).max(1);
    let shown = (0..=flags.len())
        .rev()
        .map(|count| flags[..count].join("  "))
        .find(|joined| !joined.is_empty() && text::width(joined) <= room);
    if let Some(flags) = shown {
        rows.push(labelled("Config", &flags, width, label_cols));
    }
    let failures: Vec<String> = info
        .failures
        .iter()
        .map(|name| one_line(name))
        .filter(|name| !name.is_empty())
        .collect();
    if !failures.is_empty() {
        rows.push(labelled(
            "Warning",
            &format!("could not read {}", failures.join(", ")),
            width,
            label_cols,
        ));
    }
    rows
}

/// `  Label      value`: the label bold in its column, the value cut to the
/// rest of the row.
fn labelled(label: &str, value: &str, width: usize, label_cols: usize) -> Row {
    let column = if label_cols > LABEL_WIDTH {
        format!("  {label:<LABEL_WIDTH$}")
    } else {
        format!("{label:<0$}", label_cols)
    };
    let value = truncate(value, width.saturating_sub(label_cols).max(1));
    fit_row(
        [
            Span::styled(column, Style::fg(BORDER).attr(Attrs::BOLD)),
            Span::styled(value, Style::fg(VALUE)),
        ],
        width,
    )
}

fn centered(line: &str, width: usize, style: Style) -> Row {
    let pad = width.saturating_sub(text::width(line)) / 2;
    fit_row(
        [Span::plain(" ".repeat(pad)), Span::styled(line, style)],
        width,
    )
}

fn rule(width: usize, caps: RenderCaps) -> Row {
    let glyph = if caps.unicode { "─" } else { "-" };
    Row::from_spans(vec![Span::styled(glyph.repeat(width), Style::fg(RULE))])
}

/// The body inside a square box with one column of padding each side.
fn framed(body: Vec<Row>, content: usize, caps: RenderCaps) -> Vec<Row> {
    let (top_left, top_right, bottom_left, bottom_right, across, side) = if caps.unicode {
        ("┌", "┐", "└", "┘", "─", "│")
    } else {
        ("+", "+", "+", "+", "-", "|")
    };
    let border = Style::fg(BORDER);
    let edge = |left: &str, right: &str| {
        Row::from_spans(vec![Span::styled(
            format!("{left}{}{right}", across.repeat(content + 2)),
            border,
        )])
    };
    let mut rows = vec![edge(top_left, top_right)];
    for row in body {
        let pad = content.saturating_sub(row.width());
        let mut spans = vec![Span::styled(side, border), Span::plain(" ")];
        spans.extend(row.spans);
        spans.push(Span::plain(" ".repeat(pad + 1)));
        spans.push(Span::styled(side, border));
        rows.push(Row::from_spans(spans));
    }
    rows.push(edge(bottom_left, bottom_right));
    rows
}

fn joined(parts: &[String], separator: &str) -> String {
    parts
        .iter()
        .filter(|part| !part.is_empty())
        .map(String::as_str)
        .collect::<Vec<_>>()
        .join(separator)
}

/// `value (note)`, or the value alone when the note is empty.
fn with_note(value: String, note: Option<&str>) -> String {
    match note.map(one_line).filter(|note| !note.is_empty()) {
        Some(note) => format!("{value} ({note})"),
        None => value,
    }
}

fn context_text(context: &WelcomeContext, dot: &str) -> String {
    let mut parts = Vec::new();
    match (context.tokens, context.limit) {
        (Some(tokens), Some(limit)) => {
            parts.push(format!(
                "{} / {}",
                text::grouped(tokens),
                text::grouped(limit)
            ));
        }
        (Some(tokens), None) => parts.push(text::grouped(tokens)),
        _ => {}
    }
    if let Some(percent) = context.percent {
        parts.push(format!("({percent:.0}%)"));
    }
    if let Some(count) = context.compactions {
        parts.push(format!(
            "{}{}",
            dot.trim_start(),
            text::counted(count, "compaction", "compactions")
        ));
    }
    if parts.is_empty() {
        "unknown".to_owned()
    } else {
        parts.join(" ")
    }
}

/// `none yet`, or `12 · 1 working now`.
fn threads_text(threads: ThreadCounts, dot: &str) -> String {
    if threads.total <= 0 {
        return "none yet".to_owned();
    }
    let working = if threads.working > 0 {
        format!("{} working now", text::grouped(threads.working))
    } else {
        String::new()
    };
    joined(&[text::grouped(threads.total), working], dot)
}

/// `none`, or `4 open · next: the task`.
fn account_todos(open: i64, next: Option<&str>, dot: &str) -> String {
    if open <= 0 {
        return "none".to_owned();
    }
    let next = next
        .map(one_line)
        .filter(|task| !task.is_empty())
        .map(|task| format!("next: {task}"));
    joined(
        &[
            format!("{} open", text::grouped(open)),
            next.unwrap_or_default(),
        ],
        dot,
    )
}

/// `none`, or `a, b, +3 more`.
fn label_summary(summary: &LabelCount) -> String {
    if summary.count <= 0 {
        return "none".to_owned();
    }
    let mut parts: Vec<String> = summary
        .labels
        .iter()
        .take(2)
        .map(|label| one_line(label))
        .collect();
    let remaining = summary.count - parts.len() as i64;
    if remaining > 0 {
        parts.push(format!("+{remaining} more"));
    }
    parts.join(", ")
}

/// Python's `_thinking_label`: nothing for off, `XHigh`, `Adaptive High`,
/// otherwise title case.
fn thinking_label(raw: &str) -> String {
    let value = one_line(raw);
    let lower = value.to_lowercase();
    if value.is_empty() || lower == "off" {
        return String::new();
    }
    if let Some(effort) = adaptive_effort(&value) {
        return format!("Adaptive {}", title_case(effort)).trim().to_owned();
    }
    if lower == "xhigh" {
        return "XHigh".to_owned();
    }
    title_case(&value)
}

/// Python's `int()` of a float: toward zero.
fn whole(value: f64) -> i64 {
    value.trunc() as i64
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn thinking_labels_read_like_the_python_client() {
        assert_eq!(thinking_label("off"), "");
        assert_eq!(thinking_label("xhigh"), "XHigh");
        assert_eq!(thinking_label("adaptive (high)"), "Adaptive High");
        assert_eq!(thinking_label("Adaptive"), "Adaptive");
        assert_eq!(thinking_label("medium-high"), "Medium-High");
    }

    #[test]
    fn label_summaries_show_two_labels_and_the_rest_counted() {
        let summary = |count, labels: &[&str]| LabelCount {
            count,
            labels: labels.iter().map(|label| (*label).to_owned()).collect(),
        };
        assert_eq!(label_summary(&summary(0, &["a"])), "none");
        assert_eq!(
            label_summary(&summary(4, &["a", "b", "c"])),
            "a, b, +2 more"
        );
        assert_eq!(label_summary(&summary(3, &[])), "+3 more");
    }

    #[test]
    fn one_of_a_thing_is_said_in_the_singular() {
        let info = WelcomeInfo {
            context: Some(WelcomeContext {
                tokens: Some(2_000),
                limit: Some(200_000),
                percent: Some(1.0),
                compactions: Some(1),
            }),
            tools: Some(ToolCounts {
                builtin: 1,
                mcp: 1,
                callable: 0,
            }),
            skills: Some(SkillCounts { skills: 1, kits: 9 }),
            ..WelcomeInfo::default()
        };
        let caps = RenderCaps {
            unicode: true,
            hyperlinks: false,
            color: true,
        };
        let rows = facts(&info, caps);
        let value = |label: &str| {
            let found = rows.iter().find(|(name, _)| *name == label);
            found.map(|(_, value)| value.as_str())
        };
        assert_eq!(
            value("Context"),
            Some("2,000 / 200,000 (1%) · 1 compaction")
        );
        assert_eq!(value("Tools"), Some("1 tool · 1 MCP tool · 0 callable"));
        assert_eq!(value("Skills"), Some("1 skill · 9 kits"));
    }

    #[test]
    fn flags_fill_the_narrow_value_column() {
        // At 28 columns the content is 24 wide and the label column 9, so
        // 13 columns are left for flags: the first fits whole, the second
        // does not.
        let info = WelcomeInfo {
            flags: vec!["instructions".to_owned(), "TODOs".to_owned()],
            ..WelcomeInfo::default()
        };
        let caps = RenderCaps {
            unicode: true,
            hyperlinks: false,
            color: true,
        };
        let rows: Vec<String> = welcome_panel(&info, 28, caps)
            .iter()
            .map(Row::text)
            .filter(|row| row.contains("Config"))
            .collect();
        assert_eq!(rows, ["│ Config   instructions    │"]);
    }

    #[test]
    fn context_figures_follow_the_overview_keys() {
        let stats: JsonMap = serde_json::from_str(
            r#"{"total_tokens": 1500.7, "context_limit": 200000, "usage_percentage": 0.25, "compaction_count": 2}"#,
        )
        .unwrap();
        let context = WelcomeContext::from_stats(&stats);
        assert_eq!(context.tokens, Some(1_500));
        assert_eq!(
            context.percent,
            Some(25.0),
            "a fraction reads as a percentage"
        );
        assert_eq!(
            context_text(&context, " · "),
            "1,500 / 200,000 (25%) · 2 compactions"
        );
        assert_eq!(context_text(&WelcomeContext::default(), " · "), "unknown");
    }
}
