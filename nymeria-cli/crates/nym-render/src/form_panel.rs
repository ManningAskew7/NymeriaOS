//! The form panel, as the Python client draws it (`rendering/form_panel.py`),
//! from plain view data: the form engine owns the state (drafts, toggles,
//! the cursor), this module only draws what it is handed.
//!
//! Top to bottom: the title (with the cursor's place in a list), the tabs as
//! a step rail when there is more than one, the active tab's typed input or
//! action line, its options in a window of at most ten rows with a count of
//! the rows hidden above and below, and a footer naming the keys.
//!
//! ```text
//! Model  (2/3)
//!  Provider    Model    Effort
//! Filter: claude
//!   ◉ claude-opus-5    deep   the largest one
//! › ○ claude-sonnet-5  fast   for most work
//!   ○ claude-haiku-5   quick  for short answers
//! ↑↓ move · Enter set · Esc close
//! ```
//!
//! A text field's value is never drawn here: the composer holds it (masked
//! when the field is secret, see `composer.rs`), and this panel says only
//! how many characters were typed.

use nym_core::row::{Attrs, Row, Span, Style};

use crate::footer::FooterCtx;
use crate::plain::{collapse, fit_row, live_row, truncate};
use crate::slash_panel::window_start;
use crate::theme::Theme;

/// Option rows that show at most.
const MAX_OPTION_ROWS: usize = 10;
const NAME_MIN_WIDTH: usize = 14;
const NAME_MAX_WIDTH: usize = 48;
/// The widest column kept for the metas when the descriptions are drawn
/// beside them, and the least room a description is worth.
const META_MAX_WIDTH: usize = 24;
const DESCRIPTION_MIN_WIDTH: usize = 16;
const GUTTER: usize = 2;

/// An open form, as the panel draws it. All text is the server's; it is
/// cleaned here.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct FormView {
    pub title: String,
    /// The tabs' labels, in order: the step rail, drawn only with two or
    /// more.
    pub tabs: Vec<String>,
    /// Index into `tabs` of the active tab (clamped).
    pub active_tab: usize,
    /// What the active tab holds.
    pub body: FormBody,
    /// The session's words for the footer (the server's own, or the step's
    /// default), drawn instead of the panel's keys but never while `busy`.
    /// They may use the Unicode key glyphs: an ASCII terminal gets them
    /// spelled out here. Empty: the panel's keys for the body.
    pub footer_hint: String,
    /// Submitted: the panel is a frozen snapshot and says what became of
    /// the step.
    pub busy: bool,
    /// While `busy`, what the step waits behind (`/status`), when it was not
    /// sent yet: Escape then drops it. `None`: it is on its way.
    pub waiting_for: Option<String>,
}

/// The active tab of a form.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum FormBody {
    /// Options to pick from, with or without a filter line.
    List(FormList),
    /// A text field fed by the composer.
    Text(FormText),
    /// A tab with no field: Enter runs it. `description` says what it does.
    Action { description: String },
}

impl Default for FormBody {
    fn default() -> Self {
        Self::Action {
            description: String::new(),
        }
    }
}

/// An option list: radio (one value) or checkbox (several).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct FormList {
    /// Checkbox rows (`[x]`, several values) instead of radio rows (`◉`,
    /// one value).
    pub checkbox: bool,
    /// The filter line, when the tab has a search field.
    pub filter: Option<FormFilter>,
    /// The options the filter leaves, in order.
    pub options: Vec<FormOptionView>,
    /// Index into `options` of the cursor's row (clamped).
    pub cursor: usize,
}

/// A list's search field: what is typed, or the placeholder when nothing is.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct FormFilter {
    pub text: String,
    pub placeholder: String,
}

/// One option row.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct FormOptionView {
    pub label: String,
    /// Drawn after the label.
    pub meta: String,
    /// Drawn after `meta` when the row has room for both, and in its place
    /// when it is empty.
    pub description: String,
    /// The value set now: a radio row's mark (`◉`).
    pub current: bool,
    /// Toggled on: a checkbox row's mark (`[x]`).
    pub checked: bool,
}

