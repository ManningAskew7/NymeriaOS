//! Markdown text to a small block tree.
//!
//! pulldown-cmark does the CommonMark work (containers, fences, emphasis).
//! Four of its behaviors would let a later line change rows that were
//! already final, so they are neutralized here, the same way for live and
//! replayed rendering:
//!
//! - Setext headings: a `===` or `---` line under a paragraph turns the
//!   paragraph into a heading. Such a heading is rendered as the paragraph it
//!   was, followed by a rule (three or more `-`) or with the underline as
//!   paragraph text (PLAN deviation D24).
//! - Reference definitions: a definition anywhere resolves `[label]` links
//!   anywhere, including earlier ones. Definitions are escaped into paragraph
//!   text, one per row, so a reference never resolves and the URL stays
//!   visible.
//! - Lazy table rows (GFM): a line without `|` after a table becomes a table
//!   row and keeps the table open until a blank line. A blank line is
//!   inserted before such a line, so a table ends at its first non-table
//!   line, as it does today.
//! - Table headers without a leading `|` (deviation D43): the first line of
//!   a paragraph becomes a header when a `|` arrives later in it and a
//!   delimiter row follows, after its rows may have settled as prose. Its
//!   first `|` is escaped, so the header and delimiter cell counts differ and
//!   it stays paragraph text. Only a header that starts with `|` makes a
//!   table, and such a line is never judged before it completes.
//!
//! Character references decode after `push` sanitized the source, so the
//! text they produce is sanitized here, where it enters the tree.

use std::ops::Range;
use std::sync::Arc;

use nym_core::text;
use pulldown_cmark::{
    Alignment, CodeBlockKind, Event, HeadingLevel, LinkType, Options, Parser, Tag, TagEnd,
};

fn options() -> Options {
    Options::ENABLE_TABLES | Options::ENABLE_STRIKETHROUGH
}

/// A parsed document: blocks in order, leaves numbered in document order.
pub(crate) struct Doc {
    pub blocks: Vec<Block>,
}

impl Doc {
    /// The id of the leaf a later line could still change. When `text` ends
    /// in an incomplete line, that is the last leaf, whatever it is (the line
    /// belongs to it). Otherwise it is the last leaf if it is not closed by
    /// its own syntax and no line follows it (any following line, even a
    /// blank one, ends it).
    pub fn open_leaf(&self, text: &str, partial: bool) -> Option<usize> {
        let leaf = last_leaf(&self.blocks)?;
        if partial {
            return Some(leaf.id);
        }
        let end = leaf.range.end.min(text.len());
        let line_end = if end > 0 && text.as_bytes()[end - 1] == b'\n' {
            end
        } else {
            text[end..].find('\n').map_or(text.len(), |at| end + at + 1)
        };
        (!leaf.closed && line_end >= text.len()).then_some(leaf.id)
    }
}

fn last_leaf(blocks: &[Block]) -> Option<&Leaf> {
    match blocks.last()? {
        Block::Leaf(leaf) => Some(leaf),
        Block::List { items, .. } => last_leaf(items.last()?),
        Block::Quote { children, .. } => last_leaf(children),
    }
}

pub(crate) enum Block {
    Leaf(Leaf),
    List {
        start: Option<u64>,
        items: Vec<Vec<Block>>,
        range: Range<usize>,
    },
    Quote {
        children: Vec<Block>,
        range: Range<usize>,
    },
}

/// A block that holds content rather than other blocks. Leaves are the unit
/// of commit decisions: at most one (the last) can still change.
pub(crate) struct Leaf {
    pub id: usize,
    pub range: Range<usize>,
    pub kind: LeafKind,
    /// Complete as soon as it exists, whatever follows (headings, rules).
    pub closed: bool,
}

pub(crate) enum LeafKind {
    Paragraph(Inlines),
    Heading {
        level: u8,
        inlines: Inlines,
    },
    Code {
        lang: Option<String>,
        text: String,
    },
    Rule,
    Table {
        aligns: Vec<Alignment>,
        head: Vec<Inlines>,
        rows: Vec<Vec<Inlines>>,
    },
    Html(Inlines),
    /// A list item or quote with nothing in it (yet).
    Empty,
}

