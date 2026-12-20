//! Which submitted lines may carry a secret, so the history file (plain
//! text) and the session's recall never keep them. The rule is the Python
//! client's (`registry.py` `may_carry_secret`), and the text is read the way
//! the server reads a message for a command before it refuses one as chat
//! (`core/command_text.py` `command_candidates`): HTML references decoded,
//! NFKC applied, invisible format characters dropped, then each line walked
//! past what people and chat apps put in front of a command (quote marks,
//! code ticks, a mention, a wrapper such as `/quick`).
//!
//! Apply it to every submitted line, not only to lines that start with `/`:
//! `` `/auth set K7Q2 value` `` and `@work /auth set ...` carry one too.
//!
//! The entity table in `entities.rs` is generated from Python's own:
//!
//! ```text
//! python3 conformance/cli/commands/gen_entities.py > \
//!     nymeria-cli/crates/nym-core/src/command/entities.rs
//! ```

use std::borrow::Cow;

use icu_normalizer::ComposingNormalizerBorrowed;

use super::catalog::{Catalog, Root, fold};
use super::entities::{NAMED, NUMERIC_REPLACED};

/// Roots known to hold a secret-taking member even when the catalog does
/// not say so (an older server, or a role that does not see the member).
const SECRET_ROOTS: [&str; 4] = ["auth", "env", "provider", "settings"];

/// How many leading tokens of a line are walked (`/quick @work /auth set`
/// is three).
const MAX_LEADING_TOKENS: usize = 32;

/// Whether `text` may hold a credential typed as a command argument: any
/// argument to any command of a family that has a secret-taking member
/// (`/auth show CODE <key>` as much as `/auth set`), wherever in the text a
/// command can start; or any argument to a command-shaped word the catalog
/// does not know, which the server may read as an alias of one of those.
/// With [`Catalog::default`] every command word outside the client's own is
/// unknown, so any command line with arguments counts.
///
/// ```
/// use nym_core::command::{Catalog, may_carry_secret};
///
/// let catalog = Catalog::default();
/// assert!(may_carry_secret("/auth set K7Q2 value", &catalog));
/// assert!(may_carry_secret("> `/auth set K7Q2 value`", &catalog));
/// assert!(!may_carry_secret("/theme set accent #ffffff", &catalog));
/// assert!(!may_carry_secret("how do I use /auth set K7Q2 with my key?", &catalog));
/// ```
#[must_use]
pub fn may_carry_secret(text: &str, catalog: &Catalog) -> bool {
    candidates(text)
        .iter()
        .any(|(head, rest)| carries_secret(head, rest, catalog))
}

fn carries_secret(head: &str, rest: &str, catalog: &Catalog) -> bool {
    let has_arguments = !rest.trim_matches(is_space).is_empty();
    match catalog.root(head) {
        None => has_arguments && name_shaped(head),
        Some(Root::Owned(_)) => false,
        Some(Root::Alias { command, .. }) => {
            let takes_secret = catalog
                .commands()
                .get(*command)
                .is_some_and(|command| command.takes_secret);
            has_arguments && (takes_secret || SECRET_ROOTS.contains(&fold(head).as_str()))
        }
        Some(Root::Family(family)) => {
            if !(catalog.family_takes_secret(family) || SECRET_ROOTS.contains(&family.as_str())) {
                return false;
            }
            let words: Vec<&str> = rest.split(is_space).filter(|w| !w.is_empty()).collect();
            let used = catalog.descend(family, words.iter().copied()).1;
            used < words.len()
        }
    }
}

/// `/` and a name: a letter, then letters, digits, `_` and `-`. A path
/// (`/etc/hosts`) or a comment (`// todo`) is text, not a command.
fn name_shaped(head: &str) -> bool {
    let Some(name) = head.strip_prefix('/') else {
        return false;
    };
    let mut chars = name.chars();
    chars.next().is_some_and(|c| c.is_ascii_alphabetic())
        && chars.all(|c| c.is_ascii_alphanumeric() || c == '_' || c == '-')
}

