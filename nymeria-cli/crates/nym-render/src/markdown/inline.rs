//! Inline content to wrap atoms, and the settle limit of an open paragraph.

use std::ops::Range;

use nym_core::row::{Attrs, Span, Style};
use nym_core::text;

use super::parse::{Inline, InlineStyle, Inlines};
use crate::theme::{RenderCaps, Theme};

/// An unbreakable run of text, the unit of word wrap.
///
/// A row may break before an atom: the `gap` (the whitespace before it, empty
/// between two wide characters) is shown only when the atom does not start a
/// row, so rows never end in whitespace.
#[derive(Clone, Debug)]
pub(crate) struct Atom {
    pub spans: Vec<Span>,
    pub width: usize,
    pub gap: Vec<Span>,
    pub gap_width: usize,
    /// A hard line break precedes this atom.
    pub hard_before: bool,
    /// Source offset where this atom's source ends (conservative: never
    /// before the true end).
    pub src_end: usize,
}

pub(crate) struct Look<'a> {
    pub theme: &'a Theme,
    pub caps: RenderCaps,
}

impl Look<'_> {
    fn style(&self, base: Style, inline: &InlineStyle) -> Style {
        let mut style = base;
        if inline.code {
            style.fg = self.theme.code_inline;
        }
        if inline.link.is_some() {
            style.fg = self.theme.artifact;
        }
        if inline.bold {
            style = style.attr(Attrs::BOLD);
        }
        if inline.italic {
            style = style.attr(Attrs::ITALIC);
        }
        if inline.strike {
            style = style.attr(Attrs::STRIKE);
        }
        style
    }

    /// The OSC 8 target for a span, when the terminal shows hyperlinks and
    /// the target is one it may open.
    fn link_target(&self, link: Option<&std::sync::Arc<str>>) -> Option<std::sync::Arc<str>> {
        link.filter(|dest| self.caps.hyperlinks && text::is_safe_link_target(dest))
            .cloned()
    }
}

/// Builds atoms from inline content.
pub(crate) fn atoms(inlines: &Inlines, base: Style, look: &Look<'_>) -> Vec<Atom> {
    let mut builder = AtomBuilder::default();
    for item in &inlines.items {
        match item {
            Inline::Text {
                text: content,
                style,
                src,
                exact,
            } => {
                let span_style = look.style(base, style);
                let link = look.link_target(style.link.as_ref());
                for (offset, grapheme) in grapheme_offsets(content) {
                    let end = if *exact {
                        src.start + offset + grapheme.len()
                    } else {
                        src.end
                    };
                    builder.grapheme(grapheme, span_style, link.as_ref(), end);
                }
            }
            Inline::Soft => builder.space(" ", base),
            Inline::Hard => builder.hard_break(),
            Inline::LinkEnd {
                dest,
                text_is_dest,
                src_end,
            } => {
                let linked = look.link_target(Some(dest)).is_some();
                if !linked && !text_is_dest {
                    builder.space(" ", base);
                    let style = Style {
                        fg: look.theme.artifact,
                        ..base
                    };
                    let shown = format!("({dest})");
                    for (_, grapheme) in grapheme_offsets(&shown) {
                        builder.grapheme(grapheme, style, None, *src_end);
                    }
                    builder.close();
                }
            }
        }
    }
    builder.close();
    builder.atoms
}

fn grapheme_offsets(text: &str) -> impl Iterator<Item = (usize, &str)> {
    let mut offset = 0;
    text::graphemes(text).map(move |grapheme| {
        let at = offset;
        offset += grapheme.len();
        (at, grapheme)
    })
}

#[derive(Default)]
struct AtomBuilder {
    atoms: Vec<Atom>,
    current: Option<Atom>,
    gap: Vec<Span>,
    gap_width: usize,
    hard: bool,
}

fn push_span(spans: &mut Vec<Span>, piece: &str, style: Style, link: Option<&std::sync::Arc<str>>) {
    if let Some(last) = spans.last_mut()
        && last.style == style
        && last.link.as_ref() == link
    {
        last.text.push_str(piece);
        return;
    }
    spans.push(Span {
        text: piece.to_owned(),
        style,
        link: link.cloned(),
    });
}

impl AtomBuilder {
    fn close(&mut self) {
        if let Some(atom) = self.current.take() {
            self.atoms.push(atom);
        }
    }

