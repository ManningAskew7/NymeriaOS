//! A draft held outside the composer: the chat draft while a form has the
//! composer. [`Composer::draft`](super::Composer::draft) reads one,
//! [`Composer::take_back`](super::Composer::take_back) installs it again.

use super::clean;

/// A draft's text, large pastes in full, and the caret in it. The text is
/// clean, as everything in the composer is.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Draft {
    pub(super) text: String,
    /// A byte offset into `text`, on a character boundary.
    pub(super) caret: usize,
}

impl Draft {
    /// `text` as a draft, cleaned as a paste is, caret at the end.
    #[must_use]
    pub fn new(text: &str) -> Self {
        let text = clean(text);
        Self {
            caret: text.len(),
            text,
        }
    }

    /// Nothing but white space, so there is nothing to lose.
    #[must_use]
    pub fn is_blank(&self) -> bool {
        self.text.trim().is_empty()
    }

    /// Adds text typed at the caret, which goes after it.
    pub fn insert(&mut self, text: &str) {
        let text = clean(text);
        self.text.insert_str(self.caret, &text);
        self.caret += text.len();
    }

    /// Adds messages handed back below the draft, joined and counted as
    /// [`Composer::restore`](super::Composer::restore) does, caret at the
    /// end. When none had any text the draft is as it was.
    pub fn restore(&mut self, texts: &[String]) -> usize {
        let texts = restorable(texts);
        if !texts.is_empty() {
            self.text = joined_below(&self.text, &texts);
            self.caret = self.text.len();
        }
        texts.len()
    }
}

/// What separates the draft and the texts handed back into it.
pub(super) const BETWEEN: &str = "\n---\n";

/// The texts worth handing back: cleaned, trimmed, blank ones left out.
pub(super) fn restorable(texts: &[String]) -> Vec<String> {
    texts
        .iter()
        .map(|text| clean(text).trim().to_owned())
        .filter(|text| !text.is_empty())
        .collect()
}

/// `texts` joined by `---` lines, under `draft` when it is not blank.
fn joined_below(draft: &str, texts: &[String]) -> String {
    let joined = texts.join(BETWEEN);
    if draft.trim().is_empty() {
        joined
    } else {
        format!("{draft}{BETWEEN}{joined}")
    }
}