/// Every place in `text` where a command may start, as (command word, the
/// rest of its line): `command_candidates`. Each line is read on its own;
/// on a line, mentions and leading commands are walked through, each
/// yielded in turn. `!auth` reads as `/auth`, `/auth@Bot` as `/auth`.
fn candidates(text: &str) -> Vec<(String, String)> {
    let normal = normalise(text);
    let mut found = Vec::new();
    for line in lines(&normal) {
        let mut rest = line;
        for _ in 0..MAX_LEADING_TOKENS {
            rest = &rest[lead_length(rest)..];
            let trimmed = rest.trim_start_matches(is_space);
            if trimmed.is_empty() {
                break;
            }
            let end = trimmed.find(is_space).unwrap_or(trimmed.len());
            let head = &trimmed[..end];
            rest = trimmed[end..].trim_start_matches(is_space);
            if head.starts_with('@') {
                continue;
            }
            let head = match head.strip_prefix('!') {
                Some(name) => format!("/{name}"),
                None => head.to_owned(),
            };
            if !head.starts_with('/') {
                break;
            }
            let head =
                without_bot_suffix(&head).trim_end_matches(['`', '"', '\'', '*', '_', '~', '|']);
            if head.chars().count() > 1 {
                found.push((head.to_owned(), rest.to_owned()));
            }
        }
    }
    found
}

/// Python's `str.isspace`: Unicode white space plus the four information
/// separators.
fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// Python's `str.splitlines`.
fn lines(text: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut chars = text.char_indices().peekable();
    while let Some((index, c)) = chars.next() {
        let breaks = matches!(
            c,
            '\n' | '\r'
                | '\u{b}'
                | '\u{c}'
                | '\u{1c}'
                | '\u{1d}'
                | '\u{1e}'
                | '\u{85}'
                | '\u{2028}'
                | '\u{2029}'
        );
        if !breaks {
            continue;
        }
        lines.push(&text[start..index]);
        start = index + c.len_utf8();
        if c == '\r' && chars.peek().is_some_and(|&(_, next)| next == '\n') {
            chars.next();
            start += 1;
        }
    }
    if start < text.len() {
        lines.push(&text[start..]);
    }
    lines
}

/// How much of `text` the lead pattern of `command_text.py` takes: runs of
/// white space and the markdown a command is copied with (a quote mark,
/// code ticks, emphasis, a bullet, a spoiler bar, an escaping backslash),
/// and chat mentions (`<@123>`, `<#chan>`, `<at>Name</at>`).
fn lead_length(text: &str) -> usize {
    let mut at = 0;
    loop {
        let rest = &text[at..];
        let run: usize = rest
            .chars()
            .take_while(|&c| is_space(c) || ">`\"'*_~|\\-\u{2022}".contains(c))
            .map(char::len_utf8)
            .sum();
        if run > 0 {
            at += run;
            continue;
        }
        if let Some(length) = mention_length(rest) {
            at += length;
            continue;
        }
        if let Some(after) = rest.strip_prefix("<at>")
            && let Some(end) = after.find("</at>")
        {
            at += "<at>".len() + end + "</at>".len();
            continue;
        }
        return at;
    }
}

/// `<@123>`, `<@!123>`, `<@&123>`, `<#chan>`: its length.
fn mention_length(text: &str) -> Option<usize> {
    let rest = text
        .strip_prefix("<@")
        .or_else(|| text.strip_prefix("<#"))?;
    let rest = rest
        .strip_prefix('!')
        .or_else(|| rest.strip_prefix('&'))
        .unwrap_or(rest);
    let word: usize = rest
        .chars()
        .take_while(|&c| c.is_alphanumeric() || c == '_')
        .map(char::len_utf8)
        .sum();
    (word > 0 && rest[word..].starts_with('>')).then(|| text.len() - rest.len() + word + 1)
}