/// The kind of a block, for the spacing rules between siblings and the
/// stream's check that a handed-out leaf never changes kind.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Kind {
    Paragraph,
    Heading,
    Code,
    Rule,
    Table,
    Html,
    Empty,
    List,
    Quote,
}

impl Kind {
    pub fn of(leaf: &LeafKind) -> Self {
        match leaf {
            LeafKind::Paragraph(_) => Self::Paragraph,
            LeafKind::Heading { .. } => Self::Heading,
            LeafKind::Code { .. } => Self::Code,
            LeafKind::Rule => Self::Rule,
            LeafKind::Table { .. } => Self::Table,
            LeafKind::Html(_) => Self::Html,
            LeafKind::Empty => Self::Empty,
        }
    }
}

impl Block {
    pub fn kind(&self) -> Kind {
        match self {
            Self::Leaf(leaf) => Kind::of(&leaf.kind),
            Self::List { .. } => Kind::List,
            Self::Quote { .. } => Kind::Quote,
        }
    }

    pub fn start(&self) -> usize {
        match self {
            Self::Leaf(leaf) => leaf.range.start,
            Self::List { range, .. } | Self::Quote { range, .. } => range.start,
        }
    }
}

/// Inline content of a paragraph, heading, table cell or HTML block.
#[derive(Default)]
pub(crate) struct Inlines {
    pub items: Vec<Inline>,
    /// Source ranges of literal text, scanned for openers that a later line
    /// could still close.
    pub literal: Vec<Range<usize>>,
    /// Source ranges of resolved emphasis, strong, strikethrough, link and
    /// image spans.
    pub resolved: Vec<Range<usize>>,
    /// Source ranges that bracket matching skips whole: code spans, inline
    /// HTML, and resolved links and images (a destination can hold a `]`).
    pub atomic: Vec<Range<usize>>,
}

pub(crate) enum Inline {
    Text {
        text: String,
        style: InlineStyle,
        src: Range<usize>,
        /// `text` is exactly the source slice, so byte offsets map 1:1.
        exact: bool,
    },
    Soft,
    Hard,
    /// The end of a link or image. Without terminal hyperlinks the target is
    /// shown after the link text unless the text already is the target.
    LinkEnd {
        dest: Arc<str>,
        text_is_dest: bool,
        src_end: usize,
    },
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) struct InlineStyle {
    pub bold: bool,
    pub italic: bool,
    pub strike: bool,
    pub code: bool,
    pub link: Option<Arc<str>>,
}

/// Applies the reference-definition and lazy-table-row neutralizations (see
/// the module docs). A pure function of `src`, so live and replayed
/// rendering transform identically.
pub(crate) fn prepare(src: &str) -> String {
    let mut text = src.to_owned();
    // An edit can change how later lines parse (an inserted blank line
    // reveals a definition a paragraph hid; an escaped header's paragraph
    // absorbs the lines after it), so rounds repeat until a parse shows
    // nothing to fix. Every edit retires a distinct construct of the source
    // (a definition, a lazy row, a header pipe), which bounds the rounds.
    for _ in 0..=src.len() {
        let edits = neutralizing_edits(&text);
        if edits.is_empty() {
            break;
        }
        for (at, insert) in edits.into_iter().rev() {
            text.insert_str(at, insert);
        }
    }
    text
}

