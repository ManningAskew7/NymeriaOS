//! The block tree to tagged rows.
//!
//! Every row carries the leaf it belongs to, the unit within that leaf where
//! it starts (an atom index for prose, a code line for code) and whether it
//! is settled. That is all the stream needs to hand rows out once and to
//! resume, at any width, from where it stopped.

use std::collections::HashMap;

use pulldown_cmark::Alignment;

use nym_core::row::{Attrs, Row, Span, Style, soft_wrap_line};
use nym_core::text;

use super::RenderCtx;
use super::inline::{Atom, Look, atoms, first_opener, incomplete_end_limit, pull_back};
use super::parse::{Block, Doc, Inlines, Kind, Leaf, LeafKind, line_start};
use crate::highlight::LineHighlighter;

/// Columns of indent in front of prose at the top level (the transcript
/// gutter). Code blocks are flush-left (PLAN deviation D08).
const GUTTER: &str = "  ";
const CODE_TAB: usize = 4;

pub(crate) struct LaidRow {
    pub row: Row,
    pub leaf: usize,
    /// The kind of `leaf`.
    pub kind: Kind,
    pub unit: usize,
    pub settled: bool,
}

pub(crate) struct Laid {
    pub rows: Vec<LaidRow>,
    /// The position just past the last rendered unit, used as the resume
    /// point when every row is settled, and the kind of its leaf.
    pub end: (usize, usize),
    pub end_kind: Option<Kind>,
    /// The kind and unit count of the leaf rendering resumed in (`from.0`),
    /// if it exists.
    pub at_mark: Option<(Kind, usize)>,
}

/// What to render and how settled it is.
pub(crate) struct Input<'a> {
    pub text: &'a str,
    pub doc: &'a Doc,
    /// Leaves before `from.0` were handed out; of leaf `from.0`, the units
    /// before `from.1` were.
    pub from: (usize, usize),
    /// The leaf that can still change, if any.
    pub open_leaf: Option<usize>,
    /// `text` ends in an incomplete line (judged because its role in the
    /// block structure can no longer change, see `MarkdownStream`).
    pub partial: bool,
    /// A blank row goes before the first leaf (a new segment after a flush).
    pub boundary_blank: bool,
}

/// Highlighted lines of the code blocks of one segment, by leaf. Complete
/// code lines never change and a block's leaf id never changes once its
/// fence line is complete, so the cache only ever appends: each line is
/// highlighted once, with the parser state carried from the line before.
#[derive(Default)]
pub(crate) struct CodeCache {
    blocks: HashMap<usize, CodeBlockCache>,
}

struct CodeBlockCache {
    lang: String,
    highlighter: Option<Box<dyn LineHighlighter>>,
    lines: Vec<Vec<Span>>,
}

impl CodeCache {
    /// Highlights whatever of `lines[..complete]` is not highlighted yet.
    /// Only called once the highlighter is ready.
    fn extend(
        &mut self,
        ctx: &RenderCtx<'_>,
        leaf: usize,
        lang: &str,
        lines: &[&str],
        complete: usize,
    ) {
        let start = || CodeBlockCache {
            lang: lang.to_owned(),
            highlighter: ctx.highlighter.start(lang),
            lines: Vec::new(),
        };
        let entry = self.blocks.entry(leaf).or_insert_with(start);
        // The info string of a fence line still arriving can grow (`py`,
        // then `python`).
        if entry.lang != lang {
            *entry = start();
        }
        let Some(highlighter) = entry.highlighter.as_mut() else {
            return;
        };
        for line in &lines[entry.lines.len().min(complete)..complete] {
            entry.lines.push(highlighter.line(line));
        }
    }

    /// The highlighted spans of line `index` of the block at `leaf`, if it
    /// was highlighted.
    fn line(&self, leaf: usize, index: usize) -> Option<&[Span]> {
        self.blocks.get(&leaf)?.lines.get(index).map(Vec::as_slice)
    }
}