/// `/auth@BotName` as `/auth`: Telegram's spelling of a command addressed
/// to one bot of a group.
fn without_bot_suffix(head: &str) -> &str {
    match head.find('@') {
        Some(at) if at > 1 && at + 1 < head.len() => &head[..at],
        _ => head,
    }
}

/// `normalise_message`: HTML references decoded (Slack sends `&gt;`),
/// compatibility forms folded (a fullwidth slash, a no-break space), and
/// invisible format characters dropped (a zero-width space).
fn normalise(text: &str) -> String {
    let unescaped = unescape(text);
    ComposingNormalizerBorrowed::new_nfkc()
        .normalize(&unescaped)
        .chars()
        .filter(|&c| !is_format(c))
        .collect()
}

/// Unicode general category Cf, as Python 3.12's `unicodedata` (Unicode
/// 15.0) has it.
fn is_format(c: char) -> bool {
    matches!(
        c,
        '\u{ad}'
            | '\u{600}'..='\u{605}'
            | '\u{61c}'
            | '\u{6dd}'
            | '\u{70f}'
            | '\u{890}'..='\u{891}'
            | '\u{8e2}'
            | '\u{180e}'
            | '\u{200b}'..='\u{200f}'
            | '\u{202a}'..='\u{202e}'
            | '\u{2060}'..='\u{2064}'
            | '\u{2066}'..='\u{206f}'
            | '\u{feff}'
            | '\u{fff9}'..='\u{fffb}'
            | '\u{110bd}'
            | '\u{110cd}'
            | '\u{13430}'..='\u{1343f}'
            | '\u{1bca0}'..='\u{1bca3}'
            | '\u{1d173}'..='\u{1d17a}'
            | '\u{e0001}'
            | '\u{e0020}'..='\u{e007f}'
    )
}

/// Python's `html.unescape`: numeric references (with HTML's replacements
/// and dropped code points) and named references, a name without its `;`
/// read as the longest known name it starts with.
fn unescape(text: &str) -> Cow<'_, str> {
    if !text.contains('&') {
        return Cow::Borrowed(text);
    }
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(at) = rest.find('&') {
        out.push_str(&rest[..at]);
        let after = &rest[at + 1..];
        match reference(after) {
            Some((length, replacement)) => {
                out.push_str(&replacement);
                rest = &after[length..];
            }
            None => {
                out.push('&');
                rest = after;
            }
        }
    }
    out.push_str(rest);
    Cow::Owned(out)
}

/// The reference at the start of `text` (just after `&`): how many bytes it
/// takes and what it stands for. `None` where Python's pattern does not
/// match, so the `&` stays.
fn reference(text: &str) -> Option<(usize, String)> {
    if let Some(number) = text.strip_prefix('#') {
        let (digits, radix, skip) = match number.strip_prefix(['x', 'X']) {
            Some(hex) => (hex, 16, 2),
            None => (number, 10, 1),
        };
        let length = digits
            .find(|c: char| !c.is_digit(radix))
            .unwrap_or(digits.len());
        if length == 0 {
            return None;
        }
        let semicolon = usize::from(digits[length..].starts_with(';'));
        let value = u32::from_str_radix(&digits[..length], radix).unwrap_or(u32::MAX);
        return Some((skip + length + semicolon, numeric(value)));
    }
    let length: usize = text
        .chars()
        .take_while(|c| !matches!(c, '\t' | '\n' | '\u{c}' | ' ' | '<' | '&' | '#' | ';'))
        // Python's pattern reads 32 at most. The rest of the text is kept
        // as it is either way, so this only bounds the search below.
        .take(32)
        .map(char::len_utf8)
        .sum();
    if length == 0 {
        return None;
    }
    let semicolon = usize::from(text[length..].starts_with(';'));
    let whole = &text[..length + semicolon];
    if let Some(value) = named(whole) {
        return Some((whole.len(), value.to_owned()));
    }
    // The longest known name the text starts with, then the rest as it is.
    let mut ends: Vec<usize> = whole
        .char_indices()
        .map(|(index, _)| index)
        .skip(2)
        .collect();
    ends.reverse();
    for end in ends {
        if let Some(value) = named(&whole[..end]) {
            return Some((whole.len(), format!("{value}{}", &whole[end..])));
        }
    }
    Some((whole.len(), format!("&{whole}")))
}

