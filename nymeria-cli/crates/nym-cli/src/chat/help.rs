//! `/help` on this terminal (D04): the server's help cards, with this
//! client's own commands added where they belong.
//!
//! `/help`, `/help all` and `/help all <category>` are the server's
//! listings; [`merge`] adds the client's own commands to them under the
//! server category each one names (`OWNED`). The listings are markdown the
//! server writes in three shapes (`core/command_service.py`: the index of
//! roots by category, the full table under `### Category` headings, and one
//! category's table); a shape this client does not recognize keeps the
//! server's text whole and gets the client's commands as a table of their
//! own at the end. `/help <command>` for a command of this client's is
//! answered here by [`card`]; for any other command it is the server's card.
//!
//! With no connection the same listings are made here from the catalog at
//! hand ([`from_catalog`], D81), in the server's shapes, so [`merge`] reads
//! them as it reads the server's.

use nym_core::command::{Catalog, Command, OWNED, Owned, OwnedCommand};

const TABLE_HEADER: &str = "| Command | Usage | Description |";
const TABLE_RULE: &str = "| --- | --- | --- |";
const SUBCOMMAND_HEADER: &str = "| Subcommand | Usage | Description |";
const LISTING_TITLE: &str = "## Nymeria Slash Commands";
const CATEGORY_TITLE: &str = "## Nymeria Slash Commands: ";
/// Where the keys are, which no listing of commands says.
const KEYS_LINE: &str = "The word `help` without a slash lists the keys.";

/// The server's `/help` listing with the client's own commands added (a
/// category's listing gets that category's only), and where the keys are.
pub fn merge(markdown: &str) -> String {
    let mut lines: Vec<String> = markdown.lines().map(str::to_owned).collect();
    let mut listed: Vec<&OwnedCommand> = listed_own().collect();
    let category = lines
        .iter()
        .find_map(|line| line.strip_prefix(CATEGORY_TITLE))
        .map(|category| category.trim().to_owned());
    let merged = if let Some(category) = category {
        listed.retain(|owned| owned.category.eq_ignore_ascii_case(&category));
        let rows: Vec<String> = listed.iter().map(|owned| table_row(owned)).collect();
        after_first_table(&mut lines, rows)
    } else if lines.iter().any(|line| heading(line).is_some()) {
        into_sections(&mut lines, &listed);
        true
    } else if lines.iter().any(|line| index_line(line).is_some()) {
        into_index(&mut lines, &listed);
        true
    } else {
        false
    };
    if !merged && !listed.is_empty() {
        lines.push(String::new());
        lines.push("### This terminal".to_owned());
        lines.push(String::new());
        lines.push(TABLE_HEADER.to_owned());
        lines.push(TABLE_RULE.to_owned());
        lines.extend(listed.iter().map(|owned| table_row(owned)));
    }
    // At its top: under its title, where it has one.
    let top = usize::from(lines.first().is_some_and(|line| line.starts_with("## ")));
    let keys = if top == 0 {
        [KEYS_LINE, ""]
    } else {
        ["", KEYS_LINE]
    };
    lines.splice(top..top, keys.map(str::to_owned));
    lines.join("\n")
}

/// This client's own commands, for the listings: `/help` is the server's.
fn listed_own() -> impl Iterator<Item = &'static OwnedCommand> {
    OWNED.iter().filter(|owned| owned.command != Owned::Help)
}

/// What `/help <args>` shows from the catalog kept from the last connection:
/// the index, the full table (`all`), one category's table (`all <category>`)
/// or one command's card, with this client's own commands in the listings.
/// A card has less than the server's: the catalog's entry is all there is.
pub fn from_catalog(catalog: &Catalog, args: &str) -> String {
    let commands = catalog.commands();
    let mut words = args.split_whitespace();
    let text = match words.next() {
        None => merge(&index(commands)),
        Some(all) if all.eq_ignore_ascii_case("all") => {
            let category = words.collect::<Vec<_>>().join(" ");
            if category.is_empty() {
                let mut lines = vec![LISTING_TITLE.to_owned()];
                for name in names(commands) {
                    lines.extend([String::new(), format!("### {name}"), String::new()]);
                    lines.extend(category_table(commands, name));
                }
                merge(&lines.join("\n"))
            } else {
                // One the catalog has, or one only this client's own
                // commands are in: `/help all` lists both.
                let own = listed_own().map(|owned| owned.category);
                let mut known = names(commands).into_iter().chain(own);
                match known.find(|name| name.eq_ignore_ascii_case(&category)) {
                    None => format!("No category named {category}: /help all lists them."),
                    Some(name) => {
                        let mut lines = vec![format!("{CATEGORY_TITLE}{name}"), String::new()];
                        lines.extend(category_table(commands, name));
                        merge(&lines.join("\n"))
                    }
                }
            }
        }
        Some(_) => match catalog_card(catalog, args) {
            Some(card) => card,
            None => format!("No command named {}: /help lists them.", args.trim()),
        },
    };
    format!(
        "{text}\n\nNot connected: this is the list kept from the last connection, so it may be out \
         of date."
    )
}