pub(crate) fn layout(
    input: &Input<'_>,
    ctx: &RenderCtx<'_>,
    cache: &mut CodeCache,
    wants_highlighter: &mut bool,
) -> Laid {
    let mut layout = Layout {
        input,
        ctx,
        look: Look {
            theme: ctx.theme,
            caps: ctx.caps,
        },
        cache,
        wants_highlighter,
        frames: vec![Frame {
            first: vec![Span::plain(GUTTER)],
            rest: vec![Span::plain(GUTTER)],
            first_pending: false,
        }],
        quote_depth: 0,
        pending_separator: input.boundary_blank.then(Vec::new),
        kind: Kind::Empty,
        rows: Vec::new(),
        end: input.from,
        end_kind: None,
        at_mark: None,
    };
    layout.blocks(&input.doc.blocks, false);
    Laid {
        rows: layout.rows,
        end: layout.end,
        end_kind: layout.end_kind,
        at_mark: layout.at_mark,
    }
}

/// One level of container decoration: the gutter, a list item, a quote.
struct Frame {
    first: Vec<Span>,
    rest: Vec<Span>,
    /// The item marker has not been shown yet.
    first_pending: bool,
}

struct Layout<'a, 'b> {
    input: &'a Input<'a>,
    ctx: &'a RenderCtx<'b>,
    look: Look<'b>,
    cache: &'a mut CodeCache,
    wants_highlighter: &'a mut bool,
    frames: Vec<Frame>,
    quote_depth: usize,
    /// Prefix of the blank row owed before the next leaf, if one is owed.
    pending_separator: Option<Vec<Span>>,
    /// The kind of the leaf being laid out.
    kind: Kind,
    rows: Vec<LaidRow>,
    end: (usize, usize),
    end_kind: Option<Kind>,
    at_mark: Option<(Kind, usize)>,
}

/// Whether a blank row separates two sibling blocks.
fn separated(previous: Kind, next: Kind, blank_in_source: bool, in_item: bool) -> bool {
    match (previous, next) {
        // A nested list hugs the item text it belongs to.
        (_, Kind::List) if in_item => false,
        (Kind::Heading, Kind::Heading) => false,
        // A heading hugs what follows it unless the source left a blank line.
        (Kind::Heading, Kind::Paragraph | Kind::Code | Kind::Rule | Kind::Html) => blank_in_source,
        _ => true,
    }
}

/// Whether the source line before the one holding `at` is blank (inside any
/// quote markers).
fn blank_line_before(text: &str, at: usize) -> bool {
    let start = line_start(text, at);
    if start == 0 {
        return false;
    }
    let previous = &text[line_start(text, start - 1)..start - 1];
    previous.trim_matches([' ', '\t', '>']).is_empty()
}

/// Drops trailing whitespace (rows are never padded, PLAN deviation D07) and
/// merges neighbouring spans of one style.
fn finish(spans: Vec<Span>) -> Row {
    let mut merged: Vec<Span> = Vec::with_capacity(spans.len());
    for span in spans {
        if span.text.is_empty() {
            continue;
        }
        match merged.last_mut() {
            Some(last) if last.style == span.style && last.link == span.link => {
                last.text.push_str(&span.text);
            }
            _ => merged.push(span),
        }
    }
    while let Some(last) = merged.last_mut() {
        let kept = last.text.trim_end().len();
        if kept > 0 {
            last.text.truncate(kept);
            break;
        }
        merged.pop();
    }
    Row::from_spans(merged)
}

fn spans_width(spans: &[Span]) -> usize {
    spans.iter().map(|span| text::width(&span.text)).sum()
}

