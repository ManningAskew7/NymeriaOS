//! The slash panel without I/O: which rows the composer's draft offers, in
//! what order, which one is selected, and what Tab and Enter do. The rules
//! are the Python client's (`rendering/slash_panel.py` `filter_commands`,
//! `repl_runtime.py` and `input.py` for the keys).
//!
//! Before a space the rows are roots by prefix: canonical commands, listed
//! aliases and the user's own aliases first, by tier, then any other alias
//! once something is typed and only if what it runs is not already a row.
//! A draft that names one family (its exact spelling, or a prefix only that
//! family's rows share) lists the family under its root row. After a space
//! the rows are the subcommands under what was typed. An exact spelling
//! always leads, so Enter on an untouched selection sends what was typed;
//! the bare `/` leads with `/help`. A one-letter alias never opens a family.
//!
//! While a command's arguments are typed nothing is left to pick: the panel
//! then shows that command's own row, how it is used and what it does, and
//! every key but Escape is the composer's (D195).
//!
//! With no server catalog the rows are the client's own commands only, and
//! a server command typed whole would match one of them by prefix
//! (`/status`, `/statusbar`): there Enter takes a row only when the draft
//! spells it or the arrows picked it, and otherwise leaves the draft to be
//! sent as typed.

use super::catalog::{Catalog, OnEnter, Root, Row};

/// The most rows the panel shows at once.
pub const MAX_ROWS: usize = 10;

/// Below this many characters after the slash, an alias does not open the
/// family it belongs to (`/t` is the start of every word).
const MIN_FAMILY_ALIAS_LENGTH: usize = 2;

/// What Enter on the open panel does.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Enter {
    /// Put this text in the composer and wait: the command needs input, and
    /// the selected row was not yet what the draft says.
    Fill(String),
    /// Send this line. It is the draft as typed (without trailing spaces)
    /// when the selected row is the draft's own spelling, else the row's.
    Send(String),
}

/// The panel's selection, kept between keys. The draft is told on every
/// call; when it changed since the last call, the selection goes back to
/// the first row and a dismissed panel opens again.
///
/// ```
/// use nym_core::command::{Catalog, Enter, SlashPanel};
///
/// let catalog = Catalog::default();
/// let mut panel = SlashPanel::default();
/// let view = panel.view("/cl", &catalog).expect("the draft starts with a slash");
/// assert_eq!(view.rows[view.selected].text, "/cls");
/// assert_eq!(panel.enter("/cls", &catalog), Some(Enter::Send("/cls".to_owned())));
/// ```
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct SlashPanel {
    draft: String,
    selected: usize,
    /// The arrows moved the selection since the draft last changed.
    picked: bool,
    dismissed: bool,
}

/// The panel for one draft, as the renderer draws it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PanelView<'c> {
    /// Every matching row, in order; while arguments are typed, the row of
    /// the command they are for. Empty: the panel says nothing matches.
    pub rows: Vec<&'c Row>,
    /// The selected row's index in `rows` (0 when there are none).
    pub selected: usize,
    /// The index in `rows` of the first row shown.
    pub first: usize,
    /// Arguments are being typed: there is nothing to pick, and every key
    /// but Escape is the composer's (Enter sends the line).
    pub typing: bool,
}

impl<'c> PanelView<'c> {
    /// The rows on screen: at most [`MAX_ROWS`], scrolled so the selection
    /// is among them.
    #[must_use]
    pub fn shown(&self) -> &[&'c Row] {
        let end = (self.first + MAX_ROWS).min(self.rows.len());
        &self.rows[self.first..end]
    }

    /// How many matching rows are not shown ("+N more").
    #[must_use]
    pub fn more(&self) -> usize {
        self.rows.len() - self.shown().len()
    }
}

