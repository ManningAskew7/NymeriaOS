//! The command catalog: what `GET /commands` lists for this account, read
//! leniently, and the spellings a typed line can use to name a command.
//!
//! A command word is looked up as the Python client's registry keys it
//! (`commands/backend.py`, `commands/registry.py`): the first word names a
//! root (a family, a single-word alias of a root, a root-shaped alias of a
//! deeper command, the user's own alias, or a command this client owns);
//! the next words walk down the family's subcommands. Case is folded and a
//! hyphen reads as an underscore. As in Python, two kinds of alias are not
//! keyed: a flat `<family>_<verb>` alias (`/thread_show`) and a deeper alias
//! of several words (`/thread info`). Such a line is forwarded and the
//! server reads the alias; no chat-stream command has either kind.
//!
//! Every string here came from the server and is untrusted: it is cleaned
//! on the way in ([`sanitize`], line breaks and tabs made spaces), and an
//! entry that cannot be read is skipped. Nothing panics on odd input.

use std::collections::BTreeMap;

use serde_json::{Map, Value};

use super::owned::{OWNED, Owned, OwnedCommand, OwnedSubcommand};
use crate::text::sanitize;

/// What Enter on the bare command does for this caller (`on_enter`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum OnEnter {
    /// Prints a read-only result.
    View,
    /// Opens a panel for the missing argument.
    Picker,
    /// Prints the family overview and opens its menu.
    Menu,
    /// Needs typed input.
    Args,
    /// Changes something at once.
    Acts,
    /// Asks first.
    Confirm,
}

impl OnEnter {
    fn parse(text: &str) -> Option<Self> {
        Some(match text {
            "view" => Self::View,
            "picker" => Self::Picker,
            "menu" => Self::Menu,
            "args" => Self::Args,
            "acts" => Self::Acts,
            "confirm" => Self::Confirm,
            _ => return None,
        })
    }

    /// The panel's word for it, as every client says it.
    #[must_use]
    pub const fn marker(self) -> &'static str {
        match self {
            Self::View => "shows",
            Self::Picker => "panel",
            Self::Menu => "menu",
            Self::Args => "input",
            Self::Acts => "runs",
            Self::Confirm => "asks",
        }
    }

    /// The markers of commands that change something; the panel styles them
    /// apart.
    #[must_use]
    pub const fn changes_state(self) -> bool {
        matches!(self, Self::Acts | Self::Confirm)
    }
}

/// How early a menu offers a command (`tier`). Ordered: essential first.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum Tier {
    Essential,
    /// Also what an unknown tier reads as.
    #[default]
    Standard,
    Power,
}

impl Tier {
    fn parse(text: &str) -> Self {
        match text {
            "essential" => Self::Essential,
            "power" => Self::Power,
            _ => Self::Standard,
        }
    }
}

/// Where a command runs (`execution_kind`). Entries of any other kind are
/// left out of the catalog, as the Python client leaves them out.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum ExecutionKind {
    /// `POST /commands/execute`.
    Command,
    /// Inside a turn: the line is sent as a chat message.
    ChatStream,
}

/// A catalog alias promoted to a menu row of its own (`/new`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ListedAlias {
    /// Without the slash.
    pub name: String,
    pub usage: String,
    pub description: String,
}

/// One command of the catalog, cleaned.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Command {
    pub id: String,
    /// The stored path, lower case, `_` where the display has `-`:
    /// `["background", "set_url"]`. Never empty.
    pub path: Vec<String>,
    pub description: String,
    pub usage: String,
    /// The server's category (`Thread`, `LLM`, ...).
    pub category: String,
    pub tier: Tier,
    /// `None` when the server sent a value this client does not know.
    pub on_enter: Option<OnEnter>,
    pub execution_kind: ExecutionKind,
    /// Whole-path aliases as sent, without the leading slash: `hook`,
    /// `hooks log`, `hook_log`.
    pub aliases: Vec<String>,
    pub listed_aliases: Vec<ListedAlias>,
    /// The user's own aliases for this command, lower case, without the
    /// slash.
    pub user_aliases: Vec<String>,
    /// A parameter is `no_echo`: its value is a secret.
    pub takes_secret: bool,
}

