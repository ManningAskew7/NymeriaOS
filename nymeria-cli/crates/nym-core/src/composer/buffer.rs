//! The edit buffer: UTF-8 text, a caret, grapheme-aware motions and grouped
//! undo, plus the kill ring that outlives any one buffer.
//!
//! Invariants, held by every public method:
//! - the caret is on a grapheme cluster boundary, so no motion or deletion
//!   ever splits a cluster (a combining accent from its letter, a ZWJ family
//!   emoji into its members);
//! - every change is recorded in exactly one undo group, and undoing every
//!   group restores the text the buffer was created with;
//! - every large paste in the text is one [`MARK`] character, with its
//!   [`Paste`] at the same place in `pastes`; an edit, undo or redo moves
//!   the two together.
//!
//! The buffer does not sanitize. The composer filters what reaches it
//! (typed characters, pastes, history entries) so that it never holds a
//! control character other than line feed and tab, nor a [`MARK`] that is
//! not a paste.

use std::collections::VecDeque;
use std::ops::Range;

use unicode_segmentation::{GraphemeCursor, UnicodeSegmentation};

use super::keymap::WordCase;
use super::paste::{self, MARK, Paste, Views};

/// Text with a caret and an undo history.
#[derive(Clone, Debug, Default)]
pub(crate) struct Buffer {
    /// The buffer's own text: a large paste is one [`MARK`] in it.
    text: String,
    caret: usize,
    undo: Vec<Group>,
    redo: Vec<Group>,
    /// What the newest undo group may still absorb. Cleared by every motion,
    /// undo and redo, so an edit after moving the caret starts a new group.
    open: Option<Merge>,
    /// The pastes behind the text's marks, in order.
    pastes: Vec<Paste>,
    /// The text in full and as drawn, while it holds a paste.
    views: Option<Views>,
}

/// What an edit took out of the buffer: its own text, and the pastes behind
/// that text's marks. Killed text is kept so, and a yank puts it back with
/// its pastes still whole.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct Cut {
    pub text: String,
    pub pastes: Vec<Paste>,
}

/// One user-visible step of undo: the edits it made, in order, and where
/// the caret was on either side of it.
#[derive(Clone, Debug)]
struct Group {
    edits: Vec<Edit>,
    caret_before: usize,
    caret_after: usize,
}

/// One replacement: at byte `at`, `removed` was replaced by `inserted`,
/// each with the pastes behind its marks.
#[derive(Clone, Debug)]
struct Edit {
    at: usize,
    removed: Cut,
    inserted: Cut,
}

/// Which run of edits the newest undo group belongs to.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Merge {
    /// Typed characters. `after_space` is true when the last one was
    /// whitespace: the next non-space then starts a new word and a new group,
    /// so undo removes one word (with the spaces after it) at a time.
    Typing {
        after_space: bool,
    },
    Backspace,
    DeleteForward,
    /// A yank, which a following yank-pop rewrites in place.
    Yank,
}

impl Buffer {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// A buffer holding `text` with the caret at its end and nothing to undo.
    #[must_use]
    pub fn from_text(text: impl Into<String>) -> Self {
        let text = text.into();
        Self {
            caret: text.len(),
            text,
            ..Self::default()
        }
    }

    /// The buffer's own text, each large paste one [`MARK`].
    #[must_use]
    pub fn text(&self) -> &str {
        &self.text
    }

    /// The text with every paste in full: what leaves the composer.
    #[must_use]
    pub fn full(&self) -> &str {
        self.views.as_ref().map_or(&self.text, |views| &views.full)
    }

    /// The text with every paste as its label: what is drawn.
    #[must_use]
    pub fn shown(&self) -> &str {
        self.views.as_ref().map_or(&self.text, |views| &views.shown)
    }

    /// The caret, as a byte offset into [`Self::text`].
    #[must_use]
    pub const fn caret(&self) -> usize {
        self.caret
    }

