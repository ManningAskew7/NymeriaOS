//! Streaming markdown: source in, committed rows and a provisional tail out.
//!
//! The stream keeps only the source. Every read renders it again, so the
//! same source at another width gives exactly what a fresh render at that
//! width gives (resize replay and resume depend on that). What has been
//! handed out is remembered as a position in the source's structure (a leaf
//! and a unit inside it), not as a row count, so a stream that keeps going
//! after a width change continues correctly at the new width.
//!
//! Commit rules (PLAN section 4.5): complete lines are judged, and the
//! incomplete last line too once its block role is fixed (see
//! `Segment::judged_source`). A leaf (paragraph, heading, code block,
//! table, rule) that something follows is final. Of the last leaf: a heading
//! or rule is final once its line is; a paragraph's wrapped rows settle
//! early, up to the earliest inline opener a later line could still close; a
//! code block's complete lines settle one by one, once they can be
//! highlighted; a table or raw HTML waits until it closes. `flush` makes
//! everything final.

mod inline;
mod layout;
mod parse;

use nym_core::row::Row;
use nym_core::text;

use crate::highlight::Highlighter;
use crate::theme::{RenderCaps, Theme};
use layout::{CodeCache, Input, Laid};
use parse::Kind;

/// Everything rendering depends on besides the source.
#[derive(Clone, Copy)]
pub struct RenderCtx<'a> {
    /// Terminal width in columns.
    pub width: usize,
    pub theme: &'a Theme,
    pub caps: RenderCaps,
    pub highlighter: &'a dyn Highlighter,
}

/// One assistant reply (or any markdown) arriving in chunks.
///
/// Per frame the caller takes [`frame`](Self::frame): the rows that became
/// final (print them into scrollback) and the rows still provisional (paint
/// them in the live region).
#[derive(Default)]
pub struct MarkdownStream {
    segments: Vec<Segment>,
    mark: Mark,
    /// `flush` was called and nothing was pushed since.
    closed: bool,
    /// The kind of the leaf at `mark`, for the check in `check_mark`.
    mark_kind: Option<Kind>,
    wants_highlighter: bool,
    /// What the last commit saw, to skip re-rendering when only the
    /// incomplete last line changed.
    last_commit: Option<CommitKey>,
    /// Cleans pushed chunks as one text: an escape sequence or a CRLF cut
    /// between two chunks is read whole.
    sanitizer: text::Sanitizer,
}

/// A width of 0 (a terminal that was never sized) renders as 1.
fn clamped<'a>(ctx: &RenderCtx<'a>) -> RenderCtx<'a> {
    RenderCtx {
        width: ctx.width.max(1),
        ..*ctx
    }
}

/// Source up to one `flush`. Each segment renders as its own document.
#[derive(Default)]
struct Segment {
    source: String,
    flushed: bool,
    code: CodeCache,
}

/// How far rows were handed out: every leaf before `leaf` of segment
/// `segment`, and the units of leaf `leaf` before `unit`.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
struct Mark {
    segment: usize,
    leaf: usize,
    unit: usize,
}

#[derive(Clone, PartialEq, Eq)]
struct CommitKey {
    mark: Mark,
    judged_len: usize,
    partial: bool,
    flushed: bool,
    width: usize,
    caps: RenderCaps,
    theme: Theme,
    ready: bool,
}

impl Segment {
    /// The source that commit decisions may look at, and whether it ends in
    /// an incomplete line.
    ///
    /// Complete lines are always judged; all of it once flushed. The
    /// incomplete last line is judged too when its role in the block
    /// structure can no longer change however it continues (see
    /// [`line_role_fixed`]): that is what lets a paragraph streamed as one
    /// long line settle its wrapped rows while it grows. It is not judged
    /// after a line holding `|`, since whether it continues a table depends
    /// on whether it gets a `|` of its own.
    fn judged_source(&self) -> (String, bool) {
        if self.flushed {
            let mut source = self.source.clone();
            if !source.is_empty() && !source.ends_with('\n') {
                source.push('\n');
            }
            return (source, false);
        }
        let end = self.source.rfind('\n').map_or(0, |at| at + 1);
        let (complete, incomplete) = self.source.split_at(end);
        let after_pipe = complete
            .strip_suffix('\n')
            .and_then(|lines| lines.rsplit('\n').next())
            .is_some_and(|line| line.contains('|'));
        if !incomplete.is_empty() && !after_pipe && line_role_fixed(incomplete) {
            (self.source.clone(), true)
        } else {
            (complete.to_owned(), false)
        }
    }

    fn full_source(&self) -> String {
        if self.flushed {
            self.judged_source().0
        } else {
            self.source.clone()
        }
    }
}