impl SlashPanel {
    /// The panel under `draft`, or `None` when it is closed: the draft does
    /// not start with `/`, or Escape dismissed it and the draft has not
    /// changed since.
    pub fn view<'c>(&mut self, draft: &str, catalog: &'c Catalog) -> Option<PanelView<'c>> {
        let mut rows = self.rows(draft, catalog)?;
        let typing = rows.is_empty();
        if typing {
            rows.extend(commands_own_row(draft, catalog));
        }
        let first = if rows.len() <= MAX_ROWS {
            0
        } else {
            (self.selected + 1)
                .saturating_sub(MAX_ROWS)
                .min(rows.len() - MAX_ROWS)
        };
        Some(PanelView {
            selected: self.selected,
            first,
            rows,
            typing,
        })
    }

    /// Up (`-1`) or Down (`1`): moves the selection, wrapping around. False
    /// when the panel has no row to select, so the key is the composer's.
    pub fn step(&mut self, draft: &str, catalog: &Catalog, delta: isize) -> bool {
        let Some(rows) = self.rows(draft, catalog).filter(|rows| !rows.is_empty()) else {
            return false;
        };
        let count = rows.len().cast_signed();
        self.selected = (self.selected.cast_signed() + delta)
            .rem_euclid(count)
            .cast_unsigned();
        self.picked = true;
        true
    }

    /// Tab: the composer's new text, the selected row's spelling (with a
    /// space when arguments or subcommands can follow). `None` when the
    /// panel has no row to offer, so the key is the composer's.
    pub fn tab(&mut self, draft: &str, catalog: &Catalog) -> Option<String> {
        let rows = self.rows(draft, catalog)?;
        rows.get(self.selected).map(|row| filled(row))
    }

    /// Enter. `None` when the panel has no row to offer: the composer sends
    /// the draft as it is. With no server catalog, also when the draft names
    /// a word the selected row does not spell and the arrows did not pick it.
    pub fn enter(&mut self, draft: &str, catalog: &Catalog) -> Option<Enter> {
        let rows = self.rows(draft, catalog)?;
        let row = rows.get(self.selected)?;
        let typed = draft.trim_end();
        let folded = typed.to_lowercase();
        // The draft spells the row: as its own text, or with a root alias
        // the rows were found through (`/config get` for `/settings get`).
        // Then the user's spelling is what is written in or sent.
        let spelled = row.key == folded
            || (folded.contains(' ') && with_canonical_root(&folded, catalog) == row.key);
        if catalog.is_empty() && !spelled && !self.picked && typed != "/" {
            return None;
        }
        let text = if spelled { typed } else { row.text.as_str() };
        if row.on_enter == Some(OnEnter::Args) {
            let fill = if row.takes_input {
                format!("{text} ")
            } else {
                text.to_owned()
            };
            if fill != draft {
                return Some(Enter::Fill(fill));
            }
        }
        Some(Enter::Send(text.to_owned()))
    }

    /// Escape: closes the panel until the draft changes; the draft stays.
    /// True when the panel was open (so the key is used up and stops no
    /// turn).
    pub fn dismiss(&mut self, draft: &str) -> bool {
        self.sync(draft);
        let open = draft.starts_with('/') && !self.dismissed;
        self.dismissed = true;
        open
    }

    fn sync(&mut self, draft: &str) {
        if self.draft != draft {
            draft.clone_into(&mut self.draft);
            self.selected = 0;
            self.picked = false;
            self.dismissed = false;
        }
    }

    /// The rows for `draft` with the selection kept in range; `None` while
    /// the panel is closed.
    fn rows<'c>(&mut self, draft: &str, catalog: &'c Catalog) -> Option<Vec<&'c Row>> {
        self.sync(draft);
        if self.dismissed || !draft.starts_with('/') {
            return None;
        }
        let rows = rows_for(draft, catalog);
        self.selected = self.selected.min(rows.len().saturating_sub(1));
        Some(rows)
    }
}

/// A row's spelling as Tab writes it into the composer.
fn filled(row: &Row) -> String {
    if row.takes_input {
        format!("{} ", row.text)
    } else {
        row.text.clone()
    }
}

/// The argument hint shown as ghost text after an exact spelling: ` [title]`
/// after `/thread create`, `[title]` after `/thread create ` (the typed
/// space stands in for the hint's). Empty for anything else, and for a
/// draft of more than one line. The composer shows it only with the caret
/// at the end of the draft.
#[must_use]
pub fn usage_hint<'c>(draft: &str, catalog: &'c Catalog) -> &'c str {
    if !draft.starts_with('/') || draft.contains('\n') {
        return "";
    }
    let typed = draft.trim_end_matches([' ', '\t']);
    let Some(row) = row_spelled(catalog.rows(), &typed.to_lowercase()) else {
        return "";
    };
    if typed.len() < draft.len() {
        row.hint.trim_start_matches([' ', '\t'])
    } else {
        &row.hint
    }
}