/// Greedy word wrap of `atoms` into rows of `width` columns. Returns each row
/// with the index of the atom it starts with. An atom wider than a row starts
/// a row and is soft-wrapped (its rows are one logical line to the terminal,
/// so copying returns it whole); the rest of the paragraph continues on its
/// last row.
fn wrap(
    atoms: &[Atom],
    first_prefix: &[Span],
    rest_prefix: &[Span],
    width: usize,
) -> Vec<(Row, usize)> {
    let mut rows = Vec::new();
    let mut current: Vec<Span> = first_prefix.to_vec();
    let mut used = spans_width(first_prefix);
    let mut row_atom = 0;
    let mut has_content = false;
    for (index, atom) in atoms.iter().enumerate() {
        if has_content && (atom.hard_before || used + atom.gap_width + atom.width > width) {
            rows.push((finish(std::mem::take(&mut current)), row_atom));
            current = rest_prefix.to_vec();
            used = spans_width(rest_prefix);
            has_content = false;
        }
        if has_content {
            current.extend(atom.gap.iter().cloned());
            used += atom.gap_width;
        } else {
            row_atom = index;
        }
        if used + atom.width <= width {
            current.extend(atom.spans.iter().cloned());
            used += atom.width;
        } else {
            current.extend(atom.spans.iter().cloned());
            let mut pieces = soft_wrap_line(&current, width);
            let last = pieces.pop().unwrap_or_default();
            rows.extend(pieces.into_iter().map(|piece| (piece, index)));
            used = last.width();
            current = last.spans;
        }
        has_content = true;
    }
    if has_content {
        rows.push((finish(current), row_atom));
    }
    rows
}

fn line_width(atoms: &[Atom]) -> usize {
    let mut widest = 0;
    let mut used = 0;
    for (index, atom) in atoms.iter().enumerate() {
        if atom.hard_before {
            used = 0;
        } else if index > 0 {
            used += atom.gap_width;
        }
        used += atom.width;
        widest = widest.max(used);
    }
    widest
}

/// Column widths that fit `target`: natural widths when they fit, else the
/// widest columns shrink first, down to their longest word, and only then
/// below it (where words fold).
fn fit_columns(natural: &[usize], longest_word: &[usize], target: usize) -> Vec<usize> {
    let mut widths: Vec<usize> = natural.iter().map(|w| (*w).max(1)).collect();
    let mut total: usize = widths.iter().sum();
    for floor_of in [|word: usize| word.max(1), |_word: usize| 1] {
        while total > target {
            let widest = (0..widths.len())
                .filter(|&column| widths[column] > floor_of(longest_word[column]))
                .max_by_key(|&column| (widths[column], std::cmp::Reverse(column)));
            let Some(column) = widest else { break };
            widths[column] -= 1;
            total -= 1;
        }
    }
    widths
}

fn pad(spans: &mut Vec<Span>, cells: usize) {
    if cells > 0 {
        spans.push(Span::plain(" ".repeat(cells)));
    }
}

/// Expands tabs to the next multiple of [`CODE_TAB`] columns.
fn expand_tabs(spans: Vec<Span>) -> Vec<Span> {
    if !spans.iter().any(|span| span.text.contains('\t')) {
        return spans;
    }
    let mut column = 0;
    spans
        .into_iter()
        .map(|span| {
            let mut expanded = String::with_capacity(span.text.len());
            for grapheme in text::graphemes(&span.text) {
                if grapheme == "\t" {
                    let stop = CODE_TAB - column % CODE_TAB;
                    expanded.extend(std::iter::repeat_n(' ', stop));
                    column += stop;
                } else {
                    expanded.push_str(grapheme);
                    column += text::grapheme_width(grapheme);
                }
            }
            Span {
                text: expanded,
                ..span
            }
        })
        .collect()
}

impl Layout<'_, '_> {
    /// Base style of prose at the current depth: quotes are italic in the
    /// `thinking` color.
    fn prose_style(&self) -> Style {
        if self.quote_depth > 0 {
            Style::fg(self.ctx.theme.thinking).attr(Attrs::ITALIC)
        } else {
            Style::default()
        }
    }

    fn prefix(&self, first: bool) -> Vec<Span> {
        self.frames
            .iter()
            .flat_map(|frame| {
                if first && frame.first_pending {
                    frame.first.iter().cloned()
                } else {
                    frame.rest.iter().cloned()
                }
            })
            .collect()
    }

    fn markers_shown(&mut self) {
        for frame in &mut self.frames {
            frame.first_pending = false;
        }
    }

