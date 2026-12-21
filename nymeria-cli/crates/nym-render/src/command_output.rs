//! A command's output in the transcript's command voice: the Python client's
//! `rendering/command_output.py` (`RichConsoleCommandOutputSink`), with the
//! differences in deviation D90.
//!
//! Command bodies are line oriented: `label   value` rows aligned with
//! spaces, authored line breaks. Markdown would join those lines, so the
//! default is to keep every line as written (inline styling only, in the
//! two-column gutter, wrapped inside it). A fenced block is its body, each
//! line as written with no styling at all, and no marker rows: a fence
//! here quotes a payload or a table of rows (`/details`, `/doctor`), and
//! starts wherever a line opens one that a closing fence (no info string)
//! follows; a lone line of backticks or tildes, an underline, is text.
//! Only blocks whose layout markdown
//! keeps by construction go through the markdown renderer: tables and
//! rules, and headings and lists that hold no aligned text.
//!
//! The outcome is a glyph in the gutter: the `**Error:**`, `**Done.**` and
//! `**Warning:**` the server opens a result with become `✗`, `✓` and `!`
//! (the artifact wins; the level is the fallback for error and warning),
//! and the first line follows the glyph.

use nym_core::row::{Attrs, Row, Span, Style};
use nym_core::state::CommandLevel;
use nym_core::text;

use crate::markdown::{MarkdownStream, RenderCtx};
use crate::plain::{fit_row, wrap_ranges};
use crate::theme::Theme;

/// The output of a command, without the blank row that ends an exchange.
/// Blank output draws nothing, unless it carried a glyph: then the glyph
/// shows with its word (`✓ Done.`), so a command echoed above never stands
/// without an outcome.
pub(crate) fn output_rows(markdown: &str, level: CommandLevel, ctx: &RenderCtx<'_>) -> Vec<Row> {
    let mut rows = Vec::new();
    let source = text::sanitize(markdown);
    let (signal, content) = pop_level_signal(&source, level);
    let mut previous = None;
    let mut rest = content;
    if let Some(signal) = signal {
        let (first, after) = match content.split_once('\n') {
            Some((first, after)) => (first, after),
            None if content.trim().is_empty() => (signal.word(), ""),
            None => (content, ""),
        };
        rows.extend(glyph_rows(first, signal, ctx));
        previous = Some(Previous {
            kind: classify(&[first]),
            trailing_blanks: 0,
        });
        rest = after;
    }
    for block in split_blocks(rest) {
        let verbatim = renders_verbatim(&block);
        let kind = if verbatim {
            Kind::Paragraph
        } else {
            block.kind
        };
        if separated(previous, kind, block.leading_blanks) {
            rows.push(Row::blank());
        }
        if kind == Kind::Code {
            for line in fence_body(&block.lines) {
                rows.extend(gutter_rows(
                    Span::plain("  "),
                    vec![Span::plain(*line)],
                    ctx.width,
                ));
            }
        } else if verbatim {
            for line in &block.lines {
                rows.extend(verbatim_rows(line, ctx));
            }
        } else {
            let mut stream = MarkdownStream::new();
            stream.push(&block.lines.join("\n"));
            stream.flush();
            let (committed, live) = stream.frame(ctx);
            rows.extend(committed);
            rows.extend(live);
        }
        previous = Some(Previous {
            kind,
            trailing_blanks: block.trailing_blanks,
        });
    }
    rows
}

/// A fenced block's lines without its opening and closing fences.
fn fence_body<'a>(lines: &'a [&'a str]) -> &'a [&'a str] {
    lines
        .get(1..lines.len().saturating_sub(1))
        .unwrap_or_default()
}

/// The glyph a result opens with.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Signal {
    Done,
    Error,
    Warning,
}