    fn space(&mut self, space: &str, style: Style) {
        self.close();
        if self.atoms.is_empty() {
            return; // Leading whitespace of the block.
        }
        push_span(&mut self.gap, space, style, None);
        self.gap_width += text::width(space);
    }

    fn hard_break(&mut self) {
        self.close();
        self.gap.clear();
        self.gap_width = 0;
        self.hard = !self.atoms.is_empty();
    }

    fn grapheme(
        &mut self,
        grapheme: &str,
        style: Style,
        link: Option<&std::sync::Arc<str>>,
        src_end: usize,
    ) {
        if grapheme.chars().all(char::is_whitespace) {
            // Tabs and other spaces become single spaces; rows carry no tabs.
            // A space inside link text keeps the link, so it stays one target.
            self.close();
            if !self.atoms.is_empty() {
                push_span(&mut self.gap, " ", style, link);
                self.gap_width += 1;
            }
            return;
        }
        let cells = text::grapheme_width(grapheme);
        // Wide characters (CJK, emoji) are atoms of their own, so a row may
        // break on either side of one: that is where text without spaces
        // breaks. Every atom boundary is a break opportunity.
        if cells > 1 {
            self.close();
        }
        let atom = self.current.get_or_insert_with(|| Atom {
            spans: Vec::new(),
            width: 0,
            gap: std::mem::take(&mut self.gap),
            gap_width: std::mem::take(&mut self.gap_width),
            hard_before: std::mem::take(&mut self.hard),
            src_end,
        });
        push_span(&mut atom.spans, grapheme, style, link);
        atom.width += cells;
        atom.src_end = atom.src_end.max(src_end);
        if cells > 1 {
            self.close();
        }
    }
}

/// The offset of the earliest inline opener in an open paragraph that a later
/// line could still close, which would restyle (and so re-wrap) everything
/// from there on, or `usize::MAX` when there is none.
///
/// Openers: a backtick run (code span), a `*`, `_` or `~` run that can open
/// emphasis, a `[` or `![` that can still become a link, and a `<` that can
/// still become inline HTML. The caller combines this with its other caps
/// and then applies [`pull_back`].
pub(crate) fn first_opener(source: &str, inlines: &Inlines) -> usize {
    let bytes = source.as_bytes();
    // Literal ranges are in source order, so the first opener found is the
    // earliest.
    inlines
        .literal
        .iter()
        .flat_map(Clone::clone)
        .find_map(|at| {
            let byte = bytes[at];
            if !matches!(byte, b'`' | b'*' | b'_' | b'~' | b'[' | b'<') || escaped(bytes, at) {
                return None;
            }
            match byte {
                b'`' => Some(at),
                // An emphasis opener inside a resolved span was consumed when
                // that span closed; it can only revive if the span itself
                // becomes unsafe, which `pull_back` handles.
                b'*' | b'_' | b'~' => {
                    (can_open(source, at) && !inside(&inlines.resolved, at)).then_some(at)
                }
                b'[' => bracket_alive(source, at, inlines).then(|| {
                    if at > 0 && bytes[at - 1] == b'!' {
                        at - 1
                    } else {
                        at
                    }
                }),
                _ => html_alive(source, at).then_some(at),
            }
        })
        .unwrap_or(usize::MAX)
}

/// Moves `limit` back to the start of any closed span (emphasis, link, code
/// span, inline HTML) that straddles it, repeatedly. Whatever happens at the
/// limit (a closer arriving, the last word changing, a line becoming a
/// table) can re-pair the delimiters of such a span or take its closer
/// away, and the span dissolves into other text, so it is no safer than the
/// limit. Applied once, after every cap.
pub(crate) fn pull_back(inlines: &Inlines, mut limit: usize) -> usize {
    loop {
        let straddling = inlines
            .resolved
            .iter()
            .chain(&inlines.atomic)
            .filter(|span| span.start < limit && span.end > limit)
            .map(|span| span.start)
            .min();
        match straddling {
            Some(start) => limit = start,
            None => return limit,
        }
    }
}

fn escaped(bytes: &[u8], at: usize) -> bool {
    bytes[..at]
        .iter()
        .rev()
        .take_while(|b| **b == b'\\')
        .count()
        % 2
        == 1
}

fn inside(spans: &[Range<usize>], at: usize) -> bool {
    spans.iter().any(|span| span.start < at && at < span.end)
}

