//! Prompt history: the entries, walking them with Up and Down, the ghost
//! suggestion, and reverse incremental search (Ctrl+R).
//!
//! The history file is the caller's: it loads the lines, hands them to
//! [`History::new`], and appends a line to the file when
//! [`Composer::finish_submit`](super::Composer::finish_submit) reports that
//! it was recorded. Whether a line may be recorded at all (the secret rule)
//! is also the caller's decision.

use std::collections::BTreeMap;
use std::mem;

use super::buffer::{self, Buffer};
use super::clean;

/// Submitted prompts, oldest first.
#[derive(Clone, Debug, Default)]
pub struct History {
    entries: Vec<String>,
}

impl History {
    /// Builds the history from lines loaded by the caller, oldest first.
    ///
    /// Each line goes through the same cleaning as a paste (a history file
    /// may have been written by another tool), blank lines are dropped and
    /// adjacent duplicates are kept once.
    pub fn new<I>(lines: I) -> Self
    where
        I: IntoIterator,
        I::Item: AsRef<str>,
    {
        let mut history = Self::default();
        for line in lines {
            history.push(clean(line.as_ref()));
        }
        history
    }

    /// Appends a submitted line unless it is blank or repeats the newest
    /// entry. Returns whether it was appended, which is when the caller
    /// should append it to the history file too.
    pub(crate) fn push(&mut self, line: String) -> bool {
        if line.trim().is_empty() || self.entries.last() == Some(&line) {
            return false;
        }
        self.entries.push(line);
        true
    }

    pub(crate) fn contains(&self, line: &str) -> bool {
        self.entries.iter().any(|entry| entry == line)
    }

    /// The ghost suggestion for a draft: the rest of the newest entry that
    /// starts with it, up to that entry's first line feed or tab.
    ///
    /// Only for a single-line draft that is not blank. An entry the draft
    /// already equals, or that continues it only on a later line, is passed
    /// over for an older one, so the suggestion is never empty. The cut must
    /// fall on a grapheme boundary: `e` does not suggest the accent of `é`.
    pub(crate) fn suggest(&self, draft: &str) -> Option<&str> {
        if draft.trim().is_empty() || draft.contains('\n') {
            return None;
        }
        self.entries.iter().rev().find_map(|entry| {
            let rest = entry.strip_prefix(draft)?;
            let rest = &rest[..rest.find(['\n', '\t']).unwrap_or(rest.len())];
            (!rest.is_empty() && buffer::is_boundary(entry, draft.len())).then_some(rest)
        })
    }

    /// Shows the next older entry. Returns false when there is none.
    ///
    /// The first step of a walk keeps the draft aside; stepping off an entry
    /// the user edited keeps the edit, so an accidental Up loses nothing.
    pub(crate) fn older(&self, walk: &mut Option<Walk>, buffer: &mut Buffer) -> bool {
        let target = match walk {
            Some(walk) => walk.pos.checked_sub(1),
            None => self.entries.len().checked_sub(1),
        };
        let Some(target) = target else {
            return false;
        };
        self.show(walk, buffer, target, true);
        true
    }

    /// Shows the next newer entry, or the draft after the newest. Returns
    /// false when no walk is in progress.
    pub(crate) fn newer(&self, walk: &mut Option<Walk>, buffer: &mut Buffer) -> bool {
        let Some(pos) = walk.as_ref().map(|walk| walk.pos) else {
            return false;
        };
        if pos + 1 < self.entries.len() {
            self.show(walk, buffer, pos + 1, false);
        } else if let Some(done) = walk.take() {
            *buffer = done.draft;
        }
        true
    }

    /// Shows the oldest entry, unless it is shown already.
    pub(crate) fn oldest(&self, walk: &mut Option<Walk>, buffer: &mut Buffer) {
        let shown = walk.as_ref().is_some_and(|walk| walk.pos == 0);
        if !shown && !self.entries.is_empty() {
            self.show(walk, buffer, 0, true);
        }
    }

    /// Whether `shown` is the entry `walk` is at, as it was recorded.
    pub(crate) fn is_entry(&self, walk: &Walk, shown: &Buffer) -> bool {
        self.entries[walk.pos] == shown.full()
    }