impl Signal {
    fn glyph(self, unicode: bool) -> &'static str {
        match (self, unicode) {
            (Self::Done, true) => "✓",
            (Self::Error, true) => "✗",
            (Self::Done, false) => "+",
            (Self::Error, false) => "x",
            (Self::Warning, _) => "!",
        }
    }

    /// The word the glyph replaced, shown when nothing else is said.
    fn word(self) -> &'static str {
        match self {
            Self::Done => "Done.",
            Self::Error => "Error.",
            Self::Warning => "Warning.",
        }
    }

    fn color(self, theme: &Theme) -> nym_core::row::Color {
        match self {
            Self::Done => theme.success,
            Self::Error => theme.error,
            Self::Warning => theme.warning,
        }
    }
}

/// The server's boundary words become a glyph (artifact first: on a
/// current server artifact and level agree, and an older one sent a
/// `success` level for every readout, so a bare success level earns no
/// glyph). What follows starts at its first line that is not blank.
fn pop_level_signal(content: &str, level: CommandLevel) -> (Option<Signal>, &str) {
    for (artifact, signal) in [
        ("**Error:**", Signal::Error),
        ("**Done.**", Signal::Done),
        ("**Warning:**", Signal::Warning),
    ] {
        if let Some(rest) = content.strip_prefix(artifact) {
            return (Some(signal), rest.trim_start());
        }
    }
    let signal = match level {
        CommandLevel::Error => Some(Signal::Error),
        CommandLevel::Warning => Some(Signal::Warning),
        CommandLevel::Info | CommandLevel::Success => None,
    };
    let rest = match signal {
        Some(_) => skip_blank_lines(content),
        None => content,
    };
    (signal, rest)
}

fn skip_blank_lines(text: &str) -> &str {
    let mut rest = text;
    while let Some((line, after)) = rest.split_once('\n') {
        if !line.trim().is_empty() {
            break;
        }
        rest = after;
    }
    rest
}

/// The glyph in the gutter and the first line after it, wrapped inside the
/// gutter. A `### ` line shows as a heading; an error or warning line takes
/// its level's color, a success line keeps the normal colors (only its
/// glyph carries the accent).
fn glyph_rows(first: &str, signal: Signal, ctx: &RenderCtx<'_>) -> Vec<Row> {
    let theme = ctx.theme;
    let heading = first.strip_prefix("### ").map(str::trim);
    let mut spans = Vec::new();
    inline(heading.unwrap_or(first), Style::default(), ctx, &mut spans);
    for span in &mut spans {
        if heading.is_some() {
            span.style = Style {
                fg: theme.heading,
                attrs: span.style.attrs.with(Attrs::BOLD),
                ..span.style
            };
        } else if signal != Signal::Done {
            span.style.fg = signal.color(theme);
        }
    }
    let lead = Span::styled(
        format!("{} ", signal.glyph(ctx.caps.unicode)),
        Style::fg(signal.color(theme)),
    );
    gutter_rows(lead, spans, ctx.width)
}

/// One authored line kept as written: inline styling only, tabs to stops of
/// eight, wrapped inside the gutter.
fn verbatim_rows(line: &str, ctx: &RenderCtx<'_>) -> Vec<Row> {
    let mut spans = Vec::new();
    inline(line, Style::default(), ctx, &mut spans);
    gutter_rows(Span::plain("  "), spans, ctx.width)
}

/// `spans` wrapped at the width less two columns, `lead` before the first
/// row and two spaces before the others. A line with nothing to show is one
/// blank row.
fn gutter_rows(lead: Span, spans: Vec<Span>, width: usize) -> Vec<Row> {
    let width = width.max(1);
    let spans = expand_span_tabs(spans);
    let line: String = spans.iter().map(|span| span.text.as_str()).collect();
    let mut rows = Vec::new();
    for range in wrap_ranges(&line, width.saturating_sub(2).max(1)) {
        let first = rows.is_empty();
        let mut row = vec![if first {
            lead.clone()
        } else {
            Span::plain("  ")
        }];
        let mut at = 0;
        for span in &spans {
            let end = at + span.text.len();
            let (from, to) = (range.start.max(at), range.end.min(end));
            if from < to {
                row.push(Span {
                    text: span.text[from - at..to - at].to_owned(),
                    ..span.clone()
                });
            }
            at = end;
        }
        rows.push(fit_row(row, width));
    }
    if rows.is_empty() {
        rows.push(fit_row([lead], width));
    }
    rows
}