    /// The caret in [`Self::full`].
    #[must_use]
    pub fn full_caret(&self) -> usize {
        paste::outward(&self.text, &self.pastes, self.caret, true)
    }

    /// The caret in [`Self::shown`].
    #[must_use]
    pub fn shown_caret(&self) -> usize {
        paste::outward(&self.text, &self.pastes, self.caret, false)
    }

    /// The position of [`Self::text`] at `pos` of [`Self::shown`], on a
    /// cluster boundary: inside a label, the paste's start, or its end when
    /// `after`. A character that joins a paste into one cluster with it (a
    /// Prepend before, a combining mark after) is taken in the same
    /// direction, so a motion through a label always moves.
    #[must_use]
    pub fn own_at(&self, pos: usize, after: bool) -> usize {
        let pos = paste::inward(&self.text, &self.pastes, pos, after);
        if after || is_boundary(&self.text, pos) {
            ceil_boundary(&self.text, pos)
        } else {
            prev_boundary(&self.text, pos)
        }
    }

    /// Moves the caret, snapping a position inside a cluster to the cluster's
    /// end. Ends the open undo group.
    pub fn set_caret(&mut self, pos: usize) {
        self.caret = ceil_boundary(&self.text, pos);
        self.open = None;
    }

    // Motions.

    pub fn left(&mut self) {
        self.set_caret(prev_boundary(&self.text, self.caret));
    }

    pub fn right(&mut self) {
        self.set_caret(next_boundary(&self.text, self.caret));
    }

    pub fn word_left(&mut self) {
        self.set_caret(word_start_before(&self.text, self.caret, WordKind::Small));
    }

    pub fn word_right(&mut self) {
        self.set_caret(word_end_after(&self.text, self.caret));
    }

    pub fn line_start(&mut self) {
        self.set_caret(line_start(&self.text, self.caret));
    }

    pub fn line_end(&mut self) {
        self.set_caret(line_end(&self.text, self.caret));
    }

    // Edits.

    /// Inserts a typed character, merging runs of typing into one undo step
    /// per word.
    pub fn type_char(&mut self, c: char) {
        let after_space = c.is_whitespace();
        // A letter after whitespace starts a word, and with it a new group,
        // so undo takes back one word at a time.
        let joins = matches!(
            self.open,
            Some(Merge::Typing { after_space: prev }) if after_space || !prev
        );
        let at = self.caret;
        self.replace(
            at..at,
            c.encode_utf8(&mut [0; 4]),
            Vec::new(),
            if joins { self.open } else { None },
        );
        self.open = Some(Merge::Typing { after_space });
    }

    /// Inserts text at the caret as one undo step of its own.
    pub fn insert(&mut self, text: &str) {
        let at = self.caret;
        self.replace(at..at, text, Vec::new(), None);
    }

    /// Inserts a large paste at the caret, as one element and one undo step.
    pub(crate) fn insert_paste(&mut self, text: String) {
        let at = self.caret;
        let paste = Paste::new(text.into(), paste::next_number(&self.pastes));
        self.replace(at..at, MARK.encode_utf8(&mut [0; 4]), vec![paste], None);
    }

    /// Inserts yanked text as an undo step that a yank-pop may extend, its
    /// pastes numbered for this buffer. Returns the byte range it now
    /// occupies.
    pub(crate) fn insert_yank(&mut self, cut: &Cut) -> Range<usize> {
        let at = self.caret;
        let pastes = paste::numbered(&self.pastes, &cut.pastes);
        self.replace(at..at, &cut.text, pastes, None);
        self.open = Some(Merge::Yank);
        at..at + cut.text.len()
    }