/// The categories of `commands`, sorted as the server sorts them.
fn names(commands: &[Command]) -> Vec<&str> {
    let mut names: Vec<&str> = commands
        .iter()
        .map(|command| command.category.as_str())
        .collect();
    names.sort_by_key(|name| name.to_lowercase());
    names.dedup();
    names
}

/// The server's `/help`: the root commands by category.
fn index(commands: &[Command]) -> String {
    let mut lines = vec![LISTING_TITLE.to_owned(), String::new()];
    for name in names(commands) {
        let mut roots: Vec<String> = commands
            .iter()
            .filter(|command| command.category == name)
            .map(|command| format!("`{}`", root(command)))
            .collect();
        roots.sort();
        roots.dedup();
        lines.push(format!("**{name}:** {}", roots.join(", ")));
    }
    lines.push(String::new());
    lines.push(
        "Type `/help <command>` for one command's usage and subcommands, or `/help all` for the \
         full table."
            .to_owned(),
    );
    lines.join("\n")
}

/// The first word of a command, as typed: `/thread`.
fn root(command: &Command) -> String {
    let spelling = command.spelling();
    spelling
        .split_once(' ')
        .map_or(spelling.clone(), |(root, _)| root.to_owned())
}

/// One category's table, as the server lays it out.
fn category_table(commands: &[Command], category: &str) -> Vec<String> {
    let mut lines = vec![TABLE_HEADER.to_owned(), TABLE_RULE.to_owned()];
    lines.extend(
        commands
            .iter()
            .filter(|command| command.category == category)
            .map(|command| {
                format!(
                    "| `{}` | `{}` | {} |",
                    command.spelling(),
                    escape(&command.usage),
                    escape(&command.description)
                )
            }),
    );
    lines
}

/// The card for the command, or the family, that `args` name.
fn catalog_card(catalog: &Catalog, args: &str) -> Option<String> {
    let line = format!("/{}", args.trim().trim_start_matches('/'));
    let found = catalog.lookup(&line);
    let family = match found {
        Some(command) => command.spelling(),
        None => line.split_whitespace().next()?.to_lowercase(),
    };
    let below = format!("{family} ");
    let mut children: Vec<(String, &Command)> = catalog
        .commands()
        .iter()
        .filter_map(|command| {
            let name = command.spelling().strip_prefix(&below)?.to_owned();
            Some((name, command))
        })
        .collect();
    children.sort_by(|a, b| a.0.cmp(&b.0));
    let mut lines = vec![format!("## {family}"), String::new()];
    match found {
        Some(command) => lines.extend([
            command.description.clone(),
            String::new(),
            format!("Usage: `{}`", command.usage),
        ]),
        None if children.is_empty() => return None,
        None => lines.push(format!("`{family}` requires a subcommand.")),
    }
    if !children.is_empty() {
        lines.extend([
            String::new(),
            SUBCOMMAND_HEADER.to_owned(),
            TABLE_RULE.to_owned(),
        ]);
        lines.extend(children.iter().map(|(name, command)| {
            format!(
                "| {name} | `{}` | {} |",
                escape(&command.usage),
                escape(&command.description)
            )
        }));
    }
    Some(lines.join("\n"))
}

