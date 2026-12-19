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

use std::ops::Range;

/// What Tab asks the caller to complete: the path typed so far after `@`,
/// up to the caret.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CompletionRequest {
    pub prefix: String,
}

/// The `@path` token under the caret.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Target {
    /// The path part of the token (after the `@`) through the end of the
    /// token, which is what an accepted candidate replaces.
    pub range: Range<usize>,
    /// The path part before the caret.
    pub prefix: String,
}

/// Finds the `@path` token whose text runs up to the caret.
///
/// A token is a run of non-whitespace starting with `@`, as the submit-time
/// attachment parser reads it. Two cases are excluded, both as in the Python
/// client: a message that is a slash command, and the message's first token,
/// because a leading `@` names a thread to send the message to rather than
/// a file.
pub(crate) fn target(text: &str, caret: usize) -> Option<Target> {
    let lead = text.len() - text.trim_start().len();
    if text[lead..].starts_with('/') {
        return None;
    }
    let start = text[..caret].rfind(char::is_whitespace).map_or(0, |i| {
        i + text[i..].chars().next().map_or(1, char::len_utf8)
    });
    if !text[start..caret].starts_with('@') || start == lead {
        return None;
    }
    let end = text[caret..]
        .find(char::is_whitespace)
        .map_or(text.len(), |i| caret + i);
    Some(Target {
        range: start + 1..end,
        prefix: text[start + 1..caret].to_owned(),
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
                prefix: "src/ma".into()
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
                prefix: String::new()
            })
        );
    }

    #[test]
    fn a_leading_mention_a_command_and_plain_words_are_not_paths() {
        assert_eq!(target("@thread hi", 7), None, "leading @ is a mention");
        assert_eq!(target("  @thread hi", 9), None, "even after spaces");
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
    fn the_menu_wraps_both_ways() {
        let mut menu = CompletionMenu::new(vec!["a".into(), "b".into(), "c".into()], 0..0);
        menu.prev();
        assert_eq!(menu.chosen(), "c");
        menu.next();
        menu.next();
        assert_eq!((menu.selected(), menu.chosen()), (1, "b"));
    }
}