fn neutralizing_edits(text: &str) -> Vec<(usize, &'static str)> {
    let parser = Parser::new_ext(text, options());
    let mut defs: Vec<Range<usize>> = parser
        .reference_definitions()
        .iter()
        .map(|(_, def)| def.span.clone())
        .collect();
    defs.sort_by_key(|span| span.start);

    // The container markers in front of a line (quote bars; a list marker
    // counts too, since only the item's first line carries it).
    let container = |at: usize| -> String {
        text[line_start(text, at)..at]
            .chars()
            .filter(|c| !matches!(c, ' ' | '\t'))
            .collect()
    };
    let mut edits = Vec::new();
    let mut previous: Option<(usize, String)> = None;
    for def in defs {
        let Some(bracket) = text[def.clone()].find('[').map(|at| def.start + at) else {
            continue;
        };
        // Consecutive definitions would join into one paragraph; a trailing
        // backslash on the previous line keeps one per row. Only within one
        // container: across containers the next line starts another block,
        // and the backslash would end a paragraph as literal text.
        if let Some((end, before)) = &previous
            && text[*end..bracket].starts_with('\n')
            && text[end + 1..bracket]
                .bytes()
                .all(|b| matches!(b, b' ' | b'\t' | b'>'))
            && *before == container(bracket)
        {
            edits.push((*end, "\\"));
        }
        edits.push((bracket, "\\"));
        previous = Some((def.end, container(bracket)));
    }

    // Inserting a blank line and escaping a header change how every later
    // line parses: an edit computed on this parse could land somewhere the
    // final parse makes literal (a header escape inside an indented code
    // block, shown as a backslash). So a round applies only the first such
    // edit, with the definition edits before it, and leaves the rest to the
    // next round's parse. Definition edits batch safely: they only ever turn
    // lines into paragraph text, where an escape or hard break is not shown.
    // Events come in source order, so the first found is the earliest.
    let mut structural = None;
    for (event, range) in parser.into_offset_iter() {
        match event {
            Event::Start(Tag::Table(_)) => {
                let line = &text[range.start..];
                let line = &line[..line.find('\n').unwrap_or(line.len())];
                if !line.trim_start().starts_with('|') {
                    let bytes = line.as_bytes();
                    if let Some(at) =
                        (0..bytes.len()).find(|&at| bytes[at] == b'|' && !escaped(bytes, at))
                    {
                        structural = Some((range.start + at, "\\"));
                        break;
                    }
                }
            }
            Event::Start(Tag::TableRow) if !text[range.clone()].contains('|') => {
                structural = Some((line_start(text, range.start), "\n"));
                break;
            }
            _ => {}
        }
    }
    edits.sort_by_key(|edit| edit.0);
    if let Some(first) = structural {
        edits.retain(|edit| edit.0 < first.0);
        edits.push(first);
    }
    edits
}

/// Whether the byte at `at` has an odd run of backslashes before it.
pub(super) fn escaped(bytes: &[u8], at: usize) -> bool {
    bytes[..at]
        .iter()
        .rev()
        .take_while(|b| **b == b'\\')
        .count()
        % 2
        == 1
}

pub(crate) fn line_start(text: &str, at: usize) -> usize {
    text[..at].rfind('\n').map_or(0, |nl| nl + 1)
}

/// Parses prepared text (see [`prepare`]) into blocks.
pub(crate) fn parse(text: &str) -> Doc {
    let mut builder = Builder {
        text,
        events: Parser::new_ext(text, options()).into_offset_iter(),
        leaves: 0,
    };
    Doc {
        blocks: builder.blocks(None, 0..0),
    }
}

struct Builder<'t> {
    text: &'t str,
    events: pulldown_cmark::OffsetIter<'t, pulldown_cmark::DefaultBrokenLinkCallback>,
    leaves: usize,
}

fn same_end(a: &TagEnd, b: &TagEnd) -> bool {
    std::mem::discriminant(a) == std::mem::discriminant(b)
}

impl<'t> Builder<'t> {
    fn leaf(&mut self, range: Range<usize>, kind: LeafKind, closed: bool) -> Block {
        let id = self.leaves;
        self.leaves += 1;
        Block::Leaf(Leaf {
            id,
            range,
            kind,
            closed,
        })
    }