    /// Replaces the text of the last yank, inside the same undo step, so one
    /// undo removes the yank however many times it was cycled. Does nothing
    /// unless the newest undo group is a yank that nothing has followed.
    pub(crate) fn replace_yank(&mut self, range: Range<usize>, cut: &Cut) -> Option<Range<usize>> {
        if self.open != Some(Merge::Yank) {
            return None;
        }
        let at = range.start;
        let pastes = paste::numbered(&self.pastes, &cut.pastes);
        self.replace(range, &cut.text, pastes, Some(Merge::Yank));
        Some(at..at + cut.text.len())
    }

    /// Deletes the grapheme before the caret. Consecutive backspaces are one
    /// undo step.
    pub fn backspace(&mut self) {
        let start = prev_boundary(&self.text, self.caret);
        if start < self.caret {
            self.replace(start..self.caret, "", Vec::new(), Some(Merge::Backspace));
        }
    }

    /// Deletes the grapheme after the caret. Consecutive deletes are one undo
    /// step.
    pub fn delete(&mut self) {
        let end = next_boundary(&self.text, self.caret);
        if end > self.caret {
            self.replace(self.caret..end, "", Vec::new(), Some(Merge::DeleteForward));
        }
    }

    /// Replaces a range (on grapheme boundaries) with plain text as one undo
    /// step, caret after the new text, and returns what the range held.
    pub fn replace_range(&mut self, range: Range<usize>, text: &str) -> Cut {
        self.replace(range, text, Vec::new(), None)
    }

    /// Swaps the graphemes on either side of the caret, at the end of a line
    /// the last two, and puts the caret after both. A large paste moves
    /// whole. Nothing happens at the start of the text.
    pub fn transpose(&mut self) {
        let at_line_end = line_end(&self.text, self.caret) == self.caret;
        let middle = if at_line_end {
            prev_boundary(&self.text, self.caret)
        } else {
            self.caret
        };
        if middle == 0 {
            return;
        }
        let start = prev_boundary(&self.text, middle);
        let end = next_boundary(&self.text, middle);
        let mut swapped = self.held(middle..end);
        let before = self.held(start..middle);
        swapped.text.push_str(&before.text);
        swapped.pastes.extend(before.pastes);
        self.rewrite(start..end, swapped);
    }

    /// Changes the case of the text from the caret to the end of the word
    /// and puts the caret after it.
    pub fn case_word(&mut self, case: WordCase) {
        let range = self.caret..word_end_after(&self.text, self.caret);
        let mut word = self.held(range.clone());
        word.text = match case {
            WordCase::Upper => word.text.to_uppercase(),
            WordCase::Lower => word.text.to_lowercase(),
            WordCase::Capital => capitalized(&word.text),
        };
        self.rewrite(range, word);
    }

    /// Replaces a range with `into` as one undo step, caret after it. When
    /// the range holds that already only the caret moves, so no undo step
    /// changes nothing.
    fn rewrite(&mut self, range: Range<usize>, into: Cut) {
        if self.held(range.clone()) == into {
            self.set_caret(range.end);
        } else {
            self.replace(range, &into.text, into.pastes, None);
        }
    }

    /// What a range holds: its own text and the pastes behind its marks.
    fn held(&self, range: Range<usize>) -> Cut {
        let first = paste::marks(&self.text[..range.start]);
        let text = self.text[range].to_owned();
        let pastes = self.pastes[first..first + paste::marks(&text)].to_vec();
        Cut { text, pastes }
    }

    /// Replaces the whole text with plain text as one undo step and puts the
    /// caret at `caret`.
    pub fn replace_all(&mut self, text: &str, caret: usize) {
        let len = self.text.len();
        self.replace(0..len, text, Vec::new(), None);
        self.set_caret(caret);
    }