fn named(name: &str) -> Option<&'static str> {
    NAMED
        .binary_search_by(|(entry, _)| (*entry).cmp(name))
        .ok()
        .map(|index| NAMED[index].1)
}

fn numeric(value: u32) -> String {
    if let Some((_, replacement)) = NUMERIC_REPLACED.iter().find(|(code, _)| *code == value) {
        return replacement.to_string();
    }
    let Some(c) = char::from_u32(value) else {
        // A surrogate, or past the last code point.
        return '\u{fffd}'.to_string();
    };
    let dropped = matches!(value, 0x1..=0x8 | 0xb | 0xe..=0x1f | 0x7f..=0x9f | 0xfdd0..=0xfdef)
        || value & 0xfffe == 0xfffe;
    if dropped {
        String::new()
    } else {
        c.to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn references_decode_as_python_decodes_them() {
        for (text, expected) in [
            ("&sol;auth", "/auth"),
            ("&#47;auth", "/auth"),
            ("&#x2F;auth", "/auth"),
            ("&#X2f", "/"),
            ("&amp;&amp", "&&"),
            ("&ampx", "&x"),
            ("&notin;", "\u{2209}"),
            ("&notit;", "\u{ac}it;"),
            ("&nosuch;", "&nosuch;"),
            ("&#0;", "\u{fffd}"),
            ("&#x80;", "\u{20ac}"),
            ("&#1;x", "x"),
            ("&#xd800;", "\u{fffd}"),
            ("&#99999999999;", "\u{fffd}"),
            ("&#xfffe;", ""),
            ("&# x", "&# x"),
            ("& x", "& x"),
            ("a&", "a&"),
            ("&#38;#47;", "&#47;"),
        ] {
            assert_eq!(unescape(text), expected, "{text}");
        }
    }

    #[test]
    fn a_long_name_keeps_its_text_and_a_known_start_is_decoded() {
        let long = format!("&{};", "a".repeat(40));
        assert_eq!(unescape(&long), long);
        let after_amp = format!("&amp{};", "x".repeat(40));
        assert_eq!(unescape(&after_amp), format!("&{};", "x".repeat(40)));
    }

    #[test]
    fn lines_split_where_python_splits_them() {
        assert_eq!(
            lines("a\nb\r\nc\rd\u{2028}e\u{85}f\u{c}g"),
            ["a", "b", "c", "d", "e", "f", "g"]
        );
        assert_eq!(lines("a\n"), ["a"]);
        assert_eq!(lines("\n\na"), ["", "", "a"]);
        assert_eq!(lines(""), Vec::<&str>::new());
    }

    #[test]
    fn the_lead_takes_markdown_and_mentions_but_not_words() {
        assert_eq!(lead_length("> `* /auth"), 5);
        assert_eq!(lead_length("<@123> <#general> /x"), 18);
        assert_eq!(lead_length("<@!12>/x"), 6);
        assert_eq!(lead_length("<at>Some Bot</at> /x"), 18);
        assert_eq!(lead_length("<@>/x"), 0);
        assert_eq!(lead_length("<at>open /x"), 0);
        assert_eq!(lead_length("word"), 0);
    }

    #[test]
    fn candidates_walk_mentions_wrappers_and_lines() {
        let found = candidates("hi\n/quick @work !auth@Bot set `K` v\n/ /x y");
        let heads: Vec<&str> = found.iter().map(|(head, _)| head.as_str()).collect();
        assert_eq!(heads, ["/quick", "/auth", "/x"]);
        assert_eq!(found[1].1, "set `K` v");
        assert!(candidates("/").is_empty());
        assert!(candidates("/@bot").iter().all(|(head, _)| head == "/@bot"));
    }
}