/// The row `key` (folded) spells whole. The canonical spelling wins a text
/// an alias shares.
fn row_spelled<'c>(rows: &'c [Row], key: &str) -> Option<&'c Row> {
    let spelled = rows.iter().filter(|row| row.key == key);
    spelled
        .clone()
        .find(|row| row.target.is_none())
        .or_else(|| spelled.clone().next())
}

/// The row of the command whose arguments `draft` types: the longest
/// spelling it starts with, word by word, as typed or through a root alias.
/// `None` when it starts with no command, and when only a subcommand can
/// follow the one it names: then the word typed there is none.
fn commands_own_row<'c>(draft: &str, catalog: &'c Catalog) -> Option<&'c Row> {
    let rows = catalog.rows();
    let query = draft.to_lowercase();
    let longest = rows.iter().map(|row| row.key.split(' ').count()).max()?;
    let words: Vec<&str> = query.split_whitespace().take(longest).collect();
    let (row, used) = (1..=words.len()).rev().find_map(|used| {
        let typed = words[..used].join(" ");
        let row = row_spelled(rows, &typed)
            .or_else(|| row_spelled(rows, with_canonical_root(&typed, catalog).trim_end()))?;
        Some((row, used))
    })?;
    let only_subcommands = row.takes_input && row.hint.trim().is_empty();
    (used == words.len() || !only_subcommands).then_some(row)
}

/// The rows the panel offers for `draft`, in display order
/// (`filter_commands`).
fn rows_for<'c>(draft: &str, catalog: &'c Catalog) -> Vec<&'c Row> {
    let query = draft.to_lowercase();
    if !query.starts_with('/') {
        return Vec::new();
    }
    let rows = catalog.rows();
    if query.contains(' ') {
        let canonical = with_canonical_root(&query, catalog);
        let subcommands = subcommand_rows(rows, &canonical);
        led_by_typed_command(rows, &query, subcommands)
    } else {
        root_rows(rows, &query)
    }
}

/// `query` with a root alias replaced by the root it names: `/hook x` reads
/// as `/hooks x`.
fn with_canonical_root(query: &str, catalog: &Catalog) -> String {
    let (head, rest) = query.split_once(' ').unwrap_or((query, ""));
    let name = match catalog.root(head) {
        Some(Root::Family(family)) => family.replace('_', "-"),
        Some(Root::Owned(owned)) => owned.spec().name.to_owned(),
        Some(Root::Alias { spelling, .. }) => spelling.clone(),
        None => return query.to_owned(),
    };
    format!("/{name} {rest}")
}

fn rank(row: &Row) -> (super::catalog::Tier, &str) {
    (row.tier, &row.key)
}

/// Exact spellings of `query` (trailing spaces aside) first, the rest in
/// order.
fn exact_first<'c>(rows: Vec<&'c Row>, query: &str) -> Vec<&'c Row> {
    let typed = query.trim_end();
    let (mut exact, rest): (Vec<&Row>, Vec<&Row>) =
        rows.into_iter().partition(|row| row.key == typed);
    exact.extend(rest);
    exact
}

/// First-class rows by tier and text, then the other aliases by text that
/// `keep` lets through.
fn ordered<'c>(
    candidates: &[&'c Row],
    keep_plain: impl Fn(&Row) -> bool,
    query: &str,
) -> Vec<&'c Row> {
    let mut first_class: Vec<&Row> = candidates
        .iter()
        .copied()
        .filter(|row| row.first_class())
        .collect();
    first_class.sort_by(|a, b| rank(a).cmp(&rank(b)));
    let mut plain: Vec<&Row> = candidates
        .iter()
        .copied()
        .filter(|row| !row.first_class() && keep_plain(row))
        .collect();
    plain.sort_by(|a, b| a.key.cmp(&b.key));
    first_class.extend(plain);
    exact_first(first_class, query)
}

