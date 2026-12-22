//! The slash panel and the usage hint, as the Python client draws them
//! (`rendering/slash_panel.py`, `input.py` `SlashUsageHintProcessor`), from
//! plain view data: which rows match and which one is selected is the
//! command logic's to decide.
//!
//! Each row is one spelling the user can send: the command and its
//! argument hint in a name column sized once for every row (so scrolling
//! never shifts it), a tag for what Enter does, and the description, after
//! `→ target` on an alias row. The tag says plainly whether Enter opens a
//! form (`◉`, in the `tag_form` color) or needs arguments typed (`✎`, in
//! `tag_args`); the other kinds are dim. As the width shrinks the
//! description gives way first, then the name column, and the tag last.
//! At most ten rows show, in a window that keeps the selected row in view,
//! then a row that counts the rest and one that names the keys.
//!
//! ```text
//! /help                    shows  Show help for a command
//! /model                 ◉ form   Model settings
//! /m                     ◉ form   → /model  Model settings
//! /model set <model-id>  ✎ args   Set the model
//! /clear                   runs   Clear the screen
//! +12 more, keep typing to filter
//! Enter show · Tab complete · ↑↓ move · Esc close
//! ```

use nym_core::row::{Attrs, Row, Span, Style};

use crate::footer::FooterCtx;
use crate::form_panel::ascii_keys;
use crate::plain::{ELLIPSIS, collapse, fit_row, one_line, truncate};
use crate::theme::Theme;

/// Rows that show at most, the count row and the keys aside.
const MAX_ROWS: usize = 10;
const NAME_MIN_WIDTH: usize = 14;
/// The widest name column of a narrow terminal, the Python client's. A
/// wider one may give the names [`NAME_SHARE`] percent of its width (D92).
const NAME_MAX_WIDTH: usize = 32;
const NAME_SHARE: usize = 45;
const GUTTER: usize = 2;
/// The widest marker word drawn whole.
const MAX_WORD: usize = 8;

/// What Enter on a row does, for the tag's look. The catalog's `on_enter`
/// through [`MarkerKind::from_on_enter`].
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum MarkerKind {
    /// Opens a form: a picker or the family's menu.
    Form,
    /// Needs arguments typed.
    Args,
    /// Asks before it changes something.
    Confirm,
    /// Changes something at once.
    Runs,
    /// Shows something.
    Shows,
    /// Not known to this client: no glyph, dim.
    #[default]
    None,
}

impl MarkerKind {
    /// The kind for the catalog's `on_enter` (`picker`, `menu`, `args`,
    /// `confirm`, `acts`, `view`); `None` for anything else.
    #[must_use]
    pub fn from_on_enter(on_enter: &str) -> Self {
        match on_enter {
            "picker" | "menu" => Self::Form,
            "args" => Self::Args,
            "confirm" => Self::Confirm,
            "acts" => Self::Runs,
            "view" => Self::Shows,
            _ => Self::None,
        }
    }

    /// The glyph before the word, and its ASCII stand-in. Only the two
    /// kinds the user must tell apart at a glance have one, so the tag
    /// says it without color too.
    const fn glyph(self, unicode: bool) -> &'static str {
        match (self, unicode) {
            (Self::Form, true) => "◉ ",
            (Self::Form, false) => "* ",
            (Self::Args, true) => "✎ ",
            (Self::Args, false) => "~ ",
            _ => "  ",
        }
    }

    fn style(self, theme: &Theme) -> Style {
        match self {
            Self::Form => Style::fg(theme.tag_form).attr(Attrs::BOLD),
            Self::Args => Style::fg(theme.tag_args).attr(Attrs::BOLD),
            Self::Confirm | Self::Runs | Self::Shows | Self::None => Style::fg(theme.separator),
        }
    }
}

/// The Python client's word for the catalog's `on_enter` (`ON_ENTER_MARKERS`
/// in `rendering/slash_panel.py`), for [`SlashRow::marker`]; empty for a
/// value it does not know.
#[must_use]
pub fn marker_word(on_enter: &str) -> &'static str {
    match on_enter {
        "view" => "shows",
        "picker" => "panel",
        "menu" => "menu",
        "args" => "input",
        "acts" => "runs",
        "confirm" => "asks",
        _ => "",
    }
}

/// One row of the panel: one spelling the user can send. All text is the
/// server's or the catalog's; it is cleaned here.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct SlashRow {
    /// The spelling, `/model set`.
    pub command: String,
    /// The argument hint drawn right after it, leading space included:
    /// ` <model-id>`.
    pub hint: String,
    /// The tag's word: what Enter does (`menu`, `input`; [`marker_word`]
    /// gives the Python client's). Empty: the kind's glyph alone.
    pub marker: String,
    /// What the tag looks like.
    pub kind: MarkerKind,
    pub description: String,
    /// On an alias row, the canonical spelling it runs (`/model` for `/m`).
    pub alias_of: Option<String>,
}