/// A text field. Its value lives in the composer; only its length is here.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct FormText {
    /// The field's name, shown on the composer's top rule
    /// (`PromptState::Form`), not in this panel.
    pub label: String,
    pub placeholder: String,
    /// The row's words while nothing is typed, for a question of this
    /// client's own. Empty: what to do in general, and the placeholder as
    /// an example.
    pub instruction: String,
    /// The composer masks what is typed.
    pub secret: bool,
    /// Characters typed so far (Unicode scalar values, as Python's `len`).
    pub typed_chars: usize,
}

/// The panel at most `max_rows` rows tall (from `footer::panel_room`).
///
/// With less room than it needs, the panel gives way in this order: the
/// option rows narrow around the cursor's row down to that one row, then
/// the footer, the step rail, the hidden-rows count, the filter line and
/// the title go. What is left last is the cursor's row (or `No matches`),
/// a text field's instruction or an action's line. Each row is one
/// terminal row no wider than the width; only the active tab's label may
/// end in a space, which shows (it has a background, or brackets where the
/// terminal has no color or only ASCII).
///
/// ```ignore
/// let room = footer::panel_room(capacity, composer.text_rows(), below.len());
/// below.extend(form_panel_rows(&view, room, &footer_ctx));
/// ```
#[must_use]
pub fn form_panel_rows(view: &FormView, max_rows: usize, ctx: &FooterCtx<'_>) -> Vec<Row> {
    let draw = Draw {
        width: ctx.width.max(1),
        panel: ctx.width.max(8),
        theme: ctx.theme,
        glyphs: if ctx.caps.unicode { &UNICODE } else { &ASCII },
        brackets: !(ctx.caps.color && ctx.caps.unicode),
    };
    let mut parts = vec![Part::new(Drop::Title, vec![draw.title(view)])];
    if view.tabs.len() > 1 {
        parts.push(Part::new(Drop::Rail, vec![draw.rail(view)]));
    }
    let list = match &view.body {
        FormBody::List(list) => {
            if let Some(filter) = &list.filter {
                parts.push(Part::new(Drop::Filter, vec![draw.filter(filter)]));
            }
            Some(list)
        }
        FormBody::Text(text) => {
            parts.push(Part::new(Drop::Never, vec![draw.text(text, view)]));
            None
        }
        FormBody::Action { description } => {
            parts.push(Part::new(Drop::Never, vec![draw.action(description, view)]));
            None
        }
    };
    let footer = Part::new(Drop::Footer, vec![draw.footer(view)]);
    let fixed: usize = parts.iter().map(Part::height).sum::<usize>() + 1;

    if let Some(list) = list {
        let total = list.options.len();
        let mut shown = total.clamp(1, MAX_OPTION_ROWS);
        let more = |shown: usize| usize::from(total > shown);
        while shown > 1 && fixed + shown + more(shown) > max_rows {
            shown -= 1;
        }
        let (options, overflow) = draw.options(list, shown);
        parts.push(Part::new(Drop::Never, options));
        if let Some(overflow) = overflow {
            parts.push(Part::new(Drop::Overflow, vec![overflow]));
        }
    }
    parts.push(footer);

    let mut height: usize = parts.iter().map(Part::height).sum();
    for drop in Drop::ORDER {
        if height <= max_rows {
            break;
        }
        if let Some(part) = parts.iter_mut().find(|part| part.drop == drop) {
            height -= part.height();
            part.rows.clear();
        }
    }
    let mut rows: Vec<Row> = parts.into_iter().flat_map(|part| part.rows).collect();
    rows.truncate(max_rows);
    rows
}

/// The parts that give way, first to go first.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Drop {
    Footer,
    Rail,
    Overflow,
    Filter,
    Title,
    Never,
}

impl Drop {
    const ORDER: [Self; 5] = [
        Self::Footer,
        Self::Rail,
        Self::Overflow,
        Self::Filter,
        Self::Title,
    ];
}

struct Part {
    drop: Drop,
    rows: Vec<Row>,
}