/// Tabs to spaces up to the next stop of eight columns, counted across the
/// spans from the start of the line.
fn expand_span_tabs(spans: Vec<Span>) -> Vec<Span> {
    if !spans.iter().any(|span| span.text.contains('\t')) {
        return spans;
    }
    let mut column = 0;
    spans
        .into_iter()
        .map(|span| {
            let mut out = String::with_capacity(span.text.len());
            for grapheme in text::graphemes(&span.text) {
                if grapheme == "\t" {
                    let pad = 8 - column % 8;
                    out.extend(std::iter::repeat_n(' ', pad));
                    column += pad;
                } else {
                    out.push_str(grapheme);
                    column += text::width(grapheme);
                }
            }
            Span { text: out, ..span }
        })
        .collect()
}

// ----- inline styling of one line ---------------------------------------- //

/// One line's inline markdown as spans, the Python client's
/// `render_inline_rich`: `**bold**` and `__bold__`, `*italic*` and
/// `_italic_`, `` `code` `` (its text taken as written), `[text](url)` shown
/// as its text and `<https://...>` as its address. Anything else, unclosed
/// markers included, is text.
fn inline(line: &str, base: Style, ctx: &RenderCtx<'_>, out: &mut Vec<Span>) {
    let chars: Vec<(usize, char)> = line.char_indices().collect();
    let byte = |index: usize| chars.get(index).map_or(line.len(), |(at, _)| *at);
    let mut plain_from = 0;
    let mut index = 0;
    let flush = |out: &mut Vec<Span>, from: usize, to: usize| {
        if from < to {
            push(out, &line[byte(from)..byte(to)], base);
        }
    };
    while index < chars.len() {
        let c = chars[index].1;
        let found = match c {
            '`' => find_char(&chars, index + 1, '`').map(|close| {
                let code = Style {
                    fg: ctx.theme.code_inline,
                    ..base
                };
                (
                    close + 1,
                    Piece::Literal(byte(index + 1), byte(close), code),
                )
            }),
            '!' if chars.get(index + 1).is_some_and(|(_, next)| *next == '[') => {
                link(&chars, index + 1)
                    .map(|(end, text)| (end, Piece::Nested(byte(text.0), byte(text.1), base)))
            }
            '[' => link(&chars, index)
                .map(|(end, text)| (end, Piece::Nested(byte(text.0), byte(text.1), base))),
            '<' => autolink(&chars, index)
                .map(|end| (end + 1, Piece::Literal(byte(index + 1), byte(end), base))),
            // The text between the markers is at least one character.
            '*' | '_' if chars.get(index + 1).is_some_and(|(_, next)| *next == c) => {
                find_pair(&chars, index + 3, c).map(|close| {
                    let bold = base.attr(Attrs::BOLD);
                    (close + 2, Piece::Nested(byte(index + 2), byte(close), bold))
                })
            }
            '*' | '_' => italic(&chars, index).map(|close| {
                let italic = base.attr(Attrs::ITALIC);
                (
                    close + 1,
                    Piece::Nested(byte(index + 1), byte(close), italic),
                )
            }),
            _ => None,
        };
        match found {
            Some((end, piece)) => {
                flush(out, plain_from, index);
                match piece {
                    Piece::Literal(from, to, style) => push(out, &line[from..to], style),
                    Piece::Nested(from, to, style) => inline(&line[from..to], style, ctx, out),
                }
                index = end;
                plain_from = end;
            }
            None => index += 1,
        }
    }
    flush(out, plain_from, chars.len());
}

/// A marked part of a line: its byte range and style, taken as written or
/// read again for markup inside it.
enum Piece {
    Literal(usize, usize, Style),
    Nested(usize, usize, Style),
}

fn push(out: &mut Vec<Span>, piece: &str, style: Style) {
    if piece.is_empty() {
        return;
    }
    match out.last_mut() {
        Some(last) if last.style == style && last.link.is_none() => last.text.push_str(piece),
        _ => out.push(Span::styled(piece, style)),
    }
}