    /// Every row goes through here. A row that would be wider than the
    /// terminal (only decoration and tables can be: a table with more
    /// columns than fit, or containers nested deeper than the width) is
    /// soft-wrapped, so no row ever exceeds the width and nothing is cut.
    ///
    /// Sanitizing happens where text enters (`push` for the source, the
    /// parser for what character references decode to), so in debug builds
    /// this checks that no row carries an unsafe character or target.
    fn push(&mut self, row: Row, leaf: usize, unit: usize, settled: bool) {
        debug_assert!(
            row.spans.iter().all(|span| {
                !span
                    .text
                    .chars()
                    .any(|c| text::is_unsafe_char(c) || c == '\n' || c == '\t')
                    && span.link.as_deref().is_none_or(text::is_safe_link_target)
            }),
            "unsafe content in a row: {:?}",
            row.spans
        );
        let rows = if row.width() > self.ctx.width {
            let soft = row.soft_wrap;
            let mut rows = soft_wrap_line(&row.spans, self.ctx.width);
            // The pieces of a row that continued on the next row still do.
            if let Some(last) = rows.last_mut() {
                last.soft_wrap = soft;
            }
            rows
        } else {
            vec![row]
        };
        let kind = self.kind;
        self.rows.extend(rows.into_iter().map(|row| LaidRow {
            row,
            leaf,
            kind,
            unit,
            settled,
        }));
    }

    /// The owed separator row, if any, settled like the leaf's first row.
    fn separator(&mut self, separator: Option<Vec<Span>>, leaf: usize, settled: bool) {
        if let Some(prefix) = separator {
            self.push(finish(prefix), leaf, 0, settled);
        }
    }

    fn blocks(&mut self, blocks: &[Block], in_item: bool) {
        let mut previous: Option<Kind> = None;
        for block in blocks {
            if let Some(previous) = previous {
                let blank = blank_line_before(self.input.text, block.start());
                if separated(previous, block.kind(), blank, in_item) {
                    self.pending_separator = Some(self.prefix(false));
                }
            }
            self.block(block);
            previous = Some(block.kind());
        }
    }

    fn block(&mut self, block: &Block) {
        match block {
            Block::Leaf(leaf) => self.leaf(leaf),
            Block::List { start, items, .. } => {
                let glyphs = self.ctx.caps.glyphs();
                for (index, item) in items.iter().enumerate() {
                    // Items sit tight, except after an item that ends in a
                    // block that has no bottom edge of its own.
                    let dense_end = index > 0
                        && items[index - 1].last().is_some_and(|block| {
                            matches!(block.kind(), Kind::Code | Kind::Table | Kind::Quote)
                        });
                    if dense_end {
                        self.pending_separator = Some(self.prefix(false));
                    }
                    let marker = match start {
                        // Numbered as `1.` (PLAN deviation D09), each item at
                        // its own width so a tenth item re-aligns nothing.
                        Some(first) => format!(" {}. ", first + index as u64),
                        None => format!(" {} ", glyphs.bullet),
                    };
                    let indent = " ".repeat(text::width(&marker));
                    let style = Style::fg(self.ctx.theme.separator);
                    self.frames.push(Frame {
                        first: vec![Span::styled(marker, style)],
                        rest: vec![Span::plain(indent)],
                        first_pending: true,
                    });
                    self.blocks(item, true);
                    self.frames.pop();
                }
            }
            Block::Quote { children, .. } => {
                let bar = format!("{} ", self.ctx.caps.glyphs().quote);
                let style = Style::fg(self.ctx.theme.thinking);
                self.frames.push(Frame {
                    first: vec![Span::styled(bar.clone(), style)],
                    rest: vec![Span::styled(bar, style)],
                    first_pending: false,
                });
                self.quote_depth += 1;
                self.blocks(children, false);
                self.quote_depth -= 1;
                self.frames.pop();
            }
        }
    }