/// Whether an incomplete line's role in the block structure is fixed: after
/// any quote and list markers, it has reached a character that no
/// continuation can turn into a different block start. A line that might
/// still become a heading, rule, setext underline, fence, table row, HTML
/// block, list item or link definition is not fixed: judging it early could
/// close (and commit) the paragraph above it, which the finished line might
/// instead continue.
fn line_role_fixed(line: &str) -> bool {
    let mut rest = line;
    loop {
        rest = rest.trim_start_matches([' ', '\t']);
        let Some(first) = rest.chars().next() else {
            return false;
        };
        match first {
            '>' => rest = &rest[1..],
            '-' | '+' | '*' | '_' | '=' => {
                let after = &rest[1..];
                if first != '_' && first != '=' && after.starts_with([' ', '\t']) {
                    rest = after; // A list item marker.
                    continue;
                }
                // Only a run of this character and spaces can still become
                // a rule, an underline or a list marker.
                return rest.chars().any(|c| c != first && c != ' ' && c != '\t');
            }
            '#' => return !rest.trim_start_matches('#').is_empty(),
            '0'..='9' => {
                let after = rest.trim_start_matches(|c: char| c.is_ascii_digit());
                match after.chars().next() {
                    None => return false,
                    Some('.' | ')') => {
                        let after = &after[1..];
                        if after.starts_with([' ', '\t']) {
                            rest = after;
                            continue;
                        }
                        return !after.is_empty();
                    }
                    Some(_) => return true,
                }
            }
            '`' | '~' | '<' | '|' | '[' => return false,
            _ => return true,
        }
    }
}

impl MarkdownStream {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// Appends a chunk. Escape sequences, control characters and bidi
    /// overrides are removed here, the chunks read as one text, so nothing
    /// downstream ever sees them.
    pub fn push(&mut self, chunk: &str) {
        let clean = self.sanitizer.push(chunk);
        if clean.is_empty() {
            return;
        }
        self.closed = false;
        match self.segments.last_mut() {
            Some(segment) if !segment.flushed => segment.source.push_str(&clean),
            _ => self.segments.push(Segment {
                source: clean,
                ..Segment::default()
            }),
        }
    }

    /// Makes everything pushed so far final (at a tool row, a notice, turn
    /// end): the incomplete last line counts as complete and nothing waits
    /// for a later line. Code that names a language still waits for the
    /// highlighter. Text pushed afterwards starts a new document, separated
    /// by a blank row, and a new text for cleaning: a sequence the flushed
    /// text ended inside is dropped with it, never carried into the next.
    pub fn flush(&mut self) {
        if let Some(segment) = self.segments.last_mut() {
            segment.flushed = true;
        }
        self.closed = true;
        self.sanitizer = text::Sanitizer::default();
    }

    /// One frame's rows: those that became final since the last frame, in
    /// order (print them into scrollback; they never change afterwards), and
    /// every row still provisional (paint them in the live region). When the
    /// source holds no unjudged incomplete line, both come from one render.
    pub fn frame(&mut self, ctx: &RenderCtx<'_>) -> (Vec<Row>, Vec<Row>) {
        let ctx = clamped(ctx);
        let (committed, mut rest) = self.advance(&ctx);
        let mut tail = Vec::new();
        for index in self.mark.segment..self.segments.len() {
            if index == self.mark.segment
                && let Some(rows) = rest.take()
            {
                tail.extend(rows);
                continue;
            }
            let from = if index == self.mark.segment {
                (self.mark.leaf, self.mark.unit)
            } else {
                (0, 0)
            };
            let source = self.segments[index].full_source();
            let laid = self.render(index, &source, from, None, &ctx);
            tail.extend(laid.rows.into_iter().map(|row| row.row));
        }
        (committed, tail)
    }

    /// Forgets what was handed out and returns every final row from the top
    /// at `ctx`'s width, marking them handed out: for a resize replay, a
    /// redraw or a resumed thread. The next [`frame`](Self::frame) carries
    /// the provisional rows.
    pub fn replay(&mut self, ctx: &RenderCtx<'_>) -> Vec<Row> {
        self.mark = Mark::default();
        self.mark_kind = None;
        self.last_commit = None;
        self.advance(&clamped(ctx)).0
    }

    /// `flush` was called and nothing was pushed since. Rows may still be
    /// waiting (code that names a language, before the highlighter is ready).
    #[must_use]
    pub fn is_flushed(&self) -> bool {
        self.closed
    }

    /// Flushed, and every row handed out: the entry can no longer change.
    #[must_use]
    pub fn is_finished(&self) -> bool {
        self.closed && self.mark.segment >= self.segments.len()
    }

    /// A code block names a language and the highlighter was not ready at
    /// the last frame: time to load the syntax set (on a blocking pool).
    #[must_use]
    pub fn wants_highlighter(&self) -> bool {
        self.wants_highlighter
    }