/// The card for one of this client's own commands, in the shape of the
/// server's cards.
pub fn card(command: Owned) -> String {
    let spec = command.spec();
    let mut lines = vec![
        format!("## /{}", spec.name),
        String::new(),
        spec.description.to_owned(),
        String::new(),
        format!("Usage: `{}`", spec.usage),
    ];
    if !spec.aliases.is_empty() {
        let family = spec
            .name
            .rsplit_once(' ')
            .map_or(String::new(), |(family, _)| format!("{family} "));
        let aliases: Vec<String> = spec
            .aliases
            .iter()
            .map(|alias| format!("`/{family}{alias}`"))
            .collect();
        lines.push(String::new());
        lines.push(format!("Also: {}", aliases.join(", ")));
    }
    if !spec.subcommands.is_empty() {
        lines.push(String::new());
        lines.push(SUBCOMMAND_HEADER.to_owned());
        lines.push(TABLE_RULE.to_owned());
        for sub in spec.subcommands {
            lines.push(format!(
                "| {} | `{}` | {} |",
                sub.name,
                escape(sub.usage),
                escape(sub.description)
            ));
        }
    }
    lines.push(String::new());
    lines.push("nym runs this one itself.".to_owned());
    lines.join("\n")
}

/// One row of a listing table for a command of this client's.
fn table_row(owned: &OwnedCommand) -> String {
    format!(
        "| `/{}` | `{}` | {} |",
        owned.name,
        escape(owned.usage),
        escape(owned.description)
    )
}

/// A table cell's text, its pipes escaped as the server escapes them.
fn escape(text: &str) -> String {
    text.replace('|', "\\|")
}

/// The category a `### Category` heading names.
fn heading(line: &str) -> Option<&str> {
    line.strip_prefix("### ").map(str::trim)
}

/// The category and the items of an index line, `**Thread:** `/a`, `/b``.
fn index_line(line: &str) -> Option<(&str, &str)> {
    let rest = line.strip_prefix("**")?;
    let (category, items) = rest.split_once(":**")?;
    Some((category, items.trim()))
}

/// Inserts `rows` after the last row of the first table. False when there
/// is no table.
fn after_first_table(lines: &mut Vec<String>, rows: Vec<String>) -> bool {
    let Some(start) = lines.iter().position(|line| line.starts_with('|')) else {
        return false;
    };
    let end = table_end(lines, start);
    lines.splice(end..end, rows);
    true
}

/// The index just past the table whose first row is at `start`.
fn table_end(lines: &[String], start: usize) -> usize {
    let mut end = start;
    while end < lines.len() && lines[end].starts_with('|') {
        end += 1;
    }
    end
}

/// The categories of `listed`, in their first order.
fn categories<'a>(listed: &[&'a OwnedCommand]) -> Vec<&'a str> {
    let mut categories: Vec<&str> = Vec::new();
    for owned in listed {
        if !categories.contains(&owned.category) {
            categories.push(owned.category);
        }
    }
    categories
}

/// The full listing: each command into its category's table, a category
/// the server did not list as a new section in its sorted place.
fn into_sections(lines: &mut Vec<String>, listed: &[&OwnedCommand]) {
    for category in categories(listed) {
        let rows: Vec<String> = listed
            .iter()
            .filter(|owned| owned.category == category)
            .map(|owned| table_row(owned))
            .collect();
        let found = lines
            .iter()
            .position(|line| heading(line).is_some_and(|name| name.eq_ignore_ascii_case(category)));
        if let Some(at) = found {
            let start = lines[at + 1..]
                .iter()
                .position(|line| !line.trim().is_empty())
                .map_or(lines.len(), |offset| at + 1 + offset);
            let end = table_end(lines, start);
            lines.splice(end..end, rows);
            continue;
        }
        let mut section = vec![
            format!("### {category}"),
            String::new(),
            TABLE_HEADER.to_owned(),
            TABLE_RULE.to_owned(),
        ];
        section.extend(rows);
        section.push(String::new());
        let folded = category.to_lowercase();
        let before = lines
            .iter()
            .position(|line| heading(line).is_some_and(|name| name.to_lowercase() > folded));
        let at = before.unwrap_or_else(|| {
            // After the last table, keeping its blank row before the
            // section.
            let last = lines.iter().rposition(|line| line.starts_with('|'));
            match last {
                Some(last)
                    if lines
                        .get(last + 1)
                        .is_some_and(|line| line.trim().is_empty()) =>
                {
                    last + 2
                }
                Some(last) => {
                    section.insert(0, String::new());
                    last + 1
                }
                None => lines.len(),
            }
        });
        lines.splice(at..at, section);
    }
}