/// Whether the delimiter run containing `at` can open emphasis (CommonMark's
/// left-flanking rule, plus the stricter rule for `_`). Line ends count as
/// whitespace.
///
/// The rule turns on whether the neighbors are punctuation, and for
/// characters outside ASCII that is the parser's table, not something to
/// guess here (a variation selector is not, a dash is). Next to such a
/// character the answer is yes: holding a run that could never open only
/// delays rows, calling an opener dead prints rows it later restyles.
fn can_open(source: &str, at: usize) -> bool {
    let bytes = source.as_bytes();
    let delimiter = bytes[at];
    let mut start = at;
    while start > 0 && bytes[start - 1] == delimiter && !escaped(bytes, start - 1) {
        start -= 1;
    }
    let mut end = at + 1;
    while end < bytes.len() && bytes[end] == delimiter {
        end += 1;
    }
    let before = source[..start].chars().next_back();
    let after = source[end..].chars().next();
    let space = |c: Option<char>| c.is_none_or(char::is_whitespace);
    if space(after) {
        return false;
    }
    let unsure = |c: Option<char>| {
        c.is_some_and(|c| !c.is_ascii() && !c.is_alphanumeric() && !c.is_whitespace())
    };
    if unsure(before) || unsure(after) {
        return true;
    }
    let punct = |c: Option<char>| c.is_some_and(|c| c.is_ascii_punctuation());
    let left_flanking = !punct(after) || space(before) || punct(before);
    if delimiter != b'_' {
        return left_flanking;
    }
    let right_flanking = !space(before) && (!punct(before) || punct(after));
    left_flanking && (!right_flanking || punct(before))
}

/// A literal `[` stays a possible link opener unless its matching `]` is
/// already followed by something other than `(` (reference links never
/// resolve here, see `parse`). Code spans, inline HTML and links after it
/// are skipped whole: their brackets are not link brackets.
///
/// The match is only trusted when nothing before it can still become one of
/// those: an unclosed backtick run, a `<` that can still become inline HTML,
/// or a nested `](` whose destination has not resolved. Any of them, once
/// closed, takes the brackets after it out of the count, so the `]` found
/// here may not be this bracket's after all.
fn bracket_alive(source: &str, at: usize, inlines: &Inlines) -> bool {
    let bytes = source.as_bytes();
    let mut depth = 0usize;
    let mut index = at;
    while index < bytes.len() {
        if let Some(skip) = inlines
            .atomic
            .iter()
            .find(|range| range.start > at && range.contains(&index))
        {
            index = skip.end;
            continue;
        }
        match bytes[index] {
            _ if escaped(bytes, index) => {}
            b'`' => return true,
            b'<' if html_alive(source, index) => return true,
            b'[' => depth += 1,
            b']' => {
                depth -= 1;
                let next = bytes.get(index + 1);
                if depth == 0 {
                    return next.is_none_or(|next| *next == b'(');
                }
                if next == Some(&b'(') {
                    return true;
                }
            }
            _ => {}
        }
        index += 1;
    }
    true
}

/// A literal `<` before a tag-like character (or at the very end, where the
/// next character is unknown) stays a possible inline HTML opener for the
/// rest of the paragraph: a comment, a processing instruction, CDATA or a
/// quoted attribute value can hold a `>` and still close later. A tag that
/// is already complete is inline HTML, not literal text, so this holds only
/// text that is not a tag yet.
fn html_alive(source: &str, at: usize) -> bool {
    source[at + 1..]
        .chars()
        .next()
        .is_none_or(|c| c.is_ascii_alphabetic() || matches!(c, '/' | '!' | '?'))
}