    /// Blocks until the end tag `end` (the whole document when `None`).
    /// `container` is the range of the enclosing item or quote, used for an
    /// empty one's placeholder leaf.
    fn blocks(&mut self, end: Option<TagEnd>, container: Range<usize>) -> Vec<Block> {
        let mut out = Vec::new();
        // Inline content directly inside a tight list item, which has no
        // paragraph event around it.
        let mut loose: Option<InlineAcc> = None;
        while let Some((event, range)) = self.events.next() {
            if let Event::End(tag) = &event
                && end.as_ref().is_some_and(|end| same_end(tag, end))
            {
                break;
            }
            if InlineAcc::is_inline(&event) {
                loose
                    .get_or_insert_with(InlineAcc::default)
                    .feed(self.text, event, range);
                continue;
            }
            if let Some(acc) = loose.take() {
                let (inlines, extent) = acc.finish();
                let block = self.leaf(extent, LeafKind::Paragraph(inlines), false);
                out.push(block);
            }
            match event {
                Event::Start(Tag::Paragraph) => {
                    let inlines = self.inlines(&TagEnd::Paragraph);
                    let block = self.leaf(range, LeafKind::Paragraph(inlines), false);
                    out.push(block);
                }
                Event::Start(Tag::Heading { level, .. }) => {
                    let inlines = self.inlines(&TagEnd::Heading(level));
                    self.heading(range, level, inlines, &mut out);
                }
                Event::Start(Tag::CodeBlock(kind)) => {
                    let lang = match kind {
                        CodeBlockKind::Fenced(info) => text::sanitize(&info)
                            .split_whitespace()
                            .next()
                            .map(str::to_owned),
                        CodeBlockKind::Indented => None,
                    };
                    let mut text = String::new();
                    for (event, _) in self.events.by_ref() {
                        match event {
                            Event::Text(chunk) => text.push_str(&chunk),
                            Event::End(TagEnd::CodeBlock) => break,
                            _ => {}
                        }
                    }
                    let block = self.leaf(range, LeafKind::Code { lang, text }, false);
                    out.push(block);
                }
                Event::Start(Tag::List(start)) => {
                    let items = self.items();
                    out.push(Block::List {
                        start,
                        items,
                        range,
                    });
                }
                Event::Start(Tag::BlockQuote(kind)) => {
                    let children = self.blocks(Some(TagEnd::BlockQuote(kind)), range.clone());
                    out.push(Block::Quote { children, range });
                }
                Event::Start(Tag::Table(aligns)) => {
                    let (head, rows) = self.table();
                    let block = self.leaf(range, LeafKind::Table { aligns, head, rows }, false);
                    out.push(block);
                }
                Event::Start(Tag::HtmlBlock) => {
                    let inlines = self.html_block(range.clone());
                    let block = self.leaf(range, LeafKind::Html(inlines), false);
                    out.push(block);
                }
                Event::Rule => {
                    let block = self.leaf(range, LeafKind::Rule, true);
                    out.push(block);
                }
                _ => {}
            }
        }
        if let Some(acc) = loose.take() {
            let (inlines, extent) = acc.finish();
            let block = self.leaf(extent, LeafKind::Paragraph(inlines), false);
            out.push(block);
        }
        if out.is_empty() && end.is_some() {
            let block = self.leaf(container, LeafKind::Empty, false);
            out.push(block);
        }
        out
    }

    fn items(&mut self) -> Vec<Vec<Block>> {
        let mut items = Vec::new();
        while let Some((event, range)) = self.events.next() {
            match event {
                Event::Start(Tag::Item) => items.push(self.blocks(Some(TagEnd::Item), range)),
                Event::End(TagEnd::List(_)) => break,
                _ => {}
            }
        }
        items
    }

    fn inlines(&mut self, end: &TagEnd) -> Inlines {
        let mut acc = InlineAcc::default();
        for (event, range) in self.events.by_ref() {
            if let Event::End(tag) = &event
                && same_end(tag, end)
            {
                break;
            }
            acc.feed(self.text, event, range);
        }
        acc.finish().0
    }

