//! `@path` completion: which token is under the caret, and the menu state
//! once the caller has supplied candidates for it.
//!
//! The flow: Tab on an `@path` token yields
//! [`Outcome::Complete`](super::Outcome::Complete) with the path typed so far;
//! the caller lists matching paths (the file system walk is its own) and
//! hands them to [`Composer::show_completions`](super::Composer::show_completions).
//! One candidate is accepted at once; several open a menu that Tab, Down,
//! Shift+Tab and Up move through, Enter accepts and Escape closes. Any other
//! key closes the menu and then does what it normally does.
//!
//! A path with white space is written quoted, `@"my file.pdf"`, as the
//! submit-time parser reads it (D120): a token typed with a quote is
//! completed inside it, and a candidate with white space gets one. A file
//! closes its quote; a directory leaves it open, so the next Tab goes on
//! inside it.

use std::ops::Range;

use super::paste::MARK;

/// What Tab asks the caller to complete: the path typed so far after `@`
/// (inside the quote of a quoted token), up to the caret.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CompletionRequest {
    pub prefix: String,
}

/// The `@path` token under the caret.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Target {
    /// The path part of the token (after the `@`, its quotes included)
    /// through the end of the token, which is what an accepted candidate
    /// replaces.
    pub range: Range<usize>,
    /// The path before the caret, without its opening quote.
    pub prefix: String,
    /// The token was typed with an opening quote.
    pub quoted: bool,
}

/// Finds the `@path` token whose text runs up to the caret.
///
/// A token is a run of non-white space starting with `@`, or `@"` up to
/// its closing quote on the same line (or the caret, while it is open), as
/// the submit-time attachment parser reads it. Two cases are excluded, as
/// in the Python client: a message that is a slash command, and the
/// message's first unquoted token with text after it, because a leading
/// `@` then names a thread to send the message to. A line that is so far
/// one token completes, since a lone `@path` is a file (D123), and so does
/// a quoted one, which names no thread (D120). `text` is the buffer's own,
/// so a token that runs into a large paste is not one: the paste is a unit
/// whose text is never edited in place.
pub(crate) fn target(text: &str, caret: usize) -> Option<Target> {
    let lead = text.len() - text.trim_start().len();
    if text[lead..].starts_with('/') {
        return None;
    }
    let found = quoted(text, caret).or_else(|| plain(text, caret))?;
    let mention = found.range.start - 1 == lead
        && !found.quoted
        && !text[found.range.end..].trim().is_empty();
    let into_paste = text[found.range.clone()].contains(MARK);
    (!mention && !into_paste).then_some(found)
}

/// A quoted token the caret is inside of, or just after.
fn quoted(text: &str, caret: usize) -> Option<Target> {
    let line = text[..caret].rfind('\n').map_or(0, |at| at + 1);
    let line_end = text[caret..].find('\n').map_or(text.len(), |at| caret + at);
    let mut found = None;
    for (at, _) in text[line..caret].match_indices("@\"") {
        let start = line + at;
        if text[..start]
            .chars()
            .next_back()
            .is_some_and(|c| !c.is_whitespace())
        {
            continue;
        }
        let inner = start + 2;
        let close = text[inner..line_end].find('"').map(|at| inner + at);
        if close.is_some_and(|close| close + 1 < caret) {
            continue;
        }
        let end = close.map_or(caret, |close| close + 1);
        found = Some(Target {
            range: start + 1..end,
            prefix: text[inner..close.unwrap_or(caret).min(caret)].to_owned(),
            quoted: true,
        });
    }
    found
}

/// An unquoted token: the white-space-free run before the caret.
fn plain(text: &str, caret: usize) -> Option<Target> {
    let start = text[..caret].rfind(char::is_whitespace).map_or(0, |i| {
        i + text[i..].chars().next().map_or(1, char::len_utf8)
    });
    if !text[start..caret].starts_with('@') {
        return None;
    }
    let end = text[caret..]
        .find(char::is_whitespace)
        .map_or(text.len(), |i| caret + i);
    Some(Target {
        range: start + 1..end,
        prefix: text[start + 1..caret].to_owned(),
        quoted: false,
    })
}

/// A listed path as the token's text after `@`: as it is, or quoted when
/// it holds white space or the token was typed quoted. A directory (ending
/// in a separator) leaves its quote open. `None`: it cannot be written as a
/// token (a line break, or a quote inside a quoted path).
pub(crate) fn written(path: &str, quoted: bool) -> Option<String> {
    if path.is_empty() || path.contains(['\n', '\r']) {
        return None;
    }
    if !quoted && !path.contains(char::is_whitespace) {
        return Some(path.to_owned());
    }
    if path.contains('"') {
        return None;
    }
    let directory = path.ends_with(['/', std::path::MAIN_SEPARATOR]);
    Some(if directory {
        format!("\"{path}")
    } else {
        format!("\"{path}\"")
    })
}

/// An open completion menu. The caller draws it as a panel from
/// [`Self::candidates`] and [`Self::selected`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CompletionMenu {
    candidates: Vec<String>,
    selected: usize,
    /// The byte range of the buffer the accepted candidate replaces.
    pub(crate) range: Range<usize>,
}

