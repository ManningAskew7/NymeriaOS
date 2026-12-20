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
//! The client's commands that this build does not run yet are listed and
//! marked, not hidden: the panel offers them too.

use nym_core::command::{OWNED, Owned, OwnedCommand};

/// What a command of this client's that this build does not run says of
/// itself in a listing.
const LATER: &str = "in a later build of this client";

const TABLE_HEADER: &str = "| Command | Usage | Description |";
const TABLE_RULE: &str = "| --- | --- | --- |";
const CATEGORY_TITLE: &str = "## Nymeria Slash Commands: ";

/// The server's `/help` listing with the client's own commands added: a
/// category's listing gets that category's only. `built` says which ones
/// this build runs.
pub fn merge(markdown: &str, built: impl Fn(Owned) -> bool) -> String {
    let mut lines: Vec<String> = markdown.lines().map(str::to_owned).collect();
    let mut listed: Vec<&OwnedCommand> = OWNED
        .iter()
        .filter(|owned| owned.command != Owned::Help)
        .collect();
    let category = lines
        .iter()
        .find_map(|line| line.strip_prefix(CATEGORY_TITLE))
        .map(|category| category.trim().to_owned());
    let merged = if let Some(category) = category {
        listed.retain(|owned| owned.category.eq_ignore_ascii_case(&category));
        let rows: Vec<String> = listed
            .iter()
            .map(|owned| table_row(owned, &built))
            .collect();
        after_first_table(&mut lines, rows)
    } else if lines.iter().any(|line| heading(line).is_some()) {
        into_sections(&mut lines, &listed, &built);
        true
    } else if lines.iter().any(|line| index_line(line).is_some()) {
        into_index(&mut lines, &listed, &built);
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
        lines.extend(listed.iter().map(|owned| table_row(owned, &built)));
    }
    lines.join("\n")
}

/// The card for one of this client's own commands, in the shape of the
/// server's cards.
pub fn card(command: Owned, built: bool) -> String {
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
        lines.push("| Subcommand | Usage | Description |".to_owned());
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
    lines.push(if built {
        "This terminal client runs it itself.".to_owned()
    } else {
        format!("This terminal client runs it itself, {LATER}.")
    });
    lines.join("\n")
}

/// One row of a listing table for a command of this client's.
fn table_row(owned: &OwnedCommand, built: &impl Fn(Owned) -> bool) -> String {
    let description = if built(owned.command) {
        owned.description.to_owned()
    } else {
        format!("{} ({LATER})", owned.description)
    };
    format!(
        "| `/{}` | `{}` | {} |",
        owned.name,
        escape(owned.usage),
        escape(&description)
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
fn into_sections(
    lines: &mut Vec<String>,
    listed: &[&OwnedCommand],
    built: &impl Fn(Owned) -> bool,
) {
    for category in categories(listed) {
        let rows: Vec<String> = listed
            .iter()
            .filter(|owned| owned.category == category)
            .map(|owned| table_row(owned, built))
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
fn into_index(lines: &mut Vec<String>, listed: &[&OwnedCommand], built: &impl Fn(Owned) -> bool) {
    let roots: Vec<&&OwnedCommand> = listed
        .iter()
        .filter(|owned| !owned.name.contains(' '))
        .collect();
    for category in categories(listed) {
        let items: Vec<String> = roots
            .iter()
            .filter(|owned| owned.category == category)
            .map(|owned| {
                if built(owned.command) {
                    format!("`/{}`", owned.name)
                } else {
                    format!("`/{}` ({LATER})", owned.name)
                }
            })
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

    fn only_help(command: Owned) -> bool {
        command == Owned::Help
    }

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
        let built = |command| {
            matches!(
                command,
                Owned::Help | Owned::Cls | Owned::Exit | Owned::Redraw | Owned::Verbose
            )
        };
        let merged = merge(INDEX, built);
        let lines: Vec<&str> = merged.lines().collect();
        assert_eq!(lines[0], "## Nymeria Slash Commands");
        let thread = lines
            .iter()
            .find(|line| line.starts_with("**Thread:**"))
            .expect("the thread line");
        // Sorted in with the server's roots; not built yet is said.
        assert!(
            thread.starts_with(&format!(
                "**Thread:** `/clear`, `/copy` ({LATER}), `/export` ({LATER})"
            )),
            "{thread}"
        );
        assert!(thread.contains("`/thread`"), "{thread}");
        // A category the server did not list (System) is a line of its own,
        // in its sorted place; its built commands are plain.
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
        assert!(
            lines[system].contains(&format!("`/theme` ({LATER})")),
            "{}",
            lines[system]
        );
        // A subcommand of a server family is not a root.
        assert!(!merged.contains("account switch"), "{merged}");
        // `/help` is the server's and is not listed twice.
        assert_eq!(merged.matches("`/help`").count(), 1);
        assert!(merged.ends_with("for one command's usage and subcommands."));
    }

    #[test]
    fn the_full_table_gets_rows_in_each_category_and_new_sections_in_order() {
        let built = |command| matches!(command, Owned::Cls | Owned::Help);
        let merged = merge(FULL, built);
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
        assert!(lines[at("| `/cls` |")].ends_with("| Clear the screen |"));
        assert!(
            lines[at("| `/theme` |")].ends_with(&format!("({LATER}) |")),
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
        let merged = merge(category, only_help);
        assert!(merged.contains("| `/copy` |"), "{merged}");
        assert!(!merged.contains("| `/cls` |"), "System is not Thread");
        let copy = merged.find("| `/copy` |").expect("a row");
        assert!(copy < merged.find("Values with").expect("the hint"));
    }

    #[test]
    fn a_category_listing_without_a_table_gets_that_categorys_commands_only() {
        let merged = merge(
            "## Nymeria Slash Commands: Thread\n\nNothing is listed here.",
            only_help,
        );
        assert!(merged.contains("| `/copy` |"), "{merged}");
        assert!(
            !merged.contains("| `/cls` |"),
            "System is not Thread: {merged}"
        );
    }

    #[test]
    fn a_listing_of_an_unknown_shape_is_kept_and_gets_a_table_at_the_end() {
        let merged = merge("Something else entirely.", only_help);
        assert!(merged.starts_with("Something else entirely.\n"));
        assert!(merged.contains("### This terminal"));
        assert!(merged.contains("| `/cls` |"));
    }

    #[test]
    fn a_card_says_what_the_command_is_and_whether_this_build_runs_it() {
        let theme = card(Owned::Theme, false);
        assert!(theme.starts_with("## /theme\n\nCustomize this terminal's colors"));
        assert!(theme.contains("Usage: `/theme show`"));
        assert!(theme.contains("| set | `/theme set <slot> <#RRGGBB>` | Set one color |"));
        assert!(theme.ends_with(&format!("{LATER}.")), "{theme}");
        let exit = card(Owned::Exit, true);
        assert!(exit.contains("Also: `/quit`, `/q`"), "{exit}");
        assert!(exit.ends_with("runs it itself."), "{exit}");
        let switch = card(Owned::AccountSwitch, false);
        assert!(switch.contains("Also: `/account su`"), "{switch}");
    }
}
