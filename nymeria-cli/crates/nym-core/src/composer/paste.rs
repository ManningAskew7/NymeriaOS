//! Large pastes (D29). A paste over [`MAX_CHARS`] characters or
//! [`MAX_LINES`] lines is kept in the buffer's own text as one [`MARK`]
//! character and drawn as its label, `[pasted text #3: 1,234 chars, 42
//! lines]`, so a long paste does not fill the composer. Being one
//! character, it is one unit for every motion, deletion, kill and undo
//! step without any of them knowing about it. Everything that leaves the
//! composer reads the full text in its place ([`Views`]).

use std::sync::Arc;

use crate::text;

/// A paste longer than this many characters is kept as one element.
pub const MAX_CHARS: usize = 1_000;
/// So is a paste of more than this many lines.
pub const MAX_LINES: usize = 10;

/// What stands for a paste in the buffer's own text: a noncharacter, which
/// the cleaning rule keeps out of everything typed or pasted, so every one
/// in the text is a paste.
pub(crate) const MARK: char = '\u{FDD0}';
pub(crate) const MARK_LEN: usize = MARK.len_utf8();

/// Whether a cleaned paste is kept as one element.
pub(crate) fn is_large(text: &str) -> bool {
    text.chars().count() > MAX_CHARS || text.lines().count() > MAX_LINES
}

/// One large paste: its text, cleaned, and its number among the pastes of
/// the buffer that holds it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct Paste {
    text: Arc<str>,
    number: usize,
    label: Arc<str>,
}

impl Paste {
    pub(crate) fn new(text: Arc<str>, number: usize) -> Self {
        let lines = text.lines().count();
        let label = format!(
            "[pasted text #{number}: {} chars, {} line{}]",
            text::grouped(count(text.chars().count())),
            text::grouped(count(lines)),
            if lines == 1 { "" } else { "s" }
        );
        Self {
            text,
            number,
            label: label.into(),
        }
    }
}

fn count(value: usize) -> i64 {
    i64::try_from(value).unwrap_or(i64::MAX)
}

/// How many pastes `own` (the buffer's own text) holds.
pub(crate) fn marks(own: &str) -> usize {
    own.matches(MARK).count()
}

/// The number for a paste entering a buffer that holds `held`: above every
/// number there, so no two pastes in one draft share one.
pub(crate) fn next_number(held: &[Paste]) -> usize {
    held.iter().map(|paste| paste.number).max().unwrap_or(0) + 1
}

/// [`next_number`] and on, for several pastes entering together (a yank).
pub(crate) fn numbered(held: &[Paste], entering: &[Paste]) -> Vec<Paste> {
    let next = next_number(held);
    entering
        .iter()
        .enumerate()
        .map(|(index, paste)| Paste::new(Arc::clone(&paste.text), next + index))
        .collect()
}

/// The buffer's text as it leaves the composer (every paste in full) and as
/// it is drawn (every paste as its label). Kept while the buffer holds a
/// paste; without one, both are the buffer's own text.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct Views {
    pub full: String,
    pub shown: String,
}

impl Views {
    pub(crate) fn new(own: &str, pastes: &[Paste]) -> Self {
        let mut views = Self::default();
        let mut from = 0;
        for ((at, _), paste) in own.match_indices(MARK).zip(pastes) {
            views.full.push_str(&own[from..at]);
            views.shown.push_str(&own[from..at]);
            views.full.push_str(&paste.text);
            views.shown.push_str(&paste.label);
            from = at + MARK_LEN;
        }
        views.full.push_str(&own[from..]);
        views.shown.push_str(&own[from..]);
        views
    }
}

/// Where a position of the buffer's own text falls in the full text (`full`)
/// or in the drawn one.
pub(crate) fn outward(own: &str, pastes: &[Paste], pos: usize, full: bool) -> usize {
    let before = marks(&own[..pos]);
    let grown: usize = pastes[..before]
        .iter()
        .map(|paste| {
            if full {
                paste.text.len()
            } else {
                paste.label.len()
            }
        })
        .sum();
    pos + grown - before * MARK_LEN
}