    fn leaf(&mut self, leaf: &Leaf) {
        let separator = self.pending_separator.take();
        let (from_leaf, from_unit) = self.input.from;
        if leaf.id < from_leaf {
            self.markers_shown();
            return;
        }
        let unit = if leaf.id == from_leaf { from_unit } else { 0 };
        let separator = if unit == 0 { separator } else { None };
        let open = self.input.open_leaf == Some(leaf.id);
        self.kind = Kind::of(&leaf.kind);
        let total = match &leaf.kind {
            LeafKind::Paragraph(inlines) => {
                let base = self.prose_style();
                self.prose(leaf, inlines, base, unit, separator, open.then_some(leaf))
            }
            LeafKind::Heading { level, inlines } => {
                let mut base = Style::fg(self.ctx.theme.heading);
                if *level <= 3 {
                    base = base.attr(Attrs::BOLD);
                }
                self.whole_prose(leaf, inlines, base, unit, separator, open)
            }
            LeafKind::Html(inlines) => {
                let base = self.prose_style();
                self.whole_prose(leaf, inlines, base, unit, separator, open)
            }
            LeafKind::Code { lang, text } => {
                self.code(leaf.id, lang.as_deref(), text, unit, separator)
            }
            LeafKind::Rule => {
                if unit == 0 {
                    self.separator(separator, leaf.id, true);
                    let mut spans = self.prefix(true);
                    let room = self.ctx.width.saturating_sub(spans_width(&spans));
                    let rule: String =
                        std::iter::repeat_n(self.ctx.caps.glyphs().rule, room).collect();
                    spans.push(Span::styled(rule, Style::fg(self.ctx.theme.separator)));
                    self.push(finish(spans), leaf.id, 0, true);
                }
                1
            }
            LeafKind::Table { aligns, head, rows } => {
                if unit == 0 {
                    self.separator(separator, leaf.id, !open);
                    self.table(leaf.id, aligns, head, rows, !open);
                }
                1
            }
            LeafKind::Empty => {
                if unit == 0 {
                    self.separator(separator, leaf.id, !open);
                    let row = finish(self.prefix(true));
                    self.push(row, leaf.id, 0, !open);
                }
                1
            }
        };
        self.markers_shown();
        self.end = (leaf.id, total);
        self.end_kind = Some(self.kind);
        if leaf.id == from_leaf {
            self.at_mark = Some((self.kind, total));
        }
    }

    /// Paragraphs, headings and raw HTML. `open` is the leaf when it is an
    /// open paragraph, whose rows settle early (PLAN section 4.5,
    /// improvement 1). Returns the leaf's unit count (its atoms).
    fn prose(
        &mut self,
        leaf: &Leaf,
        inlines: &Inlines,
        base: Style,
        unit: usize,
        separator: Option<Vec<Span>>,
        open: Option<&Leaf>,
    ) -> usize {
        let atoms = atoms(inlines, base, &self.look);
        if unit >= atoms.len() {
            return atoms.len();
        }
        let first_prefix = self.prefix(unit == 0);
        let rest_prefix = self.prefix(false);
        let wrapped = wrap(&atoms[unit..], &first_prefix, &rest_prefix, self.ctx.width);

        let limit = open.map_or(usize::MAX, |leaf| self.settle_limit(leaf, inlines));
        let mut settled: Vec<bool> = Vec::with_capacity(wrapped.len());
        // Furthest source end over the atoms folded in so far.
        let mut reach = 0;
        let mut folded = unit;
        for index in 0..wrapped.len() {
            let is_settled = match wrapped.get(index + 1) {
                // A row is final once every atom on it, and the atom that did
                // not fit after it, are final.
                Some(&(_, next)) => {
                    let next = unit + next;
                    for atom in &atoms[folded..=next] {
                        reach = reach.max(atom.src_end);
                    }
                    folded = next + 1;
                    open.is_none() || reach <= limit
                }
                // The last row can still grow.
                None => open.is_none(),
            };
            settled.push(is_settled);
        }
        // A soft-wrapped row and the rows that continue it go together.
        for index in (0..wrapped.len().saturating_sub(1)).rev() {
            if wrapped[index].0.soft_wrap {
                settled[index] = settled[index] && settled[index + 1];
            }
        }
        let first_settled = settled.first().copied().unwrap_or(false);
        self.separator(separator, leaf.id, first_settled);
        for ((row, atom), is_settled) in wrapped.into_iter().zip(settled) {
            self.push(row, leaf.id, unit + atom, is_settled);
        }
        atoms.len()
    }