    /// The one primitive every edit goes through. Records the edit, joining
    /// it to the newest undo group when `merge` matches what that group may
    /// absorb, and leaves the caret after the inserted text. `pastes` are
    /// those behind the marks of `inserted`.
    fn replace(
        &mut self,
        range: Range<usize>,
        inserted: &str,
        pastes: Vec<Paste>,
        merge: Option<Merge>,
    ) -> Cut {
        if range.is_empty() && inserted.is_empty() {
            return Cut::default();
        }
        debug_assert_eq!(paste::marks(inserted), pastes.len());
        let first = paste::marks(&self.text[..range.start]);
        let held = paste::marks(&self.text[range.clone()]);
        let removed = Cut {
            text: self.text[range.clone()].to_owned(),
            pastes: self
                .pastes
                .splice(first..first + held, pastes.iter().cloned())
                .collect(),
        };
        let edit = Edit {
            at: range.start,
            removed: removed.clone(),
            inserted: Cut {
                text: inserted.to_owned(),
                pastes,
            },
        };
        let caret_before = self.caret;
        self.text.replace_range(range.clone(), inserted);
        self.refresh();
        // Inserting next to a combining mark, or deleting the line feed that
        // kept a lone accent apart from its letter, can merge the text on
        // either side into one cluster. Snap so the caret is never inside it.
        self.caret = ceil_boundary(&self.text, range.start + inserted.len());
        self.redo.clear();
        match self.undo.last_mut() {
            Some(group) if merge.is_some() && self.open == merge => {
                group.edits.push(edit);
                group.caret_after = self.caret;
            }
            _ => self.undo.push(Group {
                edits: vec![edit],
                caret_before,
                caret_after: self.caret,
            }),
        }
        self.open = merge;
        removed
    }

    /// Swaps `out` for `into` at `at`, text and pastes, recording nothing:
    /// how undo and redo replay an edit.
    fn swap(&mut self, at: usize, out: &Cut, into: &Cut) {
        let first = paste::marks(&self.text[..at]);
        self.pastes
            .splice(first..first + out.pastes.len(), into.pastes.iter().cloned());
        self.text.replace_range(at..at + out.text.len(), &into.text);
    }

    /// Recomputes the full and drawn texts after a change.
    fn refresh(&mut self) {
        self.views = (!self.pastes.is_empty()).then(|| Views::new(&self.text, &self.pastes));
    }

    /// Undoes the newest group. Returns false when there is nothing to undo.
    pub fn undo(&mut self) -> bool {
        let Some(mut group) = self.undo.pop() else {
            return false;
        };
        for edit in group.edits.iter().rev() {
            self.swap(edit.at, &edit.inserted, &edit.removed);
        }
        self.refresh();
        // Redo returns the caret to where it was when undo was pressed, so
        // undo followed by redo leaves the buffer exactly as it was.
        group.caret_after = self.caret;
        self.caret = group.caret_before;
        self.redo.push(group);
        self.open = None;
        true
    }

    /// Redoes the newest undone group. Returns false when there is nothing
    /// to redo.
    pub fn redo(&mut self) -> bool {
        let Some(group) = self.redo.pop() else {
            return false;
        };
        for edit in &group.edits {
            self.swap(edit.at, &edit.removed, &edit.inserted);
        }
        self.refresh();
        self.caret = group.caret_after;
        self.undo.push(group);
        self.open = None;
        true
    }
}

/// How many kills the ring keeps. Emacs keeps 120; a prompt needs far fewer.
const KILL_RING_SIZE: usize = 32;

/// Killed text, newest first, each with its pastes. Lives in the composer,
/// not in a buffer, so a cut survives a submit and a walk through history.
#[derive(Clone, Debug, Default)]
pub(crate) struct KillRing {
    ring: VecDeque<Cut>,
}

impl KillRing {
    /// Records killed text. When `extend` is true (the previous action was
    /// also a kill), the text joins the newest entry instead, on the side it
    /// was killed from, as in emacs: Ctrl+K Ctrl+K yanks back both lines.
    pub fn push(&mut self, cut: Cut, extend: bool, backward: bool) {
        if cut.text.is_empty() {
            return;
        }
        match self.ring.front_mut() {
            Some(newest) if extend => {
                if backward {
                    newest.text.insert_str(0, &cut.text);
                    newest.pastes.splice(0..0, cut.pastes);
                } else {
                    newest.text.push_str(&cut.text);
                    newest.pastes.extend(cut.pastes);
                }
            }
            _ => {
                self.ring.push_front(cut);
                self.ring.truncate(KILL_RING_SIZE);
            }
        }
    }