/// The extra limit when the judged text ends in an incomplete line: the
/// start of its last word, unless growing can only widen that word. Growing
/// can also shrink it or split it into atoms of another shape: an entity or
/// a backslash escape shrinks, a delimiter run turns into markup, a variation
/// selector or keycap mark re-clusters the last grapheme (`✔` and U+FE0F
/// become one wide atom of their own), and `!` can start an image. So the
/// word is held unless it ends in an ASCII letter or punctuation that none
/// of that applies to.
pub(crate) fn incomplete_end_limit(source: &str) -> usize {
    let word_start = source.trim_end_matches(|c: char| !c.is_whitespace()).len();
    let word = &source[word_start..];
    let only_widens = !word.contains(['&', '\\'])
        && word.chars().next_back().is_none_or(|c| {
            c.is_ascii_alphabetic()
                || matches!(
                    c,
                    '.' | ',' | ';' | ':' | '\'' | '"' | '?' | ')' | '/' | '-' | '%' | '=' | '+'
                )
        });
    if only_widens { usize::MAX } else { word_start }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::markdown::parse::{Block, LeafKind, parse};

    /// The settle limit of the first paragraph of `source`, as an offset.
    fn limit(source: &str) -> usize {
        let doc = parse(source);
        let Some(Block::Leaf(leaf)) = doc.blocks.first() else {
            panic!("expected a paragraph");
        };
        let LeafKind::Paragraph(inlines) = &leaf.kind else {
            panic!("expected a paragraph");
        };
        pull_back(inlines, first_opener(source, inlines))
    }

    #[test]
    fn unclosed_openers_set_the_limit() {
        assert_eq!(limit("plain words only\n"), usize::MAX);
        assert_eq!(limit("a **bold\n"), 2);
        assert_eq!(limit("a `code\n"), 2);
        assert_eq!(limit("a [link\n"), 2);
        assert_eq!(limit("an ![image](\n"), 3);
        assert_eq!(limit("a <span\n"), 2);
        assert_eq!(limit("a _under\n"), 2);
        assert_eq!(limit("a ~~gone\n"), 2);
    }

    #[test]
    fn closed_or_impossible_openers_do_not() {
        assert_eq!(limit("a **bold** b\n"), usize::MAX);
        assert_eq!(
            limit("2 * 3 = 6\n"),
            usize::MAX,
            "a spaced star cannot open"
        );
        assert_eq!(
            limit("snake_case_name\n"),
            usize::MAX,
            "an intraword underscore cannot open"
        );
        assert_eq!(limit("escaped \\*star and \\`tick\n"), usize::MAX);
        assert_eq!(
            limit("[1] is a citation\n"),
            usize::MAX,
            "brackets not followed by `(`"
        );
        assert_eq!(limit("a <b> tag\n"), usize::MAX);
        assert_eq!(limit("x < y\n"), usize::MAX);
    }

    #[test]
    fn a_resolved_span_straddling_an_opener_is_unsafe_too() {
        // A later backtick would make "`c** d ... `" a code span and swallow
        // the closing `**`, un-bolding "a".
        assert_eq!(limit("**a `c** d\n"), 0);
        // The same span wholly before the opener is safe.
        assert_eq!(limit("**a** `c\n"), 6);
    }

    #[test]
    fn an_opener_consumed_inside_a_closed_span_is_dead() {
        // The `_` opener sat between `**` and its closer, so closing the
        // strong span removed it: no later `_` can close it.
        assert_eq!(limit("**a _b c** d\n"), usize::MAX);
    }

    #[test]
    fn leftover_delimiters_of_a_partly_used_run_stay_open() {
        // `***a**` is `*` + strong; the first `*` can still be closed.
        assert_eq!(limit("***a** b\n"), 0);
    }

    #[test]
    fn an_incomplete_end_holds_its_last_word_unless_growing_only_widens_it() {
        // Letters and plain punctuation only ever widen the word.
        assert_eq!(incomplete_end_limit("plain text"), usize::MAX);
        assert_eq!(incomplete_end_limit("a sentence."), usize::MAX);
        assert_eq!(incomplete_end_limit("see (this)"), usize::MAX);
        assert_eq!(incomplete_end_limit("ends with space "), usize::MAX);
        assert_eq!(incomplete_end_limit(""), usize::MAX);
        // An entity or an escape can shrink it, wherever it is in the word.
        assert_eq!(incomplete_end_limit("an entity &am"), 10);
        assert_eq!(incomplete_end_limit("an entity &amp;x"), 10);
        assert_eq!(incomplete_end_limit("escape \\"), 7);
        // A delimiter run becomes markup.
        assert_eq!(incomplete_end_limit("run **"), 4);
        assert_eq!(incomplete_end_limit("a**"), 0);
        // A following selector or keycap mark re-clusters the last grapheme.
        assert_eq!(incomplete_end_limit("Status Done\u{2714}"), 7);
        assert_eq!(incomplete_end_limit("Status Done1"), 7);
        assert_eq!(incomplete_end_limit("Status Done#"), 7);
        // `!` and `[` can start an image that replaces them.
        assert_eq!(incomplete_end_limit("Status Done!"), 7);
    }
}