/// The panel: every row that matches what is typed, in order, and the
/// selected one (an index into `rows`, clamped).
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct SlashPanelView {
    pub rows: Vec<SlashRow>,
    pub selected: usize,
    /// The last row: the keys and what they do now, in the session's words.
    /// They may use the Unicode key glyphs, spelled out here for an ASCII
    /// terminal. Empty: no such row.
    pub keys: String,
}

/// The panel at most `max_rows` rows tall (from `footer::panel_room`):
/// one row per spelling, ten at most in a window that keeps the selected
/// row in view, then `+N more, keep typing to filter` when rows are left
/// out, then the keys; `No matching commands` when nothing matches. With
/// less room the keys go first, then the window narrows around the
/// selected row, and with a single row only the selected row shows. Each
/// row is one terminal row no wider than the width, with no trailing space.
///
/// ```ignore
/// let room = footer::panel_room(capacity, composer.text_rows(), below.len());
/// below.extend(slash_panel_rows(&view, room, &footer_ctx));
/// ```
#[must_use]
pub fn slash_panel_rows(view: &SlashPanelView, max_rows: usize, ctx: &FooterCtx<'_>) -> Vec<Row> {
    let width = ctx.width.max(1);
    let theme = ctx.theme;
    if max_rows == 0 {
        return Vec::new();
    }
    let total = view.rows.len();
    if total == 0 {
        let text = Span::styled("No matching commands", Style::fg(theme.status_fg));
        return vec![fit_row([text], width)];
    }
    let mut shown = total.min(MAX_ROWS).min(max_rows);
    let mut more = total > shown;
    if more && shown + 1 > max_rows {
        // One row: the selected one beats the count.
        if shown > 1 {
            shown -= 1;
        } else {
            more = false;
        }
    }
    let selected = view.selected.min(total - 1);
    let start = window_start(total, shown, selected);
    let columns = Columns::of(&view.rows, width);
    let mut rows: Vec<Row> = view.rows[start..start + shown]
        .iter()
        .enumerate()
        .map(|(offset, row)| {
            draw_row(
                row,
                start + offset == selected,
                columns,
                width,
                ctx.caps.unicode,
                theme,
            )
        })
        .collect();
    let quiet = |text: &str| {
        let text = truncate(text, width);
        fit_row([Span::styled(text, Style::fg(theme.separator))], width)
    };
    if more {
        let hidden = total - shown;
        rows.push(quiet(&format!("+{hidden} more, keep typing to filter")));
    }
    if !view.keys.is_empty() && rows.len() < max_rows {
        let keys = collapse(&view.keys);
        rows.push(quiet(&if ctx.caps.unicode {
            keys
        } else {
            ascii_keys(&keys)
        }));
    }
    rows
}

/// The first row of a window of `shown` rows out of `total` that keeps
/// `selected` in view, as low in the window as it needs to be.
pub(crate) fn window_start(total: usize, shown: usize, selected: usize) -> usize {
    (selected + 1).saturating_sub(shown).min(total - shown)
}

#[derive(Clone, Copy)]
struct Columns {
    name: usize,
    /// 0: no tag column.
    tag: usize,
    /// 0: no description column.
    description: usize,
}

impl Columns {
    /// The name column fits the longest spelling and hint, 14 columns at
    /// least and at most 32 or [`NAME_SHARE`] percent of the width,
    /// whichever is more; the tag column the longest tag. What the width
    /// cannot hold comes out of the description first, then the name column
    /// (down to one column); the tag keeps its width.
    fn of(rows: &[SlashRow], width: usize) -> Self {
        let longest = rows
            .iter()
            .map(|row| {
                nym_core::text::width(&collapse(&row.command))
                    + nym_core::text::width(&one_line(&row.hint))
            })
            .max()
            .unwrap_or(0);
        let tagged = rows.iter().any(|row| {
            matches!(row.kind, MarkerKind::Form | MarkerKind::Args)
                || !collapse(&row.marker).is_empty()
        });
        let tag = if tagged {
            2 + rows
                .iter()
                .map(|row| nym_core::text::width(&collapse(&row.marker)).min(MAX_WORD))
                .max()
                .unwrap_or(0)
        } else {
            0
        };
        let tag_cost = if tag > 0 { GUTTER + tag } else { 0 };
        let name = longest
            .clamp(
                NAME_MIN_WIDTH,
                (width * NAME_SHARE / 100).max(NAME_MAX_WIDTH),
            )
            .min(width.saturating_sub(tag_cost))
            .max(1);
        Self {
            name,
            tag,
            description: width.saturating_sub(name + tag_cost + GUTTER),
        }
    }
}