impl Command {
    /// The command as typed and shown: `/background set-url`.
    #[must_use]
    pub fn spelling(&self) -> String {
        format!("/{}", display_path(&self.path))
    }
}

/// What the first word of a line names.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum Root {
    /// A family of catalog commands, by its stored root word.
    Family(String),
    /// A command this client owns.
    Owned(Owned),
    /// A root-shaped alias of a deeper catalog command (`/new`), or the
    /// user's own alias (`user`): a leaf, everything after it is arguments.
    Alias {
        command: usize,
        spelling: String,
        user: bool,
    },
}

/// The most entries a catalog may list. A real one lists a few hundred (the
/// recorded admin catalog, 162); a session refuses a longer list as a miss.
pub const MAX_CATALOG_ENTRIES: usize = 2_000;

/// The catalog of one account on one backend, with the rows the slash panel
/// offers. [`Catalog::default`] is the state before any catalog arrived:
/// only the client's own commands are known.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Catalog {
    commands: Vec<Command>,
    /// Folded root word to what it names, built in the Python registry's
    /// order: families, root aliases, the client's own commands, root-shaped
    /// aliases, then user aliases (each only where the word is free).
    roots: BTreeMap<String, Root>,
    rows: Vec<Row>,
}

impl Default for Catalog {
    fn default() -> Self {
        Self::new(&[])
    }
}

/// One row the slash panel can offer: a spelling the user can send.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Row {
    /// The spelling, which Tab puts in the composer: `/thread create`.
    pub text: String,
    /// The usage's argument part after the spelling, with its leading space
    /// (` [title]`); empty when there is none.
    pub hint: String,
    pub description: String,
    /// For a spelling other than the command's own: the command it runs.
    pub target: Option<String>,
    pub on_enter: Option<OnEnter>,
    pub tier: Tier,
    /// An alias that is a menu row of its own (a listed alias, the user's
    /// own alias). Other aliases are offered only once typed.
    pub listed: bool,
    /// Arguments or subcommands can follow: Tab adds a space.
    pub takes_input: bool,
    /// `text` folded for matching.
    pub(crate) key: String,
}

impl Row {
    /// The panel's word for what Enter does (`shows`, `runs`, ...), empty
    /// when the server did not say.
    #[must_use]
    pub fn marker(&self) -> &'static str {
        self.on_enter.map_or("", OnEnter::marker)
    }

    /// A canonical spelling, or an alias that is a menu row of its own.
    pub(crate) fn first_class(&self) -> bool {
        self.target.is_none() || self.listed
    }

    /// The command the row runs, folded.
    pub(crate) fn runs(&self) -> String {
        self.target.as_deref().unwrap_or(&self.text).to_lowercase()
    }
}

impl Catalog {
    /// The catalog from the entries of `GET /commands`. An entry that is not
    /// an object, has no path, or runs elsewhere than the command route or a
    /// turn is skipped.
    #[must_use]
    pub fn new(entries: &[Value]) -> Self {
        let commands: Vec<Command> = entries.iter().filter_map(parse_command).collect();
        let roots = build_roots(&commands);
        let rows = build_rows(&commands, &roots);
        Self {
            commands,
            roots,
            rows,
        }
    }

    /// The catalog's commands in the server's order.
    #[must_use]
    pub fn commands(&self) -> &[Command] {
        &self.commands
    }