fn find_char(chars: &[(usize, char)], from: usize, wanted: char) -> Option<usize> {
    (from..chars.len()).find(|at| chars[*at].1 == wanted)
}

/// The first doubled `c` starting at or after `from`.
fn find_pair(chars: &[(usize, char)], from: usize, c: char) -> Option<usize> {
    (from..chars.len().saturating_sub(1)).find(|at| chars[*at].1 == c && chars[*at + 1].1 == c)
}

fn is_word(c: char) -> bool {
    c.is_alphanumeric() || c == '_'
}

/// The closer of an italic opener at `at`: the opener follows no word
/// character and precedes no space, the closer follows no space and
/// precedes no word character (`(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)`).
fn italic(chars: &[(usize, char)], at: usize) -> Option<usize> {
    let marker = chars[at].1;
    if at > 0 && is_word(chars[at - 1].1) {
        return None;
    }
    if chars
        .get(at + 1)
        .is_none_or(|(_, next)| next.is_whitespace())
    {
        return None;
    }
    (at + 2..chars.len()).find(|close| {
        chars[*close].1 == marker
            && !chars[*close - 1].1.is_whitespace()
            && chars
                .get(*close + 1)
                .is_none_or(|(_, next)| !is_word(*next))
    })
}

/// `[text](target)` at `at`: the index after it and the text's character
/// range.
fn link(chars: &[(usize, char)], at: usize) -> Option<(usize, (usize, usize))> {
    let close = find_char(chars, at + 1, ']')?;
    if chars.get(close + 1).map(|(_, c)| *c) != Some('(') {
        return None;
    }
    let end = find_char(chars, close + 2, ')')?;
    (end > close + 2).then_some((end + 1, (at + 1, close)))
}

/// `<http://...>` or `<https://...>` at `at`: the index of its `>`.
fn autolink(chars: &[(usize, char)], at: usize) -> Option<usize> {
    let close = find_char(chars, at + 1, '>')?;
    let inner: String = chars[at + 1..close].iter().map(|(_, c)| *c).collect();
    let scheme = ["http://", "https://"]
        .iter()
        .find(|scheme| inner.starts_with(**scheme))?;
    (inner.len() > scheme.len()).then_some(close)
}

// ----- blocks ------------------------------------------------------------- //

/// What a block is, as the Python client's splitter and classifier read it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Paragraph,
    Heading,
    List,
    Quote,
    Code,
    Table,
    Rule,
}

struct Block<'a> {
    lines: Vec<&'a str>,
    kind: Kind,
    leading_blanks: usize,
    trailing_blanks: usize,
}

#[derive(Clone, Copy)]
struct Previous {
    /// As drawn: a block kept verbatim counts as a paragraph.
    kind: Kind,
    trailing_blanks: usize,
}

/// The blank row between two blocks, as the Python client's output shows
/// it (`should_print_markdown_separator` plus the blank rows Rich draws
/// itself before a table or a list and after a rule): none before the first
/// block or between two headings; one after a rule, before a table or a
/// list, where the source had a blank line, and after a dense block.
fn separated(previous: Option<Previous>, kind: Kind, leading_blanks: usize) -> bool {
    let Some(previous) = previous else {
        return false;
    };
    if previous.kind == Kind::Heading && kind == Kind::Heading {
        return false;
    }
    previous.kind == Kind::Rule
        || matches!(kind, Kind::Table | Kind::List)
        || previous.trailing_blanks > 0
        || leading_blanks > 0
        || matches!(previous.kind, Kind::Table | Kind::Code | Kind::List)
}

/// Tables and rules keep their layout in markdown; paragraphs and quotes
/// never go through it; headings and lists do unless a line holds aligned
/// text. A fence is drawn as its body, apart from both.
fn renders_verbatim(block: &Block<'_>) -> bool {
    match block.kind {
        Kind::Code | Kind::Table | Kind::Rule => false,
        Kind::Paragraph | Kind::Quote => true,
        Kind::Heading | Kind::List => block.lines.iter().any(|line| space_aligned(line)),
    }
}