fn draw_row(
    row: &SlashRow,
    selected: bool,
    columns: Columns,
    width: usize,
    unicode: bool,
    theme: &Theme,
) -> Row {
    let on = |style: Style| {
        if selected {
            style.on(theme.input_border)
        } else {
            style
        }
    };
    let base = on(Style::fg(theme.status_fg));
    let gutter = Span::styled(" ".repeat(GUTTER), base);
    let command = collapse(&row.command);
    let hint_room = columns.name.saturating_sub(nym_core::text::width(&command));
    let hint = whole_arguments(&one_line(&row.hint), hint_room);
    let mut spans = fitted(
        [
            Span::styled(
                command,
                on(Style::fg(theme.status_accent).attr(Attrs::BOLD)),
            ),
            Span::styled(hint, on(Style::fg(theme.diagnostic))),
        ],
        columns.name,
        base,
    );
    if columns.tag > 0 {
        let style = on(row.kind.style(theme));
        let word = truncate(&collapse(&row.marker), MAX_WORD);
        spans.push(gutter.clone());
        spans.extend(fitted(
            [
                Span::styled(row.kind.glyph(unicode), style),
                Span::styled(word, style),
            ],
            columns.tag,
            base,
        ));
    }
    if columns.description > 0 {
        let arrow = if unicode { "→" } else { "->" };
        let target = row
            .alias_of
            .as_deref()
            .map(collapse)
            .filter(|target| !target.is_empty())
            .map(|target| {
                Span::styled(
                    format!("{arrow} {target}  "),
                    on(Style::fg(theme.status_accent)),
                )
            });
        let description = Span::styled(collapse(&row.description), base);
        spans.push(gutter);
        spans.extend(fitted(
            target.into_iter().chain([description]),
            columns.description,
            base,
        ));
    }
    fit_row(spans, width)
}

/// `hint` when it fits in `room` columns, else as many whole arguments of it
/// as fit before ` ...` (`<name ...>` is one argument, its brackets kept
/// together), or nothing when not even the mark fits.
fn whole_arguments(hint: &str, room: usize) -> String {
    if nym_core::text::width(hint) <= room {
        return hint.to_owned();
    }
    let mark = format!(" {ELLIPSIS}");
    let Some(room) = room.checked_sub(mark.len()) else {
        return String::new();
    };
    let mut depth = 0_usize;
    let mut end = 0;
    for (at, character) in hint.char_indices() {
        match character {
            '[' | '<' | '(' => depth += 1,
            ']' | '>' | ')' => depth = depth.saturating_sub(1),
            ' ' if depth == 0 => {
                if nym_core::text::width(&hint[..at]) > room {
                    break;
                }
                end = at;
            }
            _ => {}
        }
    }
    format!("{}{mark}", hint[..end].trim_end())
}

/// Spans laid into exactly `width` columns: each cut with `...` to the room
/// left (one that finds no room is dropped), the rest filled with spaces in
/// `pad` (the Python client's `_fit_parts`).
fn fitted(parts: impl IntoIterator<Item = Span>, width: usize, pad: Style) -> Vec<Span> {
    let mut out = Vec::new();
    let mut used = 0;
    for mut part in parts {
        let room = width.saturating_sub(used);
        if part.text.is_empty() || room == 0 {
            continue;
        }
        part.text = truncate(&part.text, room);
        used += nym_core::text::width(&part.text);
        out.push(part);
    }
    if used < width {
        out.push(Span::styled(" ".repeat(width - used), pad));
    }
    out
}

/// The usage hint drawn after an exact command spelling: pass `text` as the
/// composer layout's `ghost` and `style` as its `ghost_style`, instead of a
/// history suggestion.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Ghost {
    pub text: String,
    pub style: Style,
}

/// The catalog's argument hint as ghost text (`input.py`
/// `SlashUsageHintProcessor`, the `slash-hint` style): cleaned to one line
/// with its leading space kept, in the separator color. `None` when
/// nothing would show.
///
/// ```ignore
/// if let Some(ghost) = usage_hint_ghost(&hint, &theme) {
///     request.ghost = Some(&ghost.text);
///     request.ghost_style = ghost.style;
/// }
/// ```
#[must_use]
pub fn usage_hint_ghost(hint: &str, theme: &Theme) -> Option<Ghost> {
    let text = one_line(hint);
    (!text.trim().is_empty()).then(|| Ghost {
        text,
        style: Style::fg(theme.separator),
    })
}