    /// No server catalog: before the first fetch, or an empty answer.
    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.commands.is_empty()
    }

    /// The catalog command a typed line names, read as the Python registry
    /// reads it: the first word names a root, the next words walk down its
    /// subcommands. `None` for a line that is not a command, a word the
    /// catalog does not know, a group with no command of its own, and a
    /// command this client owns.
    ///
    /// ```
    /// # use nym_core::command::Catalog;
    /// let entries = serde_json::json!([{"path": ["thread", "rename"], "aliases": ["/title"]}]);
    /// let catalog = Catalog::new(entries.as_array().unwrap());
    /// assert_eq!(catalog.lookup("/TITLE my title").unwrap().spelling(), "/thread rename");
    /// ```
    #[must_use]
    pub fn lookup(&self, line: &str) -> Option<&Command> {
        let mut words = line.split_whitespace();
        let first = words.next()?;
        if !first.starts_with('/') {
            return None;
        }
        match self.root(first)? {
            Root::Family(family) => {
                let path = self.descend(family, words).0;
                self.commands.iter().find(|command| command.path == path)
            }
            Root::Alias { command, .. } => self.commands.get(*command),
            Root::Owned(_) => None,
        }
    }

    /// What a typed word names as a root.
    pub(crate) fn root(&self, word: &str) -> Option<&Root> {
        self.roots.get(&fold(word))
    }

    /// The panel's rows, sorted by text.
    pub(crate) fn rows(&self) -> &[Row] {
        &self.rows
    }

    /// Walks down `family` by `words`: the path reached and how many words
    /// it used.
    pub(crate) fn descend<'w>(
        &self,
        family: &str,
        words: impl IntoIterator<Item = &'w str>,
    ) -> (Vec<String>, usize) {
        let mut path = vec![family.to_owned()];
        let mut used = 0;
        for word in words {
            path.push(fold(word));
            let exists = self
                .commands
                .iter()
                .any(|command| command.path.starts_with(&path));
            if !exists {
                path.pop();
                break;
            }
            used += 1;
        }
        (path, used)
    }

    /// Whether any command of `family` takes a secret.
    pub(crate) fn family_takes_secret(&self, family: &str) -> bool {
        self.commands
            .iter()
            .any(|command| command.path[0] == family && command.takes_secret)
    }
}

/// A word as lookups compare it: trimmed, without leading slashes, lower
/// case, `-` read as `_`.
pub(crate) fn fold(word: &str) -> String {
    word.trim()
        .trim_start_matches('/')
        .to_lowercase()
        .replace('-', "_")
}

/// Stored path tokens as shown: `background set-url`.
fn display_path(path: &[String]) -> String {
    path.iter()
        .map(|token| token.replace('_', "-"))
        .collect::<Vec<_>>()
        .join(" ")
}

/// Server text for one row: cleaned, line breaks and tabs made spaces.
fn one_line(text: &str) -> String {
    sanitize(text).replace(['\n', '\t'], " ")
}

/// A field as text: a string, or empty for anything else.
fn text_field(object: &Map<String, Value>, key: &str) -> String {
    object
        .get(key)
        .and_then(Value::as_str)
        .map(one_line)
        .unwrap_or_default()
}

/// A list of strings; other elements are skipped.
fn strings(object: &Map<String, Value>, key: &str) -> Vec<String> {
    match object.get(key) {
        Some(Value::Array(items)) => items
            .iter()
            .filter_map(Value::as_str)
            .map(|item| one_line(item).trim().trim_start_matches('/').to_owned())
            .filter(|item| !item.is_empty())
            .collect(),
        _ => Vec::new(),
    }
}

/// Python's truth value of a JSON value.
fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(flag) => *flag,
        Value::Number(number) => number.as_f64().is_some_and(|number| number != 0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(fields) => !fields.is_empty(),
    }
}

fn parse_command(entry: &Value) -> Option<Command> {
    let object = entry.as_object()?;
    let execution_kind = match object.get("execution_kind") {
        None | Some(Value::Null) => ExecutionKind::Command,
        Some(Value::String(kind)) if kind == "command" || kind.is_empty() => ExecutionKind::Command,
        Some(Value::String(kind)) if kind == "chat_stream" => ExecutionKind::ChatStream,
        Some(_) => return None,
    };
    let path: Vec<String> = match object.get("path") {
        Some(Value::Array(parts)) => parts
            .iter()
            .map(|part| match part {
                Value::String(text) => one_line(text),
                other => other.to_string(),
            })
            .map(|part| part.trim().to_lowercase().replace('-', "_"))
            .filter(|part| !part.is_empty())
            .collect(),
        _ => text_field(object, "name")
            .split_whitespace()
            .map(|part| part.to_lowercase().replace('-', "_"))
            .collect(),
    };
    if path.is_empty() || path.iter().any(|part| part.contains(char::is_whitespace)) {
        return None;
    }
    let listed_aliases = match object.get("listed_aliases") {
        Some(Value::Array(rows)) => rows
            .iter()
            .filter_map(Value::as_object)
            .filter_map(|row| {
                let name = text_field(row, "name")
                    .trim()
                    .trim_start_matches('/')
                    .to_owned();
                (!name.is_empty()).then(|| ListedAlias {
                    name,
                    usage: text_field(row, "usage"),
                    description: text_field(row, "description"),
                })
            })
            .collect(),
        _ => Vec::new(),
    };
    let takes_secret = match object.get("params") {
        Some(Value::Array(params)) => params
            .iter()
            .filter_map(Value::as_object)
            .any(|param| param.get("no_echo").is_some_and(truthy)),
        _ => false,
    };
    Some(Command {
        id: text_field(object, "id"),
        description: text_field(object, "description"),
        usage: text_field(object, "usage"),
        category: text_field(object, "category"),
        tier: Tier::parse(&text_field(object, "tier")),
        on_enter: OnEnter::parse(&text_field(object, "on_enter")),
        execution_kind,
        aliases: strings(object, "aliases"),
        listed_aliases,
        user_aliases: strings(object, "user_aliases")
            .into_iter()
            .map(|alias| alias.to_lowercase())
            .filter(|alias| !alias.contains(char::is_whitespace))
            .collect(),
        takes_secret,
        path,
    })
}