fn root_rows<'c>(rows: &'c [Row], query: &str) -> Vec<&'c Row> {
    let candidates: Vec<&Row> = rows
        .iter()
        .filter(|row| !row.text.contains(' ') && row.key.starts_with(query))
        .collect();
    let first_class: Vec<&Row> = candidates
        .iter()
        .copied()
        .filter(|row| row.first_class())
        .collect();
    let family = named_family(&candidates, &first_class, query);
    let family_rows: Vec<&Row> = match &family {
        Some(family) => {
            let prefix = format!("/{family} ");
            let mut members: Vec<&Row> = rows
                .iter()
                .filter(|row| row.first_class() && row.key.starts_with(&prefix))
                .collect();
            members.sort_by(|a, b| rank(a).cmp(&rank(b)));
            members
        }
        None => Vec::new(),
    };
    let shown: Vec<&str> = first_class
        .iter()
        .chain(&family_rows)
        .filter(|row| row.target.is_none())
        .map(|row| row.key.as_str())
        .collect();
    let typed = query.chars().count() > 1;
    let mut ordered = ordered(
        &candidates,
        |row| typed && (row.key == query || !shown.contains(&row.runs().as_str())),
        query,
    );
    if query == "/" {
        // Help rather than whichever essential sorts first (`/clear`).
        ordered.sort_by_key(|row| row.text != "/help");
    }
    let Some(family) = family else {
        return ordered;
    };
    // The family's root row (or, when only an alias named it, that alias)
    // sits right after any exact row, with the family directly under it.
    let lead = usize::from(ordered.first().is_some_and(|row| row.key == query));
    let root_key = format!("/{family}");
    let anchor = match ordered
        .iter()
        .position(|row| row.target.is_none() && row.key == root_key)
    {
        Some(at) if at >= lead => {
            let anchor = ordered.remove(at);
            ordered.insert(lead, anchor);
            lead
        }
        Some(at) => at,
        None => 0,
    };
    let after = (anchor + 1).min(ordered.len());
    let tail = ordered.split_off(after);
    ordered.extend(family_rows);
    ordered.extend(tail);
    ordered
}

/// The root whose family the typed text names: by its exact spelling (an
/// alias of it counts, a one-letter one does not), or by a prefix whose
/// first-class rows all run that one root.
fn named_family(candidates: &[&Row], first_class: &[&Row], query: &str) -> Option<String> {
    if let Some(exact) = candidates.iter().find(|row| row.key == query) {
        if exact.target.is_some() && query.chars().count() - 1 < MIN_FAMILY_ALIAS_LENGTH {
            return None;
        }
        return root_named(exact);
    }
    let first = first_class.first()?;
    let runs = first.runs();
    if first_class.iter().any(|row| row.runs() != runs)
        || first_class.iter().all(|row| row.target.is_some())
    {
        return None;
    }
    root_named(first)
}

/// The root a row runs, when it runs a root (no space in it).
fn root_named(row: &Row) -> Option<String> {
    let runs = row.runs();
    if runs.contains(' ') {
        return None;
    }
    Some(runs.trim_start_matches('/').to_owned()).filter(|name| !name.is_empty())
}

fn subcommand_rows<'c>(rows: &'c [Row], query: &str) -> Vec<&'c Row> {
    let candidates: Vec<&Row> = rows
        .iter()
        .filter(|row| row.text.contains(' ') && row.key.starts_with(query))
        .collect();
    let shown: Vec<&str> = candidates
        .iter()
        .filter(|row| row.target.is_none())
        .map(|row| row.key.as_str())
        .collect();
    ordered(
        &candidates,
        |row| row.key == query || !shown.contains(&row.runs().as_str()),
        query,
    )
}

/// `subcommands`, led by the row `query` spells without its trailing space.
/// With no subcommand to follow, what comes next is arguments: no rows to
/// pick.
fn led_by_typed_command<'c>(
    rows: &'c [Row],
    query: &str,
    mut subcommands: Vec<&'c Row>,
) -> Vec<&'c Row> {
    let typed = query.trim_end();
    if subcommands.is_empty() || typed == query {
        return subcommands;
    }
    if let Some(lead) = row_spelled(rows, typed) {
        subcommands.insert(0, lead);
    }
    subcommands
}