    /// The entry `index` places back from the newest, wrapping around.
    #[must_use]
    pub fn get(&self, index: usize) -> Option<&Cut> {
        let len = self.ring.len();
        (len > 0).then(|| &self.ring[index % len])
    }
}

// Grapheme boundaries. Every offset handed in is a char boundary of `text`.

pub(crate) fn is_boundary(text: &str, pos: usize) -> bool {
    GraphemeCursor::new(pos, text.len(), true)
        .is_boundary(text, 0)
        .unwrap_or(true)
}

pub(crate) fn prev_boundary(text: &str, pos: usize) -> usize {
    GraphemeCursor::new(pos, text.len(), true)
        .prev_boundary(text, 0)
        .ok()
        .flatten()
        .unwrap_or(0)
}

pub(crate) fn next_boundary(text: &str, pos: usize) -> usize {
    GraphemeCursor::new(pos, text.len(), true)
        .next_boundary(text, 0)
        .ok()
        .flatten()
        .unwrap_or(text.len())
}

/// The nearest grapheme boundary at or after `pos`, a char boundary.
pub(crate) fn ceil_boundary(text: &str, pos: usize) -> usize {
    if is_boundary(text, pos) {
        pos
    } else {
        next_boundary(text, pos)
    }
}

// Lines.

pub(crate) fn line_start(text: &str, pos: usize) -> usize {
    text[..pos].rfind('\n').map_or(0, |i| i + 1)
}

pub(crate) fn line_end(text: &str, pos: usize) -> usize {
    text[pos..].find('\n').map_or(text.len(), |i| pos + i)
}

// Words.

/// How a word is delimited.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum WordKind {
    /// A run of letters, digits and underscores, or a run of other
    /// non-space characters: `foo.bar` is three words (emacs and Alt+B).
    Small,
    /// A run of non-space characters: `foo.bar` is one word (Ctrl+W).
    Big,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Class {
    Space,
    Word,
    Punct,
    /// A large paste: a word of its own, whatever is next to it.
    Paste,
}

fn class(grapheme: &str, kind: WordKind) -> Class {
    let c = grapheme.chars().next().unwrap_or(' ');
    if c == MARK {
        Class::Paste
    } else if c.is_whitespace() {
        Class::Space
    } else if kind == WordKind::Big || c.is_alphanumeric() || c == '_' {
        Class::Word
    } else {
        Class::Punct
    }
}

/// The start of the word before `pos`: skip whitespace backwards, then one
/// run of the same class (a large paste alone).
pub(crate) fn word_start_before(text: &str, pos: usize, kind: WordKind) -> usize {
    let mut graphemes = text[..pos].grapheme_indices(true).rev().peekable();
    let mut start = pos;
    while let Some((i, _)) = graphemes.next_if(|(_, g)| class(g, kind) == Class::Space) {
        start = i;
    }
    if let Some(run) = graphemes.peek().map(|(_, g)| class(g, kind)) {
        while let Some((i, _)) = graphemes.next_if(|(_, g)| class(g, kind) == run) {
            start = i;
            if run == Class::Paste {
                break;
            }
        }
    }
    start
}

/// The end of the word after `pos`: skip whitespace forwards, then one run of
/// the same class (a large paste alone).
pub(crate) fn word_end_after(text: &str, pos: usize) -> usize {
    let mut graphemes = text[pos..].grapheme_indices(true).peekable();
    let mut end = pos;
    while let Some((i, g)) = graphemes.next_if(|(_, g)| class(g, WordKind::Small) == Class::Space) {
        end = pos + i + g.len();
    }
    if let Some(run) = graphemes.peek().map(|(_, g)| class(g, WordKind::Small)) {
        while let Some((i, g)) = graphemes.next_if(|(_, g)| class(g, WordKind::Small) == run) {
            end = pos + i + g.len();
            if run == Class::Paste {
                break;
            }
        }
    }
    end
}