    /// Puts entry `target` in the buffer. The caret goes to the end of the
    /// text when walking older and to the end of the first line when walking
    /// newer (prompt_toolkit's choice), so continuing in the same direction
    /// first crosses the rows of a multi-line entry.
    fn show(&self, walk: &mut Option<Walk>, buffer: &mut Buffer, target: usize, older: bool) {
        let entry = &self.entries[target];
        let edited = walk.as_mut().and_then(|walk| walk.edited.remove(&target));
        let next = edited.unwrap_or_else(|| {
            let mut fresh = Buffer::from_text(entry.as_str());
            if !older {
                fresh.set_caret(buffer::line_end(entry, 0));
            }
            fresh
        });
        let previous = mem::replace(buffer, next);
        match walk {
            Some(walk) => {
                if previous.text() != self.entries[walk.pos] {
                    walk.edited.insert(walk.pos, previous);
                }
                walk.pos = target;
            }
            None => {
                *walk = Some(Walk {
                    pos: target,
                    draft: previous,
                    edited: BTreeMap::new(),
                });
            }
        }
    }

    /// The newest entry at or below `from` (and, when `skip` is given, with
    /// different text) that contains `query`, with the byte offset of the
    /// last occurrence.
    fn find_older(&self, query: &str, from: usize, skip: Option<&str>) -> Option<(usize, usize)> {
        let below = self.entries.get(..=from)?;
        below.iter().enumerate().rev().find_map(|(i, entry)| {
            (Some(entry.as_str()) != skip)
                .then(|| entry.rfind(query))
                .flatten()
                .map(|at| (i, at))
        })
    }

    fn find_newer(&self, query: &str, from: usize, skip: Option<&str>) -> Option<(usize, usize)> {
        let above = self.entries.get(from..)?;
        above.iter().enumerate().find_map(|(i, entry)| {
            (Some(entry.as_str()) != skip)
                .then(|| entry.rfind(query))
                .flatten()
                .map(|at| (from + i, at))
        })
    }
}

/// A walk through history in progress.
#[derive(Clone, Debug)]
pub(crate) struct Walk {
    /// The entry shown.
    pos: usize,
    /// The buffer as it was before the walk began, restored after the newest.
    draft: Buffer,
    /// Entries edited during this walk, as the user left them.
    edited: BTreeMap<usize, Buffer>,
}

impl Walk {
    /// The draft it set aside.
    pub(crate) const fn draft(&self) -> &Buffer {
        &self.draft
    }

    /// Ends the walk, giving back the draft it set aside.
    pub(crate) fn into_draft(self) -> Buffer {
        self.draft
    }
}

/// What the caller shows while a reverse search runs, in place of the
/// prompt glyph: the query, and whether it currently matches nothing.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SearchStatus<'a> {
    pub query: &'a str,
    pub failing: bool,
}

/// A reverse incremental search in progress (Ctrl+R).
///
/// While it runs, the buffer shows the matched entry with the caret at the
/// match. Accepting turns that into one undoable replacement of the buffer
/// the search started from; cancelling restores that buffer untouched.
#[derive(Clone, Debug)]
pub(crate) struct Search {
    query: String,
    /// The entry shown.
    hit: Option<usize>,
    failing: bool,
    /// The buffer as it was when the search began.
    saved: Buffer,
}

impl Search {
    pub(crate) fn start(buffer: &Buffer) -> Self {
        Self {
            query: String::new(),
            hit: None,
            failing: false,
            saved: buffer.clone(),
        }
    }

    /// The buffer the search started from.
    pub(crate) const fn saved(&self) -> &Buffer {
        &self.saved
    }