/// A line that starts with white space, or has a run of two or more spaces
/// between two other characters (`\S {2,}\S`).
fn space_aligned(line: &str) -> bool {
    if line.starts_with(char::is_whitespace) && !line.trim().is_empty() {
        return true;
    }
    let chars: Vec<char> = line.chars().collect();
    let mut at = 0;
    while at < chars.len() {
        if chars[at].is_whitespace() {
            at += 1;
            continue;
        }
        let spaces = chars[at + 1..].iter().take_while(|c| **c == ' ').count();
        if spaces >= 2
            && chars
                .get(at + 1 + spaces)
                .is_some_and(|next| !next.is_whitespace())
        {
            return true;
        }
        at += 1 + spaces;
    }
    false
}

/// The output split into blocks the way the Python client's splitter cuts
/// complete text (`split_stable_markdown_blocks`): a fence to its closing
/// fence, a table to its last row, a heading or a rule alone, a list or a
/// quote to a blank line or a line that does not continue it, anything else
/// to a blank line. A fence that opens also ends the block before it, as in
/// CommonMark; one with no closing fence after it opens nothing (D90).
/// Blank lines between blocks are counted, never drawn as they are.
fn split_blocks(text: &str) -> Vec<Block<'_>> {
    let lines: Vec<&str> = text.split('\n').collect();
    let blank = |line: &str| line.trim().is_empty();
    let count_blanks = |from: usize| lines[from..].iter().take_while(|line| blank(line)).count();
    let opens = |index: usize| fence_close(&lines, index).is_some();
    let mut blocks = Vec::new();
    let mut at = 0;
    let mut leading = count_blanks(0);
    at += leading;
    while at < lines.len() {
        let first = lines[at];
        let fenced = fence_close(&lines, at);
        let end = if let Some(close) = fenced {
            close + 1
        } else if table_start(&lines[at..]) {
            at + 2
                + lines[at + 2..]
                    .iter()
                    .take_while(|line| pipe_row(line))
                    .count()
        } else if heading(first) || rule(first) {
            at + 1
        } else if list_item(first) || quote(first) {
            let continues = |index: usize| {
                let line = lines[index];
                !blank(line)
                    && !opens(index)
                    && (list_item(line) && list_item(first)
                        || quote(line) && quote(first)
                        || continuation(line))
            };
            at + 1
                + (at + 1..lines.len())
                    .take_while(|index| continues(*index))
                    .count()
        } else {
            at + 1
                + (at + 1..lines.len())
                    .take_while(|index| !blank(lines[*index]) && !opens(*index))
                    .count()
        };
        let trailing = count_blanks(end);
        let block = &lines[at..end];
        blocks.push(Block {
            kind: if fenced.is_some() {
                Kind::Code
            } else {
                classify(block)
            },
            lines: block.to_vec(),
            leading_blanks: leading,
            trailing_blanks: trailing,
        });
        leading = trailing;
        at = end + trailing;
    }
    blocks
}

/// What a block that is no fence is from its first lines. An indented
/// first line is text, not code (D90): commands indent to align.
fn classify(lines: &[&str]) -> Kind {
    let Some(first) = lines.first() else {
        return Kind::Paragraph;
    };
    if table_start(lines) {
        Kind::Table
    } else if heading(first) {
        Kind::Heading
    } else if rule(first) {
        Kind::Rule
    } else if list_item(first) {
        Kind::List
    } else if quote(first) {
        Kind::Quote
    } else {
        Kind::Paragraph
    }
}

/// What follows an indent of at most three white space characters.
fn indented_up_to_three(line: &str) -> Option<&str> {
    let rest = line.trim_start();
    (line[..line.len() - rest.len()].chars().count() <= 3).then_some(rest)
}