impl Part {
    const fn new(drop: Drop, rows: Vec<Row>) -> Self {
        Self { drop, rows }
    }

    fn height(&self) -> usize {
        self.rows.len()
    }
}

/// The panel's symbols, with ASCII stand-ins.
struct Glyphs {
    caret: &'static str,
    radio_on: &'static str,
    radio_off: &'static str,
    up: &'static str,
    down: &'static str,
    action: &'static str,
    dot: &'static str,
    ellipsis: &'static str,
    up_down: &'static str,
    left_right: &'static str,
}

const UNICODE: Glyphs = Glyphs {
    caret: "› ",
    radio_on: "◉",
    radio_off: "○",
    up: "↑",
    down: "↓",
    action: "▸ ",
    dot: " · ",
    ellipsis: "…",
    up_down: "↑↓",
    left_right: "←→",
};

const ASCII: Glyphs = Glyphs {
    caret: "> ",
    radio_on: "(*)",
    radio_off: "( )",
    up: "^",
    down: "v",
    action: "> ",
    dot: " - ",
    ellipsis: "...",
    up_down: "Up/Down",
    left_right: "Left/Right",
};

struct Draw<'a> {
    width: usize,
    /// The Python client's panel width: at least eight columns, so a very
    /// narrow terminal cuts the panel's rows rather than squeezing them.
    panel: usize,
    theme: &'a Theme,
    glyphs: &'static Glyphs,
    /// The active tab is marked with brackets, since its color may not show.
    brackets: bool,
}