    pub(crate) fn status(&self) -> SearchStatus<'_> {
        SearchStatus {
            query: &self.query,
            failing: self.failing,
        }
    }

    /// Extends the query (a typed character, or a paste's text). The entry
    /// already shown is checked first, so a match that still holds stays put.
    pub(crate) fn push(&mut self, text: &str, history: &History, buffer: &mut Buffer) {
        if text.is_empty() {
            return;
        }
        self.query.push_str(text);
        let from = self
            .hit
            .unwrap_or_else(|| history.entries.len().saturating_sub(1));
        let found = history.find_older(&self.query, from, None);
        self.show(found, history, buffer);
    }

    /// Shortens the query and searches again from the newest entry.
    pub(crate) fn pop(&mut self, history: &History, buffer: &mut Buffer) {
        self.query.pop();
        if self.query.is_empty() {
            self.hit = None;
            self.failing = false;
            *buffer = self.saved.clone();
            return;
        }
        let newest = history.entries.len().saturating_sub(1);
        let found = history.find_older(&self.query, newest, None);
        self.show(found, history, buffer);
    }

    /// The next older match, skipping entries with the same text as the one
    /// shown so that every press visibly moves.
    pub(crate) fn older(&mut self, history: &History, buffer: &mut Buffer) {
        if self.query.is_empty() {
            return;
        }
        let Some(hit) = self.hit else {
            return self.fail();
        };
        // Skipping the shown entry's text also skips the shown entry.
        let found = history.find_older(&self.query, hit, Some(&history.entries[hit]));
        self.show(found, history, buffer);
    }

    /// The next newer match (Ctrl+S), for when Ctrl+R went one too far.
    pub(crate) fn newer(&mut self, history: &History, buffer: &mut Buffer) {
        let Some(hit) = self.hit else {
            return;
        };
        let found = history.find_newer(&self.query, hit, Some(&history.entries[hit]));
        self.show(found, history, buffer);
    }

    fn show(&mut self, found: Option<(usize, usize)>, history: &History, buffer: &mut Buffer) {
        let Some((index, at)) = found else {
            return self.fail();
        };
        self.hit = Some(index);
        self.failing = false;
        *buffer = Buffer::from_text(history.entries[index].as_str());
        buffer.set_caret(at);
    }

    /// No match: keep showing the last one, as readline does.
    fn fail(&mut self) {
        self.failing = true;
    }

    /// Ends the search keeping the match: the starting buffer comes back and
    /// the match replaces its text as one undo step, caret at the match.
    pub(crate) fn accept(self, buffer: &mut Buffer) {
        let shown = mem::replace(buffer, self.saved);
        if self.hit.is_some() {
            buffer.replace_all(shown.text(), shown.caret());
        }
    }

    /// Ends the search and restores the starting buffer exactly.
    pub(crate) fn cancel(self, buffer: &mut Buffer) {
        *buffer = self.saved;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn history(lines: &[&str]) -> History {
        History::new(lines)
    }

    #[test]
    fn loading_cleans_lines_and_drops_blanks_and_adjacent_repeats() {
        let h = history(&["a", "a", "", "  ", "b\r\nc", "x\u{1b}[31my", "a"]);
        assert_eq!(h.entries, ["a", "b\nc", "xy", "a"]);
    }

    #[test]
    fn push_reports_whether_the_line_was_recorded() {
        let mut h = history(&["one"]);
        assert!(!h.push("one".into()), "repeats the newest");
        assert!(!h.push(" \n ".into()), "blank");
        assert!(h.push("two".into()));
        assert!(h.push("one".into()), "only adjacent repeats are dropped");
        assert_eq!(h.entries, ["one", "two", "one"]);
    }

    #[test]
    fn suggestion_is_the_rest_of_the_newest_entry_with_the_prefix() {
        let h = history(&["git status", "git push", "git push", "gi"]);
        assert_eq!(h.suggest("git"), Some(" push"));
        assert_eq!(h.suggest("git s"), Some("tatus"));
        assert_eq!(
            h.suggest("gi"),
            Some("t push"),
            "an entry equal to the draft is skipped"
        );
        assert_eq!(h.suggest("x"), None);
        assert_eq!(h.suggest("  "), None, "blank drafts get nothing");
        assert_eq!(h.suggest("git\n"), None, "multi-line drafts get nothing");
    }

    #[test]
    fn suggestion_stops_at_a_line_feed_or_tab_and_respects_clusters() {
        let h = history(&["ask\tmore", "plan\nsecond line", "e\u{301}cole"]);
        assert_eq!(h.suggest("as"), Some("k"));
        assert_eq!(h.suggest("pl"), Some("an"));
        assert_eq!(h.suggest("plan"), None, "the rest is on a later line");
        assert_eq!(h.suggest("e"), None, "would split e from its accent");
        assert_eq!(h.suggest("e\u{301}"), Some("cole"));
    }

    #[test]
    fn walking_restores_the_draft_and_keeps_edits_to_entries() {
        let h = history(&["first", "second"]);
        let mut walk = None;
        let mut buffer = Buffer::from_text("draft");
        buffer.set_caret(2);

        assert!(h.older(&mut walk, &mut buffer));
        assert_eq!((buffer.text(), buffer.caret()), ("second", 6));
        buffer.type_char('!');
        assert!(h.older(&mut walk, &mut buffer));
        assert_eq!(buffer.text(), "first");
        assert!(!h.older(&mut walk, &mut buffer), "nothing older");

        assert!(h.newer(&mut walk, &mut buffer));
        assert_eq!(buffer.text(), "second!", "the edit survived");
        assert!(h.newer(&mut walk, &mut buffer));
        assert_eq!((buffer.text(), buffer.caret()), ("draft", 2));
        assert!(walk.is_none());
        assert!(!h.newer(&mut walk, &mut buffer));
    }

    #[test]
    fn walking_newer_puts_the_caret_at_the_end_of_the_first_line() {
        let h = history(&["a\nlong", "b"]);
        let mut walk = None;
        let mut buffer = Buffer::new();
        h.older(&mut walk, &mut buffer);
        h.older(&mut walk, &mut buffer);
        assert_eq!(buffer.caret(), 6, "older: end of text");
        h.newer(&mut walk, &mut buffer);
        h.older(&mut walk, &mut buffer);
        assert_eq!(buffer.caret(), 6);

        let h = history(&["x", "top\nbottom", "y"]);
        let mut walk = None;
        let mut buffer = Buffer::new();
        h.older(&mut walk, &mut buffer);
        h.older(&mut walk, &mut buffer);
        h.older(&mut walk, &mut buffer);
        h.newer(&mut walk, &mut buffer);
        assert_eq!((buffer.text(), buffer.caret()), ("top\nbottom", 3));
    }

    #[test]
    fn search_finds_older_matches_skipping_repeats_and_fails_in_place() {
        let h = history(&["cargo build", "ls", "cargo test", "cargo test", "echo"]);
        let mut buffer = Buffer::from_text("draft");
        let mut search = Search::start(&buffer);
        for c in "cargo".chars() {
            search.push(&c.to_string(), &h, &mut buffer);
        }
        assert_eq!((buffer.text(), buffer.caret()), ("cargo test", 0));
        search.older(&h, &mut buffer);
        assert_eq!(buffer.text(), "cargo build", "the repeat is skipped");
        search.older(&h, &mut buffer);
        assert!(search.status().failing);
        assert_eq!(
            buffer.text(),
            "cargo build",
            "a failed search keeps the match"
        );
        search.newer(&h, &mut buffer);
        assert_eq!(buffer.text(), "cargo test");
        assert!(!search.status().failing);
    }

    #[test]
    fn extending_the_query_keeps_a_match_that_still_holds() {
        let h = history(&["abc", "abx"]);
        let mut buffer = Buffer::new();
        let mut search = Search::start(&buffer);
        search.push("a", &h, &mut buffer);
        assert_eq!(buffer.text(), "abx");
        search.push("b", &h, &mut buffer);
        assert_eq!(buffer.text(), "abx");
        search.push("c", &h, &mut buffer);
        assert_eq!(buffer.text(), "abc");
        search.pop(&h, &mut buffer);
        assert_eq!(
            buffer.text(),
            "abx",
            "a shorter query searches from the newest"
        );
        search.pop(&h, &mut buffer);
        search.pop(&h, &mut buffer);
        assert_eq!(
            buffer.text(),
            "",
            "an empty query shows the starting buffer"
        );
        assert_eq!(
            search.status(),
            SearchStatus {
                query: "",
                failing: false
            }
        );
    }

    #[test]
    fn accepting_a_search_is_one_undo_step_and_cancelling_restores() {
        let h = history(&["hello world"]);
        let mut buffer = Buffer::from_text("draft");
        let mut search = Search::start(&buffer);
        search.push("w", &h, &mut buffer);
        search.accept(&mut buffer);
        assert_eq!((buffer.text(), buffer.caret()), ("hello world", 6));
        assert!(buffer.undo());
        assert_eq!(buffer.text(), "draft");

        let mut buffer = Buffer::from_text("draft");
        let mut search = Search::start(&buffer);
        search.push("w", &h, &mut buffer);
        search.cancel(&mut buffer);
        assert_eq!((buffer.text(), buffer.caret()), ("draft", 5));
        assert!(!buffer.undo(), "cancel leaves no undo step");
    }

    #[test]
    fn a_search_in_an_empty_history_fails_without_touching_the_buffer() {
        let h = History::default();
        let mut buffer = Buffer::from_text("draft");
        let mut search = Search::start(&buffer);
        search.push("x", &h, &mut buffer);
        assert!(search.status().failing);
        assert_eq!(buffer.text(), "draft");
        search.older(&h, &mut buffer);
        search.accept(&mut buffer);
        assert_eq!(buffer.text(), "draft");
    }
}
