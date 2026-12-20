//! Where a submitted line goes (PLAN 4.12). The client reads the command
//! name to decide and nothing more: arguments are never tokenized, and a
//! forwarded line is sent exactly as it was typed.

use super::catalog::{Catalog, ExecutionKind, Root, fold};
use super::owned::{OWNED, Owned};

/// What to do with a submitted line.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Route<'a> {
    /// Not a command (no leading `/`): a chat message. Bare words such as
    /// `exit` are the session's to read.
    Message,
    /// `/stop` in any spelling of its first word, whatever follows, or any
    /// alias of the server's `stop`: stop the running turn here. Forwarded,
    /// it would stop the turn behind this client's back.
    Stop,
    /// A command this client runs itself. `args` is the rest of the line
    /// after its name, trimmed.
    Owned { command: Owned, args: &'a str },
    /// The catalog says it runs inside a turn (`/compact`, `/quick`): send
    /// the line as a chat message, as typed.
    ChatStream,
    /// Everything else, a word the catalog does not know included: send the
    /// line to `POST /commands/execute` exactly as typed. When the answer
    /// says it runs inside a turn after all (the catalog was stale), send it
    /// again as a chat message, once.
    Forward,
}

/// Routes `line`, the text the session submits (its ends trimmed, as the
/// Python client strips them). With [`Catalog::default`] (no catalog yet)
/// every command the client does not own is forwarded: the server decides.
///
/// ```
/// use nym_core::command::{Catalog, Owned, Route, route};
///
/// let catalog = Catalog::default();
/// assert_eq!(route("/STOP now", &catalog), Route::Stop);
/// assert_eq!(
///     route("/theme set accent #ffffff", &catalog),
///     Route::Owned { command: Owned::Theme, args: "set accent #ffffff" }
/// );
/// assert_eq!(route("/memory save k \"a  b\"", &catalog), Route::Forward);
/// ```
#[must_use]
pub fn route<'a>(line: &'a str, catalog: &Catalog) -> Route<'a> {
    let line = line.trim();
    if !line.starts_with('/') {
        return Route::Message;
    }
    let mut words = line.split_whitespace();
    let first = words.next().unwrap_or_default();
    if first.eq_ignore_ascii_case("/stop") {
        return Route::Stop;
    }
    if let Some((command, used)) = owned(line, catalog) {
        return Route::Owned {
            command,
            args: after_words(line, used),
        };
    }
    match catalog.lookup(line) {
        Some(command) if command.path == ["stop"] => Route::Stop,
        Some(command) if command.execution_kind == ExecutionKind::ChatStream => Route::ChatStream,
        _ => Route::Forward,
    }
}

/// The command this client owns that `line` names, and how many words its
/// name used: the first word, or the first two for a family subcommand,
/// where the family may be spelled any way the catalog knows it.
fn owned(line: &str, catalog: &Catalog) -> Option<(Owned, usize)> {
    let mut words = line.split_whitespace();
    let first = fold(words.next()?);
    let second = words.next().map(fold);
    OWNED.iter().find_map(|entry| {
        let spellings = || {
            std::iter::once(entry.name.rsplit(' ').next().unwrap_or(entry.name))
                .chain(entry.aliases.iter().copied())
                .map(fold)
        };
        match entry.name.split_once(' ') {
            None => spellings()
                .any(|spelling| spelling == first)
                .then_some((entry.command, 1)),
            Some((family, _)) => {
                let second = second.as_ref()?;
                let names_family = first == family
                    || matches!(catalog.root(&first), Some(Root::Family(root)) if root == family);
                (names_family && spellings().any(|spelling| spelling == *second))
                    .then_some((entry.command, 2))
            }
        }
    })
}

/// `line` after its first `count` words, trimmed.
fn after_words(line: &str, count: usize) -> &str {
    let mut rest = line;
    for _ in 0..count {
        rest = rest.trim_start();
        let end = rest.find(char::is_whitespace).unwrap_or(rest.len());
        rest = &rest[end..];
    }
    rest.trim()
}