    /// Prose that settles only as a whole (a heading whose line is still
    /// incomplete, raw HTML before its end).
    fn whole_prose(
        &mut self,
        leaf: &Leaf,
        inlines: &Inlines,
        base: Style,
        unit: usize,
        separator: Option<Vec<Span>>,
        open: bool,
    ) -> usize {
        let before = self.rows.len();
        let total = self.prose(leaf, inlines, base, unit, separator, None);
        for row in &mut self.rows[before..] {
            row.settled = !open;
        }
        total
    }

    /// The source offset rows of an open paragraph must end before to be
    /// settled: the earliest unresolved inline opener; the start of the last
    /// line when it holds a `|` (a table header row is recognized only once
    /// the line after it arrives); the start of the last word when it can
    /// still change (an incomplete line's, or one ending in a backslash,
    /// which is literal at the end of a paragraph and a hard break once a
    /// line follows). Then any styled span across the limit is pulled back.
    fn settle_limit(&self, leaf: &Leaf, inlines: &Inlines) -> usize {
        let text = self.input.text;
        let mut limit = first_opener(text, inlines);
        if self.input.partial {
            limit = limit.min(incomplete_end_limit(text));
        }
        let content_end = leaf.range.end.min(text.len());
        let body = text[..content_end].trim_end_matches('\n');
        let last_line = line_start(text, body.len());
        if text[last_line..body.len()].contains('|') {
            limit = limit.min(last_line);
        }
        if (body.len() - body.trim_end_matches('\\').len()) % 2 == 1 {
            limit = limit.min(body.trim_end_matches(|c: char| !c.is_whitespace()).len());
        }
        pull_back(inlines, limit)
    }

    /// A fenced or indented code block: a label row, then each line as its
    /// own logical line, flush-left and soft-wrapped (PLAN deviation D08).
    /// Complete lines settle one by one (improvement 2), but only once they
    /// can be highlighted, so live and replayed output match.
    fn code(
        &mut self,
        leaf: usize,
        lang: Option<&str>,
        code: &str,
        unit: usize,
        separator: Option<Vec<Span>>,
    ) -> usize {
        let mut lines: Vec<&str> = code.split('\n').collect();
        let complete = if code.ends_with('\n') {
            lines.pop();
            lines.len()
        } else {
            lines.len() - 1
        };
        if code.is_empty() {
            lines.clear();
        }
        let ready = self.ctx.highlighter.ready();
        if lang.is_some() && !ready {
            *self.wants_highlighter = true;
        }
        let lines_settle = lang.is_none() || ready;

        if unit == 0 {
            self.separator(separator, leaf, true);
            if self.frames.iter().any(|frame| frame.first_pending) {
                // The block opens a list item: the marker gets a row of its
                // own, since code does not take the item's indent.
                let marker = finish(self.prefix(true));
                self.push(marker, leaf, 0, true);
            }
            let label = lang.unwrap_or("code");
            let (label, _) = text::prefix_fitting(label, self.ctx.width);
            let style = Style::fg(self.ctx.theme.separator);
            self.push(
                Row::from_spans(vec![Span::styled(label, style)]),
                leaf,
                0,
                true,
            );
        }

        if let Some(lang) = lang
            && ready
        {
            self.cache.extend(self.ctx, leaf, lang, &lines, complete);
        }
        let plain = Style::fg(self.ctx.theme.diagnostic);
        for (index, line) in lines.iter().enumerate().skip(unit.saturating_sub(1)) {
            let cached = lang.and_then(|_| self.cache.line(leaf, index));
            debug_assert!(
                cached.is_none_or(|spans| spans
                    .iter()
                    .map(|span| span.text.as_str())
                    .collect::<String>()
                    == *line),
                "the highlight cache holds another line {index} for leaf {leaf}"
            );
            let spans = cached.map_or_else(|| vec![Span::styled(*line, plain)], <[_]>::to_vec);
            let settled = index < complete && lines_settle;
            // Trailing whitespace of a code line is invisible; dropping it
            // keeps the no-trailing-spaces rule (D07) for code too.
            let spans = finish(expand_tabs(spans)).spans;
            for row in soft_wrap_line(&spans, self.ctx.width) {
                self.push(row, leaf, index + 1, settled);
            }
        }
        1 + complete
    }