impl CompletionMenu {
    /// Opens a menu over at least two candidates, the first selected.
    pub(crate) fn new(candidates: Vec<String>, range: Range<usize>) -> Self {
        Self {
            candidates,
            selected: 0,
            range,
        }
    }

    #[must_use]
    pub fn candidates(&self) -> &[String] {
        &self.candidates
    }

    /// The index of the highlighted candidate.
    #[must_use]
    pub const fn selected(&self) -> usize {
        self.selected
    }

    pub(crate) fn next(&mut self) {
        self.selected = (self.selected + 1) % self.candidates.len();
    }

    pub(crate) fn prev(&mut self) {
        self.selected = (self.selected + self.candidates.len() - 1) % self.candidates.len();
    }

    pub(crate) fn chosen(&self) -> &str {
        &self.candidates[self.selected]
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_token_before_the_caret_is_found_with_its_whole_extent() {
        let text = "read @src/ma.rs please";
        let caret = "read @src/ma".len();
        assert_eq!(
            target(text, caret),
            Some(Target {
                range: 6..15,
                prefix: "src/ma".into(),
                quoted: false,
            })
        );
        assert_eq!(&text[6..15], "src/ma.rs");
    }

    #[test]
    fn a_bare_at_sign_asks_for_everything() {
        assert_eq!(
            target("look @", 6),
            Some(Target {
                range: 6..6,
                prefix: String::new(),
                quoted: false,
            })
        );
    }

    #[test]
    fn a_leading_mention_a_command_and_plain_words_are_not_paths() {
        assert_eq!(target("@thread hi", 7), None, "leading @ is a mention");
        assert_eq!(target("  @thread hi", 9), None, "even after spaces");
        assert_eq!(target("@thr hi", 2), None, "the caret inside it");
        assert_eq!(
            target("/attach @file", 13),
            None,
            "slash commands are excluded"
        );
        assert_eq!(target("say hello", 9), None);
        assert_eq!(
            target("mail a@b", 8),
            None,
            "@ inside a word is not a token"
        );
        assert!(
            target("hi\n@file", 8).is_some(),
            "a token after a line feed counts"
        );
    }

    #[test]
    fn a_quoted_token_is_completed_inside_its_quote() {
        // Open: from the quote to the caret.
        let text = r#"see @"my fi"#;
        assert_eq!(
            target(text, text.len()),
            Some(Target {
                range: 5..text.len(),
                prefix: "my fi".into(),
                quoted: true,
            })
        );
        // Closed, the caret inside or just after it: through the quote.
        let text = r#"see @"my file.pdf" now"#;
        let close = text.find(" now").expect("the closing quote");
        for caret in [9, close] {
            let found = target(text, caret).expect("a target");
            assert_eq!((found.range, found.quoted), (5..close, true), "{caret}");
            assert_eq!(found.prefix, &text[6..caret.min(close - 1)], "{caret}");
        }
        // Past it, the plain rule finds nothing.
        assert_eq!(target(text, text.len()), None);
    }

    #[test]
    fn a_line_that_is_so_far_one_token_completes_it() {
        // D123: a lone `@path` is a file, so it is completed.
        for (text, prefix, quoted) in [
            ("@no", "no", false),
            ("  @su", "su", false),
            ("@su  ", "su", false),
            (r#"@"my no"#, "my no", true),
            // A quoted token names no thread (D120), text after it or not.
            (r#"@"my no" hi"#, "my no", true),
        ] {
            let caret = text.find(prefix).expect("the prefix") + prefix.len();
            let found = target(text, caret).expect("a target");
            assert_eq!(
                (found.prefix.as_str(), found.quoted),
                (prefix, quoted),
                "{text:?}"
            );
        }
    }

    #[test]
    fn a_path_is_written_quoted_when_it_must_be_and_a_directory_stays_open() {
        assert_eq!(
            written("src/main.rs", false).as_deref(),
            Some("src/main.rs")
        );
        assert_eq!(written("src/", false).as_deref(), Some("src/"));
        assert_eq!(
            written("my file.pdf", false).as_deref(),
            Some(r#""my file.pdf""#)
        );
        assert_eq!(written("my dir/", false).as_deref(), Some(r#""my dir/"#));
        assert_eq!(written("plain.md", true).as_deref(), Some(r#""plain.md""#));
        assert_eq!(written(r#"a"b.md"#, false).as_deref(), Some(r#"a"b.md"#));
        assert_eq!(
            written(r#"a "b.md"#, false),
            None,
            "no quote inside a quote"
        );
        assert_eq!(written("a\nb", false), None);
        assert_eq!(written("", false), None);
    }

    #[test]
    fn the_menu_wraps_both_ways() {
        let mut menu = CompletionMenu::new(vec!["a".into(), "b".into(), "c".into()], 0..0);
        menu.prev();
        assert_eq!(menu.chosen(), "c");
        menu.next();
        menu.next();
        assert_eq!((menu.selected(), menu.chosen()), (1, "b"));
    }
}