    fn heading(
        &mut self,
        range: Range<usize>,
        level: HeadingLevel,
        mut inlines: Inlines,
        out: &mut Vec<Block>,
    ) {
        let body = self.text[range.clone()].trim_end_matches('\n');
        let Some(feed) = body.rfind('\n') else {
            let level = level as u8;
            let block = self.leaf(range, LeafKind::Heading { level, inlines }, true);
            out.push(block);
            return;
        };
        // A setext heading: render the paragraph it was (deviation D24).
        let line_at = range.start + feed + 1;
        let line = &body[feed + 1..];
        let lead = line.len() - line.trim_start_matches([' ', '\t', '>']).len();
        let underline = line[lead..].trim_end();
        let is_rule = underline.starts_with('-') && underline.len() >= 3;
        if !is_rule {
            let at = line_at + lead;
            inlines.items.push(Inline::Soft);
            inlines.items.push(Inline::Text {
                text: underline.to_owned(),
                style: InlineStyle::default(),
                src: at..at + underline.len(),
                exact: true,
            });
        }
        let paragraph = self.leaf(range.start..line_at, LeafKind::Paragraph(inlines), true);
        out.push(paragraph);
        if is_rule {
            let rule = self.leaf(line_at..range.end, LeafKind::Rule, true);
            out.push(rule);
        }
    }

    fn table(&mut self) -> (Vec<Inlines>, Vec<Vec<Inlines>>) {
        let mut head = Vec::new();
        let mut rows: Vec<Vec<Inlines>> = Vec::new();
        let mut in_head = false;
        while let Some((event, _)) = self.events.next() {
            match event {
                Event::Start(Tag::TableHead) => in_head = true,
                Event::End(TagEnd::TableHead) => in_head = false,
                Event::Start(Tag::TableRow) => rows.push(Vec::new()),
                Event::Start(Tag::TableCell) => {
                    let cell = self.inlines(&TagEnd::TableCell);
                    if in_head {
                        head.push(cell);
                    } else if let Some(row) = rows.last_mut() {
                        row.push(cell);
                    }
                }
                Event::End(TagEnd::Table) => break,
                _ => {}
            }
        }
        (head, rows)
    }

    /// Raw HTML is shown as text, one source line per row.
    fn html_block(&mut self, range: Range<usize>) -> Inlines {
        let mut raw = String::new();
        for (event, _) in self.events.by_ref() {
            match event {
                Event::Html(chunk) | Event::Text(chunk) => raw.push_str(&chunk),
                Event::End(TagEnd::HtmlBlock) => break,
                _ => {}
            }
        }
        let mut inlines = Inlines::default();
        for (index, line) in raw.trim_end_matches('\n').split('\n').enumerate() {
            if index > 0 {
                inlines.items.push(Inline::Hard);
            }
            inlines.items.push(Inline::Text {
                text: line.to_owned(),
                style: InlineStyle::default(),
                src: range.clone(),
                exact: false,
            });
        }
        inlines
    }
}

/// Collects inline events into [`Inlines`], tracking the open styles.
#[derive(Default)]
struct InlineAcc {
    inlines: Inlines,
    bold: u16,
    italic: u16,
    strike: u16,
    links: Vec<LinkFrame>,
    extent: Option<Range<usize>>,
}

struct LinkFrame {
    dest: Arc<str>,
    autolink: bool,
    text: String,
}

impl InlineAcc {
    fn is_inline(event: &Event<'_>) -> bool {
        match event {
            Event::Text(_)
            | Event::Code(_)
            | Event::SoftBreak
            | Event::HardBreak
            | Event::InlineHtml(_) => true,
            Event::Start(tag) => matches!(
                tag,
                Tag::Emphasis
                    | Tag::Strong
                    | Tag::Strikethrough
                    | Tag::Link { .. }
                    | Tag::Image { .. }
            ),
            Event::End(tag) => matches!(
                tag,
                TagEnd::Emphasis
                    | TagEnd::Strong
                    | TagEnd::Strikethrough
                    | TagEnd::Link
                    | TagEnd::Image
            ),
            _ => false,
        }
    }