    fn table(
        &mut self,
        leaf: usize,
        aligns: &[Alignment],
        head: &[Inlines],
        body: &[Vec<Inlines>],
        settled: bool,
    ) {
        let columns = aligns.len().max(head.len()).max(1);
        let header_style = Style::fg(self.ctx.theme.heading).attr(Attrs::BOLD);
        let base = self.prose_style();
        let cell_atoms = |cells: &[Inlines], style: Style, look: &Look<'_>| -> Vec<Vec<Atom>> {
            (0..columns)
                .map(|column| {
                    cells
                        .get(column)
                        .map_or_else(Vec::new, |cell| atoms(cell, style, look))
                })
                .collect()
        };
        let mut table: Vec<Vec<Vec<Atom>>> = vec![cell_atoms(head, header_style, &self.look)];
        table.extend(body.iter().map(|row| cell_atoms(row, base, &self.look)));

        let natural: Vec<usize> = (0..columns)
            .map(|column| {
                table
                    .iter()
                    .map(|row| line_width(&row[column]))
                    .max()
                    .unwrap_or(0)
            })
            .collect();
        let longest_word: Vec<usize> = (0..columns)
            .map(|column| {
                table
                    .iter()
                    .flat_map(|row| row[column].iter().map(|atom| atom.width))
                    .max()
                    .unwrap_or(0)
            })
            .collect();
        let indent = spans_width(&self.prefix(false));
        let gaps = 2 * (columns - 1);
        let target = self
            .ctx
            .width
            .saturating_sub(indent)
            .saturating_sub(gaps)
            .max(columns);
        let widths = fit_columns(&natural, &longest_word, target);

        let rule_style = Style::fg(self.ctx.theme.separator);
        for (row_index, row) in table.iter().enumerate() {
            let cells: Vec<Vec<Row>> = row
                .iter()
                .zip(&widths)
                .map(|(atoms, width)| {
                    wrap(atoms, &[], &[], *width)
                        .into_iter()
                        .map(|(row, _)| row)
                        .collect()
                })
                .collect();
            let height = cells.iter().map(Vec::len).max().unwrap_or(0).max(1);
            for line in 0..height {
                let mut spans = self.prefix(row_index == 0 && line == 0);
                for (column, cell) in cells.iter().enumerate() {
                    if column > 0 {
                        pad(&mut spans, 2);
                    }
                    let content = cell
                        .get(line)
                        .map_or_else(Vec::new, |row| row.spans.clone());
                    let room = widths[column].saturating_sub(spans_width(&content));
                    let (before, after) = match aligns.get(column) {
                        Some(Alignment::Right) => (room, 0),
                        Some(Alignment::Center) => (room / 2, room - room / 2),
                        _ => (0, room),
                    };
                    pad(&mut spans, before);
                    spans.extend(content);
                    pad(&mut spans, after);
                }
                self.push(finish(spans), leaf, 0, settled);
            }
            if row_index == 0 {
                let mut spans = self.prefix(false);
                let length = widths.iter().sum::<usize>() + gaps;
                let rule: String =
                    std::iter::repeat_n(self.ctx.caps.glyphs().rule, length).collect();
                spans.push(Span::styled(rule, rule_style));
                self.push(finish(spans), leaf, 0, settled);
            }
        }
    }
}