/// The index of roots: each root command into its category's line, sorted
/// with the server's; a category the server did not list as a new line in
/// its sorted place. Commands that are subcommands of a server family are
/// under that family's root already.
fn into_index(lines: &mut Vec<String>, listed: &[&OwnedCommand]) {
    let roots: Vec<&&OwnedCommand> = listed
        .iter()
        .filter(|owned| !owned.name.contains(' '))
        .collect();
    for category in categories(listed) {
        let items: Vec<String> = roots
            .iter()
            .filter(|owned| owned.category == category)
            .map(|owned| format!("`/{}`", owned.name))
            .collect();
        if items.is_empty() {
            continue;
        }
        let found = lines.iter().position(|line| {
            index_line(line).is_some_and(|(name, _)| name.eq_ignore_ascii_case(category))
        });
        if let Some(at) = found {
            let Some((name, existing)) = index_line(&lines[at]) else {
                continue;
            };
            let mut all: Vec<String> = existing
                .split(", ")
                .filter(|item| !item.trim().is_empty())
                .map(str::to_owned)
                .collect();
            all.extend(items);
            all.sort_by_key(|item| item.to_lowercase());
            lines[at] = format!("**{name}:** {}", all.join(", "));
            continue;
        }
        let line = format!("**{category}:** {}", items.join(", "));
        let folded = category.to_lowercase();
        let before = lines.iter().position(|line| {
            index_line(line).is_some_and(|(name, _)| name.to_lowercase() > folded)
        });
        let at = before.unwrap_or_else(|| {
            lines
                .iter()
                .rposition(|line| index_line(line).is_some())
                .map_or(lines.len(), |last| last + 1)
        });
        lines.insert(at, line);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The server's `/help` index, in the shape `_help_index_markdown`
    /// writes.
    const INDEX: &str = "## Nymeria Slash Commands\n\n\
        **General:** `/help`\n\
        **Personal:** `/account`, `/me`\n\
        **Thread:** `/clear`, `/thread`\n\n\
        Type `/help <command>` for one command's usage and subcommands.";

    /// The server's `/help all`, in the shape `_help_markdown` writes.
    const FULL: &str = "## Nymeria Slash Commands\n\n\
        ### General\n\n\
        | Command | Usage | Description |\n\
        | --- | --- | --- |\n\
        | `/help` | `/help [command]` | Show help |\n\n\
        ### Thread\n\n\
        | Command | Usage | Description |\n\
        | --- | --- | --- |\n\
        | `/clear` | `/clear` | Clear history |\n\n\
        Values with spaces can be quoted.";

    #[test]
    fn the_index_gets_the_clients_roots_in_their_category_lines() {
        let merged = merge(INDEX);
        let lines: Vec<&str> = merged.lines().collect();
        assert_eq!(
            lines[..4],
            ["## Nymeria Slash Commands", "", KEYS_LINE, ""],
            "where the keys are, at the top"
        );
        let thread = lines
            .iter()
            .find(|line| line.starts_with("**Thread:**"))
            .expect("the thread line");
        // Sorted in with the server's roots.
        assert!(
            thread.starts_with("**Thread:** `/clear`, `/copy`, `/export`"),
            "{thread}"
        );
        assert!(
            thread.contains("`/retry`") && thread.contains("`/undo`"),
            "{thread}"
        );
        assert!(thread.contains("`/thread`"), "{thread}");
        // A category the server did not list (System) is a line of its own,
        // in its sorted place.
        let system = lines
            .iter()
            .position(|line| line.starts_with("**System:**"))
            .expect("a system line");
        let thread_at = lines
            .iter()
            .position(|line| line.starts_with("**Thread:**"))
            .expect("the thread line");
        assert!(system < thread_at, "{merged}");
        assert!(lines[system].contains("`/cls`,"), "{}", lines[system]);
        assert!(lines[system].contains("`/exit`,"), "{}", lines[system]);
        assert!(lines[system].contains("`/theme`"), "{}", lines[system]);
        // Every command of this client's is built: none is marked.
        assert!(!merged.contains("later build"), "{merged}");
        // A subcommand of a server family is not a root.
        assert!(!merged.contains("account switch"), "{merged}");
        // `/help` is the server's and is not listed twice.
        assert_eq!(merged.matches("`/help`").count(), 1);
        assert!(merged.ends_with("for one command's usage and subcommands."));
    }

    #[test]
    fn the_full_table_gets_rows_in_each_category_and_new_sections_in_order() {
        let merged = merge(FULL);
        let lines: Vec<&str> = merged.lines().collect();
        let at = |needle: &str| {
            lines
                .iter()
                .position(|line| line.contains(needle))
                .unwrap_or_else(|| panic!("no {needle:?} in\n{merged}"))
        };
        // Into the server's Thread table, after its rows.
        assert!(at("| `/clear` |") < at("| `/copy` |"));
        assert!(at("| `/copy` |") < at("Values with spaces"));
        // New sections, sorted: Personal and System between General and
        // Thread.
        assert!(at("### General") < at("### Personal"));
        assert!(at("### Personal") < at("### System"));
        assert!(at("### System") < at("### Thread"));
        assert!(at("### System") < at("| `/cls` |") && at("| `/cls` |") < at("### Thread"));
        assert!(lines[at("| `/cls` |")].ends_with("| Clear the screen and the scrollback |"));
        assert!(
            lines[at("| `/undo` |")].ends_with("| Remove the last exchange |"),
            "{merged}"
        );
        // A pipe in a usage is escaped as the server escapes it.
        assert!(
            lines[at("| `/verbose` |")].contains("`/verbose [on\\|off\\|status]`"),
            "{merged}"
        );
        // A family subcommand is listed whole in its category.
        assert!(at("| `/account switch` |") > at("### Personal"));
        // Every new section is a heading, a blank row and a table.
        let personal = at("### Personal");
        assert_eq!(lines[personal + 1], "");
        assert_eq!(lines[personal + 2], TABLE_HEADER);
        assert_eq!(lines[personal - 1], "", "a blank row before it");
    }

    #[test]
    fn a_category_table_gets_that_categorys_commands_only() {
        let category = "## Nymeria Slash Commands: Thread\n\n\
            | Command | Usage | Description |\n\
            | --- | --- | --- |\n\
            | `/clear` | `/clear` | Clear history |\n\n\
            Values with spaces can be quoted.";
        let merged = merge(category);
        assert!(merged.contains("| `/copy` |"), "{merged}");
        assert!(!merged.contains("| `/cls` |"), "System is not Thread");
        let copy = merged.find("| `/copy` |").expect("a row");
        assert!(copy < merged.find("Values with").expect("the hint"));
    }

    #[test]
    fn a_category_listing_without_a_table_gets_that_categorys_commands_only() {
        let merged = merge("## Nymeria Slash Commands: Thread\n\nNothing is listed here.");
        assert!(merged.contains("| `/copy` |"), "{merged}");
        assert!(
            !merged.contains("| `/cls` |"),
            "System is not Thread: {merged}"
        );
    }

    #[test]
    fn a_listing_of_an_unknown_shape_is_kept_and_gets_a_table_at_the_end() {
        let merged = merge("Something else entirely.");
        assert!(
            merged.starts_with(&format!("{KEYS_LINE}\n\nSomething else entirely.\n")),
            "{merged}"
        );
        assert!(merged.contains("### This terminal"));
        assert!(merged.contains("| `/cls` |"));
    }

    /// A catalog of three commands in two categories (OC03).
    fn kept() -> Catalog {
        let entries = serde_json::json!([
            {"path": ["thread", "create"], "usage": "/thread create [title]",
             "description": "Create a thread", "category": "Thread"},
            {"path": ["think"], "usage": "/think [on|off]",
             "description": "Set reasoning", "category": "LLM", "aliases": ["/t"]},
            {"path": ["thread", "delete"], "usage": "/thread delete <id>",
             "description": "Delete a thread", "category": "Thread"},
        ]);
        Catalog::new(entries.as_array().expect("a list"))
    }

    const KEPT: &str = "Not connected: this is the list kept from the last connection, so it may \
                        be out of date.";

    #[test]
    fn the_kept_catalog_makes_the_servers_listings() {
        let index = from_catalog(&kept(), "");
        let lines: Vec<&str> = index.lines().collect();
        assert_eq!(lines[0], "## Nymeria Slash Commands");
        assert!(lines.contains(&"**LLM:** `/think`"), "{index}");
        // The categories in the server's order, whatever the catalog's:
        // each once.
        let order: Vec<&str> = lines
            .iter()
            .filter_map(|line| Some(index_line(line)?.0))
            .collect();
        assert_eq!(order, ["LLM", "Personal", "System", "Thread"]);
        // A family is one root, with this client's own beside it.
        let thread = lines.iter().find(|line| line.starts_with("**Thread:**"));
        let thread = thread.expect("the thread line");
        assert_eq!(thread.matches("`/thread`").count(), 1, "{thread}");
        assert!(thread.contains("`/undo`"), "{thread}");
        assert_eq!(lines.last(), Some(&KEPT));

        let full = from_catalog(&kept(), "all");
        for row in [
            "### LLM",
            "| `/think` | `/think [on\\|off]` | Set reasoning |",
            "### Thread",
            "| `/thread create` | `/thread create [title]` | Create a thread |",
            "| `/thread delete` | `/thread delete <id>` | Delete a thread |",
            "| `/undo` |",
            "### System",
        ] {
            assert!(full.contains(row), "{row} in\n{full}");
        }

        let one = from_catalog(&kept(), "ALL thread");
        assert!(
            one.starts_with(
                "## Nymeria Slash Commands: Thread\n\nThe word `help` without a slash \
                             lists the keys.\n\n| Command |"
            ),
            "{one}"
        );
        assert!(
            one.contains("| `/thread delete` |") && one.contains("| `/undo` |"),
            "{one}"
        );
        assert!(
            !one.contains("/think") && !one.contains("| `/cls` |"),
            "{one}"
        );
        assert!(one.ends_with(KEPT), "{one}");
        assert!(from_catalog(&kept(), "all pets").starts_with("No category named pets: /help all"));
        // One that only this client's own commands are in: `/help all`
        // lists it, so it can be asked for.
        let system = from_catalog(&kept(), "all system");
        assert!(
            system.starts_with(
                "## Nymeria Slash Commands: System\n\nThe word `help` without a \
                                slash lists the keys.\n\n| Command |"
            ),
            "{system}"
        );
        assert!(
            system.contains("| `/cls` |") && !system.contains("| `/undo` |"),
            "{system}"
        );
    }

    #[test]
    fn the_kept_catalog_makes_a_card_for_a_command_and_for_a_family() {
        let think = from_catalog(&kept(), "/t");
        assert_eq!(
            think,
            format!("## /think\n\nSet reasoning\n\nUsage: `/think [on|off]`\n\n{KEPT}")
        );
        let thread = from_catalog(&kept(), "thread");
        assert!(
            thread.starts_with("## /thread\n\n`/thread` requires a subcommand.\n"),
            "{thread}"
        );
        assert!(
            thread.contains("| create | `/thread create [title]` | Create a thread |"),
            "{thread}"
        );
        // A pipe in a row is not a column.
        let entries = serde_json::json!([
            {"path": ["bar", "set"], "usage": "/bar set <a|b>", "description": "This | that",
             "category": "Thread"},
        ]);
        let bar = from_catalog(&Catalog::new(entries.as_array().expect("a list")), "bar");
        assert!(
            bar.contains("| set | `/bar set <a\\|b>` | This \\| that |"),
            "{bar}"
        );
        let delete = from_catalog(&kept(), "thread delete");
        assert!(delete.contains("Usage: `/thread delete <id>`"), "{delete}");
        assert!(!delete.contains("Subcommand"), "{delete}");
        assert!(from_catalog(&kept(), "nonesuch").starts_with("No command named nonesuch: /help"),);
    }

    #[test]
    fn a_card_says_what_the_command_is_and_that_this_client_runs_it() {
        let theme = card(Owned::Theme);
        assert!(theme.starts_with("## /theme\n\nCustomize this terminal's colors"));
        assert!(theme.contains("Usage: `/theme show`"));
        assert!(theme.contains("| set | `/theme set <slot> <#RRGGBB>` | Set one color |"));
        assert!(theme.ends_with("runs this one itself."), "{theme}");
        let exit = card(Owned::Exit);
        assert!(exit.contains("Also: `/quit`, `/q`"), "{exit}");
        let retry = card(Owned::Retry);
        assert!(retry.contains("Usage: `/retry [new prompt]`"), "{retry}");
        assert!(retry.ends_with("runs this one itself."), "{retry}");
        let switch = card(Owned::AccountSwitch);
        assert!(switch.contains("Also: `/account su`"), "{switch}");
    }
}