/// A fence line (`^\s*(```+|~~~+)`): its character and length.
fn fence(line: &str) -> Option<(char, usize)> {
    let rest = line.trim_start();
    let marker = rest.chars().next().filter(|c| matches!(c, '`' | '~'))?;
    let run = rest.chars().take_while(|c| *c == marker).count();
    (run >= 3).then_some((marker, run))
}

/// Where the fence that `lines[at]` opens closes: the next line of its
/// character, at least as long, with nothing after it (a closing fence
/// takes no info string). `None`: no fence opens there.
fn fence_close(lines: &[&str], at: usize) -> Option<usize> {
    let (marker, length) = fence(lines[at])?;
    (at + 1..lines.len()).find(|index| {
        let line = lines[*index];
        fence(line).is_some_and(|(close, run)| close == marker && run >= length)
            && line
                .trim_start()
                .trim_start_matches(marker)
                .trim()
                .is_empty()
    })
}

/// `^\s{0,3}#{1,6}\s+.+`
fn heading(line: &str) -> bool {
    let Some(rest) = indented_up_to_three(line) else {
        return false;
    };
    let hashes = rest.chars().take_while(|c| *c == '#').count();
    let after = &rest[hashes..];
    (1..=6).contains(&hashes)
        && after.starts_with(char::is_whitespace)
        && after.chars().count() >= 2
}

/// `^\s{0,3}([-*_])(?:\s*\1){2,}\s*$`
fn rule(line: &str) -> bool {
    let Some(rest) = indented_up_to_three(line) else {
        return false;
    };
    let Some(marker) = rest.chars().next().filter(|c| matches!(c, '-' | '*' | '_')) else {
        return false;
    };
    rest.chars().all(|c| c == marker || c.is_whitespace())
        && rest.chars().filter(|c| *c == marker).count() >= 3
}

/// `^\s{0,3}(?:[-*+]\s+|\d{1,9}[.)]\s+)`
fn list_item(line: &str) -> bool {
    let Some(rest) = indented_up_to_three(line) else {
        return false;
    };
    let after = if let Some(after) = rest.strip_prefix(['-', '*', '+']) {
        after
    } else {
        let digits = rest.chars().take_while(char::is_ascii_digit).count();
        if !(1..=9).contains(&digits) {
            return false;
        }
        match rest[digits..].strip_prefix(['.', ')']) {
            Some(after) => after,
            None => return false,
        }
    };
    after.starts_with(char::is_whitespace)
}

/// `^\s{0,3}>`
fn quote(line: &str) -> bool {
    indented_up_to_three(line).is_some_and(|rest| rest.starts_with('>'))
}

/// A line that continues a list item or a quote: `^(?:\s{2,}|\t)`.
fn continuation(line: &str) -> bool {
    line.starts_with('\t') || line.chars().take_while(|c| c.is_whitespace()).count() >= 2
}

/// A table opens on a header row that starts with `|` (D43) over a
/// delimiter row.
fn table_start(lines: &[&str]) -> bool {
    match lines {
        [header, delimiter, ..] => {
            header.trim_start().starts_with('|') && pipe_row(header) && delimiter_row(delimiter)
        }
        _ => false,
    }
}

fn pipe_row(line: &str) -> bool {
    line.contains('|') && pipe_cells(line).len() >= 2
}

fn delimiter_row(line: &str) -> bool {
    let cells = pipe_cells(line);
    !cells.is_empty()
        && cells.iter().all(|cell| {
            let marker: String = cell.split_whitespace().collect();
            let body = marker.trim_matches(':');
            marker.contains('-') && body.len() >= 3 && body.chars().all(|c| c == '-')
        })
}

/// The cells of a pipe row: outer pipes dropped, split on pipes that are
/// neither escaped nor inside a code span.
fn pipe_cells(line: &str) -> Vec<String> {
    let mut text = line.trim();
    text = text.strip_prefix('|').unwrap_or(text);
    if text.ends_with('|') && !text.ends_with("\\|") {
        text = &text[..text.len() - 1];
    }
    let mut cells = Vec::new();
    let mut cell = String::new();
    let (mut escaped, mut in_code) = (false, false);
    for c in text.chars() {
        if escaped {
            escaped = false;
        } else if c == '\\' {
            escaped = true;
        } else if c == '`' {
            in_code = !in_code;
        } else if c == '|' && !in_code {
            cells.push(std::mem::take(&mut cell).trim().to_owned());
            continue;
        }
        cell.push(c);
    }
    cells.push(cell.trim().to_owned());
    cells
}