impl Draw<'_> {
    fn row(&self, spans: impl IntoIterator<Item = Span>) -> Row {
        fit_row(spans, self.width)
    }

    fn quiet(&self, text: &str) -> Row {
        self.row([Span::styled(
            truncate(text, self.panel),
            Style::fg(self.theme.separator),
        )])
    }

    fn title(&self, view: &FormView) -> Row {
        let title = collapse(&view.title);
        let text = match &view.body {
            FormBody::List(list) => {
                let total = list.options.len();
                let position = if total == 0 {
                    0
                } else {
                    list.cursor.min(total - 1) + 1
                };
                format!("{title}  ({position}/{total})")
            }
            _ => title,
        };
        self.row([Span::styled(
            truncate(&text, self.panel),
            Style::fg(self.theme.status_accent).attr(Attrs::BOLD),
        )])
    }

    /// The tabs as ` label ` pills two columns apart, the active one on the
    /// selection color (`[label]` where the color may not show); each cut to
    /// the room left, none drawn past it.
    fn rail(&self, view: &FormView) -> Row {
        let active = view.active_tab.min(view.tabs.len().saturating_sub(1));
        let mut spans = Vec::new();
        let mut used = 0;
        for (index, label) in view.tabs.iter().enumerate() {
            if used >= self.panel {
                break;
            }
            let label = collapse(label);
            let label = if index == active && self.brackets {
                format!("[{label}]")
            } else {
                format!(" {label} ")
            };
            let label = truncate(&label, self.panel - used);
            let style = if index == active {
                Style::fg(self.theme.status_accent)
                    .on(self.theme.input_border)
                    .attr(Attrs::BOLD)
            } else {
                Style::fg(self.theme.status_fg)
            };
            used += nym_core::text::width(&label);
            spans.push(Span::styled(label, style));
            if index + 1 < view.tabs.len() && used + GUTTER <= self.panel {
                spans.push(Span::plain(" ".repeat(GUTTER)));
                used += GUTTER;
            }
        }
        live_row(spans, self.width)
    }

    /// The placeholder alone while nothing is typed: it says "Filter" itself.
    fn filter(&self, filter: &FormFilter) -> Row {
        let text = collapse(&filter.text);
        if !text.is_empty() {
            return self.prefixed("Filter: ", &text, Style::fg(self.theme.status_fg));
        }
        let placeholder = collapse(&filter.placeholder);
        self.quiet(if placeholder.is_empty() {
            "Type to filter"
        } else {
            &placeholder
        })
    }

    /// What became of a submitted step, for its row; `None` while it can
    /// still be filled in.
    fn became(&self, view: &FormView) -> Option<String> {
        view.busy.then(|| match view.waiting_for {
            Some(_) => "not sent yet".to_owned(),
            None => format!("sent, working{}", self.glyphs.ellipsis),
        })
    }

    /// A text step's row: an instruction pointing up at the composer, never
    /// a look-alike input (the value is typed and drawn there).
    fn text(&self, text: &FormText, view: &FormView) -> Row {
        let g = self.glyphs;
        let count = text.typed_chars;
        let summary = format!(
            "{count} {} entered",
            if count == 1 { "char" } else { "chars" }
        );
        let body = if let Some(became) = self.became(view) {
            let lead = if count == 0 {
                String::new()
            } else {
                format!("{summary}{}", g.dot)
            };
            format!("{lead}{became}")
        } else if count > 0 {
            summary
        } else if !text.instruction.is_empty() {
            let instruction = collapse(&text.instruction);
            if g.dot.is_ascii() {
                ascii_keys(&instruction)
            } else {
                instruction
            }
        } else {
            let placeholder = collapse(&text.placeholder);
            if placeholder.is_empty() {
                "type or paste above".to_owned()
            } else {
                format!("type or paste above{}e.g. {placeholder}", g.dot)
            }
        };
        self.prefixed(
            &format!("{} ", g.up),
            &body,
            Style::fg(self.theme.separator),
        )
    }

    fn action(&self, description: &str, view: &FormView) -> Row {
        let description = collapse(description);
        let body = if let Some(became) = self.became(view) {
            became
        } else if description.is_empty() {
            "Press Enter to run".to_owned()
        } else {
            description
        };
        self.prefixed(self.glyphs.action, &body, Style::fg(self.theme.separator))
    }

    fn prefixed(&self, prefix: &str, body: &str, style: Style) -> Row {
        let room = self
            .panel
            .saturating_sub(nym_core::text::width(prefix))
            .max(1);
        self.row([
            Span::styled(prefix, Style::fg(self.theme.status_fg)),
            Span::styled(truncate(body, room), style),
        ])
    }

    /// `shown` option rows in a window that keeps the cursor in view, and
    /// the count of rows hidden above and below it.
    fn options(&self, list: &FormList, shown: usize) -> (Vec<Row>, Option<Row>) {
        let total = list.options.len();
        if total == 0 {
            return (vec![self.quiet("No matches")], None);
        }
        let g = self.glyphs;
        let names: Vec<String> = list
            .options
            .iter()
            .map(|option| {
                let mark = match (list.checkbox, option.checked, option.current) {
                    (true, true, _) => "[x]",
                    (true, false, _) => "[ ]",
                    (false, _, true) => g.radio_on,
                    (false, _, false) => g.radio_off,
                };
                format!("{mark} {}", collapse(&option.label))
            })
            .collect();
        let longest = names
            .iter()
            .map(|name| nym_core::text::width(name))
            .max()
            .unwrap_or(0)
            + nym_core::text::width(g.caret);
        let cap = NAME_MAX_WIDTH.min(self.panel.saturating_sub(4).max(1));
        let name_width = longest.max(NAME_MIN_WIDTH).min(cap).max(1);
        let desc_width = self.panel.saturating_sub(name_width + GUTTER).max(1);

        let metas: Vec<String> = list
            .options
            .iter()
            .map(|option| collapse(&option.meta))
            .collect();
        // The descriptions get a column of their own beside the metas when
        // a row has both and there is room; it starts where the longest meta
        // ends, up to a limit.
        let meta_width = list
            .options
            .iter()
            .zip(&metas)
            .filter(|(option, _)| !collapse(&option.description).is_empty())
            .map(|(_, meta)| nym_core::text::width(meta))
            .max()
            .unwrap_or(0)
            .min(META_MAX_WIDTH);
        let both = meta_width > 0 && desc_width >= meta_width + GUTTER + DESCRIPTION_MIN_WIDTH;

        let cursor = list.cursor.min(total - 1);
        let start = window_start(total, shown, cursor);
        let theme = self.theme;
        let rows = (start..start + shown)
            .map(|index| {
                let selected = index == cursor;
                let on = |style: Style| {
                    if selected {
                        style.on(theme.input_border)
                    } else {
                        style
                    }
                };
                let option = &list.options[index];
                let caret = if selected { g.caret } else { "  " };
                let name = truncate(&format!("{caret}{}", names[index]), name_width);
                let pad = name_width.saturating_sub(nym_core::text::width(&name));
                let meta = metas[index].as_str();
                let description = collapse(&option.description);
                let mut about = if meta.is_empty() && !both {
                    description.clone()
                } else {
                    meta.to_owned()
                };
                if both && !description.is_empty() {
                    let start = nym_core::text::width(meta).max(meta_width) + GUTTER;
                    if start + DESCRIPTION_MIN_WIDTH <= desc_width {
                        let gap = start - nym_core::text::width(meta);
                        about = format!("{meta}{}{description}", " ".repeat(gap));
                    }
                }
                self.row([
                    Span::styled(name, on(Style::fg(theme.status_accent).attr(Attrs::BOLD))),
                    Span::styled(" ".repeat(pad + GUTTER), on(Style::fg(theme.status_fg))),
                    Span::styled(truncate(&about, desc_width), on(Style::fg(theme.status_fg))),
                ])
            })
            .collect();

        let above = start;
        let below = total - start - shown;
        let mut counts = Vec::new();
        if above > 0 {
            counts.push(format!("{} {above} more above", g.up));
        }
        if below > 0 {
            counts.push(format!("{} {below} more below", g.down));
        }
        let overflow = (!counts.is_empty()).then(|| self.quiet(&counts.join(g.dot)));
        (rows, overflow)
    }

    fn footer(&self, view: &FormView) -> Row {
        let g = self.glyphs;
        let dot = g.dot;
        let single = view.tabs.len() <= 1;
        let hint = collapse(&view.footer_hint);
        let text = if let Some(ahead) = view.waiting_for.as_ref().filter(|_| view.busy) {
            format!("waiting for {}{dot}Esc drops it", collapse(ahead))
        } else if view.busy {
            // The text and action rows say it is working; a list has none.
            let hide = "Esc hide (it still finishes)";
            match &view.body {
                FormBody::List(_) => format!("Working{}{dot}{hide}", g.ellipsis),
                FormBody::Text(_) | FormBody::Action { .. } => hide.to_owned(),
            }
        } else if !hint.is_empty() {
            if dot.is_ascii() {
                ascii_keys(&hint)
            } else {
                hint
            }
        } else {
            match &view.body {
                FormBody::Action { .. } if single => format!("Enter run{dot}Esc close"),
                FormBody::Action { .. } => {
                    format!("{} step{dot}Enter run{dot}Esc close", g.left_right)
                }
                FormBody::Text(_) if single => format!("Enter submit{dot}Esc close"),
                FormBody::Text(_) => format!(
                    "{} move{dot}Tab step{dot}Enter submit{dot}Esc close",
                    g.left_right
                ),
                FormBody::List(list) if list.checkbox => format!(
                    "{} move{dot}Space toggle{dot}Enter set{dot}Esc close",
                    g.up_down
                ),
                FormBody::List(_) => {
                    format!("{} move{dot}Enter set{dot}Esc close", g.up_down)
                }
            }
        };
        self.quiet(&text)
    }
}

/// A footer's words for an ASCII terminal: the glyphs this panel draws keys
/// with spelled as its own ASCII footers spell them, `?` for any other
/// character outside ASCII.
pub(crate) fn ascii_keys(hint: &str) -> String {
    let mut out = hint.to_owned();
    for (glyph, word) in [
        (UNICODE.up_down, ASCII.up_down),
        (UNICODE.left_right, ASCII.left_right),
        (UNICODE.dot, ASCII.dot),
        (UNICODE.ellipsis, ASCII.ellipsis),
    ] {
        out = out.replace(glyph, word);
    }
    out.replace(|c: char| !c.is_ascii(), "?")
}