fn build_roots(commands: &[Command]) -> BTreeMap<String, Root> {
    let mut roots = BTreeMap::new();
    for command in commands {
        roots
            .entry(command.path[0].clone())
            .or_insert_with(|| Root::Family(command.path[0].clone()));
    }
    for command in commands.iter().filter(|command| command.path.len() == 1) {
        for alias in &command.aliases {
            if !alias.contains(char::is_whitespace) {
                roots
                    .entry(fold(alias))
                    .or_insert_with(|| Root::Family(command.path[0].clone()));
            }
        }
    }
    for owned in OWNED.iter().filter(|owned| !owned.name.contains(' ')) {
        for word in std::iter::once(owned.name).chain(owned.aliases.iter().copied()) {
            roots.insert(fold(word), Root::Owned(owned.command));
        }
    }
    // Root-shaped aliases of deeper commands, where the word is free. A
    // flat `<family>_<verb>` alias of the command's own family is the chat
    // platforms' spelling of a path and is not keyed.
    for (index, command) in commands.iter().enumerate() {
        if command.path.len() < 2 {
            continue;
        }
        for alias in &command.aliases {
            let spelling = alias.to_lowercase();
            let word = fold(&spelling);
            if word.is_empty() || spelling.contains(char::is_whitespace) || word == command.path[0]
            {
                continue;
            }
            if let Some((head, _)) = spelling.split_once('_')
                && matches!(roots.get(&fold(head)), Some(Root::Family(family)) if *family == command.path[0])
            {
                continue;
            }
            roots.entry(word).or_insert(Root::Alias {
                command: index,
                spelling,
                user: false,
            });
        }
    }
    for (index, command) in commands.iter().enumerate() {
        for alias in &command.user_aliases {
            roots.entry(fold(alias)).or_insert_with(|| Root::Alias {
                command: index,
                spelling: alias.clone(),
                user: true,
            });
        }
    }
    roots
}