/// Where a position of the drawn text falls in the buffer's own text. One
/// inside a label goes to the paste's start, or to its end when `after`.
pub(crate) fn inward(own: &str, pastes: &[Paste], shown: usize, after: bool) -> usize {
    // The start of the plain run being walked, in both texts.
    let (mut own_at, mut shown_at) = (0, 0);
    for ((at, _), paste) in own.match_indices(MARK).zip(pastes) {
        let start = shown_at + (at - own_at);
        if shown <= start {
            break;
        }
        let end = start + paste.label.len();
        if shown < end {
            return if after { at + MARK_LEN } else { at };
        }
        own_at = at + MARK_LEN;
        shown_at = end;
    }
    own_at + (shown - shown_at)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn paste(text: &str, number: usize) -> Paste {
        Paste::new(text.into(), number)
    }

    #[test]
    fn a_paste_is_large_over_a_thousand_characters_or_ten_lines() {
        assert!(!is_large(&"x".repeat(MAX_CHARS)));
        assert!(is_large(&"x".repeat(MAX_CHARS + 1)));
        assert!(!is_large(&"é".repeat(MAX_CHARS)), "characters, not bytes");
        let ten = "line\n".repeat(MAX_LINES);
        assert!(!is_large(&ten), "a last line feed opens no line");
        assert!(is_large(&format!("{ten}x")));
        assert!(is_large(&"\n".repeat(MAX_LINES + 1)), "blank lines count");
    }

    #[test]
    fn the_label_counts_characters_and_lines_in_thousands() {
        let text = format!("{}\n{}", "a".repeat(1_233), "b");
        assert_eq!(
            &*paste(&text, 3).label,
            "[pasted text #3: 1,235 chars, 2 lines]"
        );
        assert_eq!(
            &*paste(&"x".repeat(1_500), 12).label,
            "[pasted text #12: 1,500 chars, 1 line]"
        );
    }

    #[test]
    fn views_put_each_paste_in_place_in_full_and_as_its_label() {
        let pastes = [paste("ONE", 1), paste("TWO", 2)];
        let own = format!("a{MARK}b{MARK}");
        let views = Views::new(&own, &pastes);
        assert_eq!(views.full, "aONEbTWO");
        let (one, two) = (&pastes[0].label, &pastes[1].label);
        assert_eq!(views.shown, format!("a{one}b{two}"));
    }

    #[test]
    fn positions_map_both_ways_and_a_label_is_one_place() {
        let pastes = [paste("LONG TEXT", 1)];
        let own = format!("ab{MARK}cd");
        let label = pastes[0].label.len();
        let after = 2 + MARK_LEN;
        assert_eq!(outward(&own, &pastes, 1, true), 1);
        assert_eq!(outward(&own, &pastes, 2, true), 2);
        assert_eq!(outward(&own, &pastes, after, true), 2 + "LONG TEXT".len());
        assert_eq!(outward(&own, &pastes, after + 1, false), 2 + label + 1);
        assert_eq!(inward(&own, &pastes, 1, true), 1);
        assert_eq!(inward(&own, &pastes, 2, true), 2, "the label's start");
        assert_eq!(inward(&own, &pastes, 2 + label, false), after);
        assert_eq!(inward(&own, &pastes, 2 + label + 2, true), own.len());
        // Inside the label: one end or the other.
        assert_eq!(inward(&own, &pastes, 5, false), 2);
        assert_eq!(inward(&own, &pastes, 5, true), after);
    }

    #[test]
    fn entering_pastes_are_numbered_above_those_held() {
        let held = [paste("a", 4), paste("b", 2)];
        let entering = [paste("c", 1), paste("d", 1)];
        let numbers: Vec<usize> = numbered(&held, &entering)
            .iter()
            .map(|paste| paste.number)
            .collect();
        assert_eq!(numbers, [5, 6]);
        assert_eq!(numbered(&[], &entering)[0].number, 1);
    }
}