    fn style(&self) -> InlineStyle {
        InlineStyle {
            bold: self.bold > 0,
            italic: self.italic > 0,
            strike: self.strike > 0,
            code: false,
            link: self.links.last().map(|link| link.dest.clone()),
        }
    }

    /// Every piece of inline text goes through here, sanitized.
    fn text(&mut self, source: &str, decoded: &str, style: InlineStyle, src: Range<usize>) {
        let text = text::sanitize(decoded).into_owned();
        let exact = source.get(src.clone()) == Some(text.as_str());
        for link in &mut self.links {
            link.text.push_str(&text);
        }
        self.inlines.items.push(Inline::Text {
            text,
            style,
            src,
            exact,
        });
    }

    fn feed(&mut self, source: &str, event: Event<'_>, range: Range<usize>) {
        self.extent = Some(match self.extent.take() {
            Some(extent) => extent.start.min(range.start)..extent.end.max(range.end),
            None => range.clone(),
        });
        match event {
            Event::Text(text) => {
                self.inlines.literal.push(range.clone());
                self.text(source, &text, self.style(), range);
            }
            Event::Code(text) => {
                self.inlines.atomic.push(range.clone());
                let style = InlineStyle {
                    code: true,
                    ..self.style()
                };
                // Offsets inside a code span need not be exact (it never is,
                // its backticks are outside the text): an unresolved opener
                // is never inside one, so its atoms all fall on one side.
                self.text(source, &text, style, range);
            }
            Event::InlineHtml(html) => {
                self.inlines.atomic.push(range.clone());
                let tag: String = html.chars().filter(|c| !c.is_whitespace()).collect();
                if matches!(tag.to_ascii_lowercase().as_str(), "<br>" | "<br/>") {
                    self.inlines.items.push(Inline::Hard);
                } else {
                    self.text(source, &html, self.style(), range);
                }
            }
            Event::SoftBreak => self.inlines.items.push(Inline::Soft),
            Event::HardBreak => self.inlines.items.push(Inline::Hard),
            Event::Start(Tag::Emphasis) => {
                self.italic += 1;
                self.inlines.resolved.push(range);
            }
            Event::Start(Tag::Strong) => {
                self.bold += 1;
                self.inlines.resolved.push(range);
            }
            Event::Start(Tag::Strikethrough) => {
                self.strike += 1;
                self.inlines.resolved.push(range);
            }
            Event::Start(Tag::Link {
                link_type,
                dest_url,
                ..
            })
            | Event::Start(Tag::Image {
                link_type,
                dest_url,
                ..
            }) => {
                self.inlines.atomic.push(range.clone());
                self.inlines.resolved.push(range);
                let dest_url = text::sanitize(&dest_url);
                let dest: Arc<str> = if link_type == LinkType::Email {
                    format!("mailto:{dest_url}").into()
                } else {
                    dest_url.as_ref().into()
                };
                self.links.push(LinkFrame {
                    dest,
                    autolink: matches!(link_type, LinkType::Autolink | LinkType::Email),
                    text: String::new(),
                });
            }
            Event::End(TagEnd::Emphasis) => self.italic = self.italic.saturating_sub(1),
            Event::End(TagEnd::Strong) => self.bold = self.bold.saturating_sub(1),
            Event::End(TagEnd::Strikethrough) => self.strike = self.strike.saturating_sub(1),
            Event::End(TagEnd::Link | TagEnd::Image) => {
                if let Some(link) = self.links.pop() {
                    let text_is_dest = link.autolink || link.text == *link.dest;
                    self.inlines.items.push(Inline::LinkEnd {
                        dest: link.dest,
                        text_is_dest,
                        src_end: range.end,
                    });
                }
            }
            _ => {}
        }
    }

    fn finish(self) -> (Inlines, Range<usize>) {
        (self.inlines, self.extent.unwrap_or(0..0))
    }
}