/// Where a node of the command tree comes from.
#[derive(Clone, Copy)]
enum Node<'a> {
    Catalog(&'a Command),
    /// A path the catalog has commands under but no command at.
    Group,
    Owned(&'static OwnedCommand),
    OwnedSubcommand(&'static OwnedSubcommand),
}

/// The slash panel's rows: every node of the command tree (catalog
/// families with the client's own commands merged in) with its alias
/// spellings, then the root-shaped and user aliases, as the Python client's
/// completion items are built (`registry.py` `_completion_items_for_command`).
fn build_rows(commands: &[Command], roots: &BTreeMap<String, Root>) -> Vec<Row> {
    let mut nodes: BTreeMap<Vec<String>, Node<'_>> = BTreeMap::new();
    for command in commands {
        for depth in 1..command.path.len() {
            nodes
                .entry(command.path[..depth].to_vec())
                .or_insert(Node::Group);
        }
    }
    for command in commands {
        nodes.insert(command.path.clone(), Node::Catalog(command));
    }
    for owned in OWNED {
        let path: Vec<String> = owned.name.split(' ').map(fold).collect();
        if path.len() == 1 {
            // The client's own command replaces the server's at its root,
            // with everything under it.
            nodes.retain(|key, _| key.first() != path.first());
        }
        for subcommand in owned.subcommands {
            let mut path = path.clone();
            path.push(fold(subcommand.name));
            nodes.insert(path, Node::OwnedSubcommand(subcommand));
        }
        nodes.insert(path, Node::Owned(owned));
    }

    // Each node's children, by its path, in one pass: the words that can
    // follow it (each child's own and its aliases).
    let mut child_words: BTreeMap<&[String], Vec<String>> = BTreeMap::new();
    for (path, node) in &nodes {
        if let Some((word, parent)) = path.split_last() {
            let words = child_words.entry(parent).or_default();
            words.push(word.clone());
            if let Node::Owned(owned) = node {
                words.extend(owned.aliases.iter().map(|alias| fold(alias)));
            }
        }
    }
    let mut rows = Vec::new();
    for (path, node) in &nodes {
        let words = child_words.get(path.as_slice());
        let has_children = words.is_some();
        node_rows(
            path,
            *node,
            has_children,
            words.map_or(&[], Vec::as_slice),
            &mut rows,
        );
    }
    for root in roots.values() {
        if let Root::Alias {
            command,
            spelling,
            user,
        } = root
            && let Some(command) = commands.get(*command)
        {
            rows.push(alias_proxy_row(command, spelling, *user));
        }
    }
    rows.sort_by(|a, b| a.text.cmp(&b.text));
    rows
}

/// A node's own row and its alias rows.
fn node_rows(
    path: &[String],
    node: Node<'_>,
    has_children: bool,
    child_words: &[String],
    rows: &mut Vec<Row>,
) {
    let display = display_path(path);
    let text = format!("/{display}");
    let parent = display_path(&path[..path.len() - 1]);
    let (description, usage, on_enter, tier) = match node {
        Node::Catalog(command) => (
            command.description.clone(),
            command.usage.clone(),
            command.on_enter,
            command.tier,
        ),
        Node::Group => (
            format!("{display} commands"),
            format!("/{display} <subcommand>"),
            Some(OnEnter::Args),
            Tier::Standard,
        ),
        Node::Owned(owned) => (
            owned.description.to_owned(),
            owned.usage.to_owned(),
            Some(owned.on_enter),
            owned.tier,
        ),
        Node::OwnedSubcommand(subcommand) => (
            subcommand.description.to_owned(),
            subcommand.usage.to_owned(),
            Some(subcommand.on_enter),
            Tier::Standard,
        ),
    };
    let usage = full_usage(&text, &parent, &usage);
    let mut hint = usage_suffix(&text, &usage).to_owned();
    if hint
        .split_whitespace()
        .next()
        .is_some_and(|first| child_words.contains(&fold(first)))
    {
        // `/theme show`: the usage names a default subcommand, not an
        // argument.
        hint.clear();
    }
    let takes_input = has_children || !hint.trim().is_empty();

    // Alias spellings: a root's own words, or a subcommand's whole-path
    // aliases under the same parent, plus the stored `_` spelling.
    let mut aliases: Vec<String> = Vec::new();
    let mut listings: &[ListedAlias] = &[];
    match node {
        Node::Catalog(command) => {
            listings = &command.listed_aliases;
            let stored_parent = command.path[..path.len() - 1].join(" ");
            for alias in &command.aliases {
                let belongs = if path.len() == 1 {
                    !alias.contains(char::is_whitespace)
                } else {
                    alias.starts_with(&format!("{stored_parent} "))
                };
                if belongs {
                    aliases.push(alias.clone());
                }
            }
            let last = &command.path[path.len() - 1];
            if last.contains('_') {
                aliases.push(last.clone());
            }
        }
        Node::Owned(owned) => aliases.extend(owned.aliases.iter().map(|&alias| alias.to_owned())),
        Node::Group | Node::OwnedSubcommand(_) => {}
    }

    for alias in aliases {
        let alias_text = if path.len() == 1 {
            format!("/{alias}")
        } else {
            let lowered = alias.to_lowercase();
            let rest = lowered
                .strip_prefix(&format!("{parent} "))
                .unwrap_or(&lowered);
            format!("/{parent} {rest}")
        };
        let listing = listings
            .iter()
            .find(|listing| fold(&listing.name) == fold(&alias_text));
        let alias_hint = match listing {
            Some(listing) => usage_suffix(&alias_text, &listing.usage).to_owned(),
            None => hint.clone(),
        };
        let alias_description = listing
            .map(|listing| listing.description.clone())
            .filter(|description| !description.is_empty())
            .unwrap_or_else(|| description.clone());
        rows.push(Row {
            key: alias_text.to_lowercase(),
            takes_input: has_children || !alias_hint.trim().is_empty(),
            text: alias_text,
            hint: alias_hint,
            description: alias_description,
            target: Some(text.clone()),
            on_enter,
            tier,
            listed: listing.is_some(),
        });
    }
    rows.push(Row {
        key: text.to_lowercase(),
        text,
        hint,
        description,
        target: None,
        on_enter,
        tier,
        listed: false,
        takes_input,
    });
}

/// The row of a root-shaped alias (`/new`) or of the user's own alias.
fn alias_proxy_row(command: &Command, spelling: &str, user: bool) -> Row {
    let text = format!("/{spelling}");
    let target = command.spelling();
    if user {
        return Row {
            key: text.to_lowercase(),
            text,
            hint: String::new(),
            description: format!("Your alias for {target}"),
            target: Some(target),
            // The catalog names the alias, not what it expands to, so Enter
            // sends it as typed: never a marker that waits for input.
            on_enter: match command.on_enter {
                Some(OnEnter::Args) => Some(OnEnter::Acts),
                other => other,
            },
            tier: command.tier,
            listed: true,
            takes_input: false,
        };
    }
    let listing = command
        .listed_aliases
        .iter()
        .find(|listing| fold(&listing.name) == fold(spelling));
    let (description, usage) = match listing {
        Some(listing) => (
            Some(listing.description.clone()).filter(|description| !description.is_empty()),
            if listing.usage.is_empty() {
                text.clone()
            } else {
                listing.usage.clone()
            },
        ),
        None => (
            None,
            format!("{text}{}", usage_suffix(&target, &command.usage)),
        ),
    };
    let hint = usage_suffix(&text, &usage).to_owned();
    Row {
        key: text.to_lowercase(),
        takes_input: !hint.trim().is_empty(),
        text,
        hint,
        description: description.unwrap_or_else(|| command.description.clone()),
        target: Some(target),
        on_enter: command.on_enter,
        tier: command.tier,
        listed: listing.is_some(),
    }
}

/// The usage spelled from the root (`_full_usage`): a usage written
/// relative to its parent gets the parent in front.
fn full_usage(text: &str, parent: &str, usage: &str) -> String {
    if usage.is_empty() {
        return text.to_owned();
    }
    if !parent.is_empty() && !usage.starts_with(&format!("/{parent} ")) {
        return format!("/{parent} {}", usage.trim_start_matches('/'));
    }
    usage.to_owned()
}

/// The argument part of `usage` after the spelling `text` (`usage_suffix`):
/// empty when the usage names no arguments or spells another command.
pub(crate) fn usage_suffix<'u>(text: &str, usage: &'u str) -> &'u str {
    let length = text.chars().count();
    let split = usage
        .char_indices()
        .nth(length)
        .map_or(usage.len(), |(index, _)| index);
    if usage.chars().count() < length || usage[..split].to_lowercase() != text.to_lowercase() {
        return "";
    }
    let suffix = &usage[split..];
    if !suffix.starts_with(char::is_whitespace) || suffix.trim().is_empty() {
        return "";
    }
    suffix
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_usage_suffix_needs_the_whole_spelling_and_a_word_boundary() {
        assert_eq!(usage_suffix("/thread", "/thread [title]"), " [title]");
        assert_eq!(usage_suffix("/THREAD", "/thread [title]"), " [title]");
        assert_eq!(usage_suffix("/thread", "/threads [x]"), "");
        assert_eq!(usage_suffix("/thread", "/thread"), "");
        assert_eq!(usage_suffix("/thread", "/thread   "), "");
        assert_eq!(usage_suffix("/thread create", "/thread"), "");
        assert_eq!(usage_suffix("/é", "/é <x>"), " <x>");
    }

    #[test]
    fn a_relative_usage_gets_its_parent() {
        assert_eq!(full_usage("/a b", "a", "b <x>"), "/a b <x>");
        assert_eq!(full_usage("/a b", "a", "/a b <x>"), "/a b <x>");
        assert_eq!(full_usage("/a", "", ""), "/a");
    }
}