/// `text` in lower case, but for each letter after anything that is neither a
/// letter nor a digit (readline's rule: `3rd` stays, `foo_bar` becomes
/// `Foo_Bar`).
fn capitalized(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut inside = false;
    for grapheme in text.to_lowercase().graphemes(true) {
        if inside {
            out.push_str(grapheme);
        } else {
            // Only its first letter: `ß` is two in upper case (`Ss`).
            let upper = grapheme.to_uppercase();
            let first = upper.chars().next().map_or(0, char::len_utf8);
            out.push_str(&upper[..first]);
            out.push_str(&upper[first..].to_lowercase());
        }
        inside = grapheme.chars().next().is_some_and(char::is_alphanumeric);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn buffer(text: &str, caret: usize) -> Buffer {
        let mut buffer = Buffer::from_text(text);
        buffer.set_caret(caret);
        buffer
    }

    fn plain(text: &str) -> Cut {
        Cut {
            text: text.to_owned(),
            pastes: Vec::new(),
        }
    }

    #[test]
    fn left_and_right_step_over_whole_clusters() {
        // e + combining acute, a ZWJ family, a CJK character.
        let text = "e\u{301}👨\u{200D}👩\u{200D}👧日";
        let mut b = buffer(text, 0);
        let mut stops = vec![b.caret()];
        for _ in 0..4 {
            b.right();
            stops.push(b.caret());
        }
        assert_eq!(stops, [0, 3, 21, 24, 24]);
        b.left();
        b.left();
        assert_eq!(b.caret(), 3);
    }

    #[test]
    fn backspace_and_delete_remove_one_whole_cluster() {
        let mut b = buffer("ae\u{301}b", 4);
        b.backspace();
        assert_eq!((b.text(), b.caret()), ("ab", 1));
        let mut b = buffer("a👨\u{200D}👩b", 1);
        b.delete();
        assert_eq!((b.text(), b.caret()), ("ab", 1));
    }

    #[test]
    fn a_caret_inside_a_cluster_snaps_to_its_end() {
        let mut b = buffer("e\u{301}x", 0);
        b.set_caret(1);
        assert_eq!(b.caret(), 3);
    }

    #[test]
    fn typing_a_letter_before_a_lone_accent_keeps_the_caret_on_a_boundary() {
        // After a line feed an accent is a cluster of its own; typing a
        // letter in front of it joins the two.
        let mut b = buffer("\u{301}", 0);
        b.type_char('e');
        assert_eq!(b.text(), "e\u{301}");
        assert_eq!(b.caret(), 3);
    }

    #[test]
    fn typing_is_undone_one_word_at_a_time() {
        let mut b = Buffer::new();
        for c in "hello big world".chars() {
            b.type_char(c);
        }
        b.undo();
        assert_eq!(b.text(), "hello big ");
        b.undo();
        assert_eq!(b.text(), "hello ");
        b.undo();
        assert_eq!(b.text(), "");
        assert!(!b.undo());
    }

    #[test]
    fn moving_the_caret_splits_typing_into_two_undo_steps() {
        let mut b = Buffer::new();
        b.type_char('a');
        b.type_char('b');
        b.left();
        b.type_char('x');
        assert_eq!(b.text(), "axb");
        b.undo();
        assert_eq!((b.text(), b.caret()), ("ab", 1));
        b.undo();
        assert_eq!(b.text(), "");
    }

    #[test]
    fn a_run_of_backspaces_is_one_undo_step() {
        let mut b = Buffer::from_text("abcd");
        b.backspace();
        b.backspace();
        b.backspace();
        assert_eq!(b.text(), "a");
        b.undo();
        assert_eq!((b.text(), b.caret()), ("abcd", 4));
    }

    #[test]
    fn redo_restores_text_and_the_caret_from_before_undo() {
        let mut b = Buffer::new();
        b.insert("one two");
        b.line_start();
        b.undo();
        assert_eq!(b.text(), "");
        assert!(b.redo());
        assert_eq!((b.text(), b.caret()), ("one two", 0));
        assert!(!b.redo());
    }

    #[test]
    fn an_edit_after_undo_drops_the_redo_branch() {
        let mut b = Buffer::new();
        b.insert("a");
        b.undo();
        b.insert("b");
        assert!(!b.redo());
        assert_eq!(b.text(), "b");
    }

    #[test]
    fn yank_pop_rewrites_the_yank_inside_one_undo_step() {
        let mut b = Buffer::from_text("x");
        let range = b.insert_yank(&plain("first"));
        let range = b.replace_yank(range, &plain("second")).unwrap();
        assert_eq!(b.text(), "xsecond");
        assert_eq!(range, 1..7);
        b.undo();
        assert_eq!(b.text(), "x");

        let mut b = Buffer::new();
        let range = b.insert_yank(&plain("first"));
        b.left();
        assert_eq!(
            b.replace_yank(range, &plain("second")),
            None,
            "a motion ends the yank"
        );
    }

    #[test]
    fn small_words_split_at_punctuation_and_big_words_only_at_spaces() {
        let text = "say foo.bar  baz";
        assert_eq!(word_start_before(text, 11, WordKind::Small), 8);
        assert_eq!(word_start_before(text, 11, WordKind::Big), 4);
        assert_eq!(
            word_start_before(text, 13, WordKind::Small),
            8,
            "spaces are skipped first"
        );
        assert_eq!(word_end_after(text, 3), 7);
        assert_eq!(word_end_after(text, 7), 8, "a punctuation run is a word");
        assert_eq!(word_end_after(text, 11), 16);
        assert_eq!(word_start_before(text, 0, WordKind::Small), 0);
        assert_eq!(word_end_after(text, 16), 16);
    }

    #[test]
    fn word_motions_cross_lines_and_treat_cjk_as_letters() {
        let text = "ab\n日本 cd";
        assert_eq!(word_end_after(text, 2), 9);
        assert_eq!(word_start_before(text, 3, WordKind::Small), 0);
    }

    #[test]
    fn kill_ring_extends_a_streak_on_the_side_it_was_killed_from() {
        let mut ring = KillRing::default();
        let text = |ring: &KillRing, index| ring.get(index).map(|cut| cut.text.clone());
        ring.push(plain("one"), false, false);
        ring.push(plain(" two"), true, false);
        ring.push(plain("zero "), true, true);
        assert_eq!(text(&ring, 0).as_deref(), Some("zero one two"));
        ring.push(plain("new"), false, false);
        assert_eq!(text(&ring, 0).as_deref(), Some("new"));
        assert_eq!(text(&ring, 1).as_deref(), Some("zero one two"));
        assert_eq!(text(&ring, 2).as_deref(), Some("new"), "the ring wraps");
        ring.push(Cut::default(), false, false);
        assert_eq!(
            text(&ring, 0).as_deref(),
            Some("new"),
            "an empty kill is not recorded"
        );
    }

    #[test]
    fn kill_ring_forgets_the_oldest_beyond_its_size() {
        let mut ring = KillRing::default();
        for i in 0..=KILL_RING_SIZE {
            ring.push(plain(&i.to_string()), false, false);
        }
        assert_eq!(ring.get(KILL_RING_SIZE - 1), Some(&plain("1")));
        assert_eq!(
            ring.get(KILL_RING_SIZE),
            Some(&plain(&KILL_RING_SIZE.to_string()))
        );
    }
}