#[cfg(test)]
mod tests {
    use super::*;

    fn kinds(text: &str) -> Vec<(Kind, usize, usize)> {
        split_blocks(text)
            .iter()
            .map(|block| (block.kind, block.lines.len(), block.trailing_blanks))
            .collect()
    }

    #[test]
    fn blocks_are_cut_as_the_python_splitter_cuts_complete_text() {
        use Kind::{Code, Heading, List, Paragraph, Quote, Rule, Table};
        assert_eq!(
            kinds("intro\n## Head\nbody"),
            [(Paragraph, 3, 0)],
            "a paragraph runs to a blank line, swallowing a heading"
        );
        assert_eq!(
            kinds("### Head\nbody\n\n- a\n- b\n  more\nafter"),
            [
                (Heading, 1, 0),
                (Paragraph, 1, 1),
                (List, 3, 0),
                (Paragraph, 1, 0)
            ]
        );
        assert_eq!(
            kinds("```\ncode\n\nstill\n```\nend"),
            [(Code, 5, 0), (Paragraph, 1, 0)]
        );
        // A fence with no closing fence after it opens nothing: a lone line
        // of backticks or tildes (an underline) is text, and a line that
        // carries an info string closes nothing.
        assert_eq!(
            kinds("```\nnever closed\n\nat all"),
            [(Paragraph, 2, 1), (Paragraph, 1, 0)]
        );
        assert_eq!(
            kinds("Name\n~~~~\nvalue\n\n```rust\nx\n```rust\nend"),
            [(Paragraph, 3, 1), (Paragraph, 4, 0)]
        );
        assert_eq!(
            kinds("intro\n~~~ text\nbody\n~~~~\nafter"),
            [(Paragraph, 1, 0), (Code, 3, 0), (Paragraph, 1, 0)],
            "an opening fence ends the paragraph before it"
        );
        assert_eq!(
            kinds("| a | b |\n|---|:---:|\n| 1 | 2 |\nafter"),
            [(Table, 3, 0), (Paragraph, 1, 0)]
        );
        assert_eq!(
            kinds("a | b\n--- | ---\n1 | 2"),
            [(Paragraph, 3, 0)],
            "no leading pipe, no table (D43)"
        );
        assert_eq!(kinds("> q\n> r\nlazy"), [(Quote, 2, 0), (Paragraph, 1, 0)]);
        assert_eq!(kinds("---\n* * *"), [(Rule, 1, 0), (Rule, 1, 0)]);
        assert_eq!(
            kinds("\n\n\na\n\n\nb\n\n"),
            [(Paragraph, 1, 2), (Paragraph, 1, 2)]
        );
        assert_eq!(kinds(""), []);
    }

    #[test]
    fn the_line_patterns_follow_the_python_regular_expressions() {
        assert!(heading("### Threads") && heading("   # x") && heading("#  "));
        assert!(!heading("#") && !heading("# ") && !heading("####### x") && !heading("#x"));
        assert!(!heading("    # four spaces in"));
        assert!(rule("---") && rule(" - - -") && rule("***") && rule("___   "));
        assert!(!rule("--") && !rule("-*-") && !rule("--- x"));
        assert!(list_item("- a") && list_item("12. a") && list_item("3) a") && list_item("+\tb"));
        assert!(!list_item("-a") && !list_item("1234567890. a") && !list_item("1.a"));
        assert!(space_aligned("Model:    x") && space_aligned("  lead"));
        assert!(
            !space_aligned("one space each")
                && !space_aligned("trailing  ")
                && !space_aligned("   ")
        );
        assert!(!space_aligned("a\t\tb"), "tabs are not the aligned run");
    }
}