    /// Hands out the rows that became final. Also returns the rows after
    /// them when the render that produced them saw the whole source, so
    /// `frame` can use them as the tail instead of rendering again.
    fn advance(&mut self, ctx: &RenderCtx<'_>) -> (Vec<Row>, Option<Vec<Row>>) {
        if ctx.highlighter.ready() {
            self.wants_highlighter = false;
        }
        let mut out = Vec::new();
        while self.mark.segment < self.segments.len() {
            let index = self.mark.segment;
            let segment = &self.segments[index];
            let (judged, partial) = segment.judged_source();
            let whole = segment.flushed || judged.len() == segment.source.len();
            let key = CommitKey {
                mark: self.mark,
                judged_len: judged.len(),
                partial,
                flushed: segment.flushed,
                width: ctx.width,
                caps: ctx.caps,
                theme: ctx.theme.clone(),
                ready: ctx.highlighter.ready(),
            };
            if self.last_commit.as_ref() == Some(&key) {
                return (out, None);
            }
            let from = (self.mark.leaf, self.mark.unit);
            let laid = self.render(index, &judged, from, Some(partial), ctx);
            self.check_mark(&laid);
            let settled = laid.rows.iter().take_while(|row| row.settled).count();
            let resume = laid
                .rows
                .get(settled)
                .map(|row| (row.leaf, row.unit, row.kind));
            let mut rows = laid.rows.into_iter().map(|row| row.row);
            out.extend(rows.by_ref().take(settled));
            let (leaf, unit, kind) = match resume {
                Some((leaf, unit, kind)) => (leaf, unit, Some(kind)),
                None if self.segments[index].flushed => {
                    self.mark = Mark {
                        segment: index + 1,
                        ..Mark::default()
                    };
                    self.mark_kind = None;
                    continue;
                }
                None => (laid.end.0, laid.end.1, laid.end_kind.or(self.mark_kind)),
            };
            self.mark = Mark {
                segment: index,
                leaf,
                unit,
            };
            self.mark_kind = kind;
            self.last_commit = Some(CommitKey {
                mark: self.mark,
                ..key
            });
            return (out, whole.then(|| rows.collect()));
        }
        (out, None)
    }

    /// Rows are skipped by (leaf, unit) on the premise that what was handed
    /// out can no longer change. A render that breaks the premise would
    /// silently drop content from live output, so in debug builds it fails
    /// loudly instead: the leaf at the mark keeps its kind and still has
    /// every unit handed out of it.
    fn check_mark(&self, laid: &Laid) {
        if self.mark.unit == 0 {
            return;
        }
        debug_assert!(
            laid.at_mark.is_some_and(
                |(kind, units)| Some(kind) == self.mark_kind && units >= self.mark.unit
            ),
            "the leaf at the mark changed after rows of it were handed out: \
             mark {:?} of a {:?}, now {:?}",
            self.mark,
            self.mark_kind,
            laid.at_mark,
        );
    }

    fn render(
        &mut self,
        index: usize,
        source: &str,
        from: (usize, usize),
        judge: Option<bool>,
        ctx: &RenderCtx<'_>,
    ) -> Laid {
        let boundary_blank = self.segments[..index]
            .iter()
            .any(|segment| !segment.source.trim().is_empty());
        let segment = &mut self.segments[index];
        let text = parse::prepare(source);
        let doc = parse::parse(&text);
        // `judge` is `Some(partial)` when rows must be judged, `None` for the
        // tail, where only the rows matter.
        let open_leaf = match judge {
            Some(partial) if !segment.flushed => doc.open_leaf(&text, partial),
            _ => None,
        };
        let input = Input {
            text: &text,
            doc: &doc,
            from,
            open_leaf,
            partial: judge == Some(true),
            boundary_blank,
        };
        layout::layout(&input, ctx, &mut segment.code, &mut self.wants_highlighter)
    }
}

#[cfg(test)]
mod tests {
    use super::line_role_fixed;

    #[test]
    fn prose_and_marked_prose_are_fixed() {
        for line in [
            "Hello",
            "- item text",
            "* item",
            "1. step",
            "12) step",
            "> quote",
            "> - nested",
            "  indented",
            "**Note:** x",
            "-x",
            "#hashtag",
            "# Heading",
            "1.5 million",
            "\\escaped",
        ] {
            assert!(line_role_fixed(line), "{line:?} should be fixed");
        }
    }

    #[test]
    fn lines_that_may_still_become_another_block_are_not() {
        for line in [
            "", "   ", "-", "--", "- -", "* *", "***", "___", "===", "#", "###", "1", "12.", "`",
            "```py", "~~~", "<div", "| a", "[1]: x", ">", "> ",
        ] {
            assert!(!line_role_fixed(line), "{line:?} should not be fixed");
        }
    }
}
