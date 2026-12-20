//! Transcript entries to rows (PLAN 4.4; inventory section 3).
//!
//! One code path serves a finished transcript rendered at once (a resumed
//! thread, a replay after a resize) and a transcript still streaming
//! rendered frame by frame. [`TranscriptView`] is the render state the
//! caller keeps: each [`frame`](TranscriptView::frame) hands out the rows
//! that became final since the last one, which never change afterwards, and
//! every row still provisional. A fresh view's first frame is the data
//! render, so rows printed live equal rows rendered later from the same
//! entries at the same width and options (EB19), with one registered
//! exception: a tool row committed early because the live region ran out of
//! room ([`TranscriptView::frame_within`]). Replay at a new width is a new
//! view.
//!
//! What is final comes from the reducer: entries below
//! `Session::settled_len` never change again. Above it, a reply still takes
//! output (its blocks settle one by one as later steps arrive; a landed
//! tool row waits for the artifacts the server sends after its result,
//! until the reply moves on) and holds everything after it, including a
//! turn summary recorded at an error (the reducer keeps that reply open
//! until the `done` that brings the summary's figures); a user echo and a notice
//! draw nothing that can change, so they are final at once. Commit order is
//! entry order: the first entry or block that can still change holds the
//! frontier, and it and everything after it are provisional. A command
//! exchange is final when added; one added while a reply is still open
//! sits after it and is held with it, like a notice (D66), and the turn's
//! summary line is put above it by the reducer. Held, it is drawn
//! collapsed (its echo, its first rows, a count of the rest), rendered once
//! and kept, so a long result costs a frame little and leaves the reply in
//! view; it is printed whole when the reply settles. The entry
//! kinds render through one function each ([`user_echo`],
//! [`assistant::render`], [`notice_rows`], [`summary_rows`],
//! [`exchange_rows`]); spacing between them is one rule set,
//! [`Sink::block`], applied in the same order whether the rows are final
//! or not.
//!
//! The renderer cleans the text it draws again (a no-op on the clean text
//! `nym-core`'s reducer and history loader hold), so no control or
//! bidirectional override character reaches a row whatever builds the
//! entries (EB20).

mod assistant;
mod tool_row;

use std::time::Duration;

use nym_core::row::{Attrs, Row, Span, Style};
use nym_core::state::{
    CommandExchange, CommandLevel, Entry, Notice, NoticeKind, TurnSummary, UserMessage,
};
use nym_core::text;
use serde_json::Value;

use crate::command_output::{Output, output_rows};
use crate::markdown::RenderCtx;
use crate::plain::{collapse, expand_tabs, fit_row, indented_block, truncate, wrap};
use crate::status::{BarCtx, SegmentRef, turn_summary};
use assistant::AssistantCursor;

/// Rendering choices that are the user's, not the terminal's.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TranscriptOptions {
    /// `/verbose on`: reasoning in full, as markdown, instead of its one-row
    /// preview.
    pub verbose: bool,
    /// The marker of a finished tool row and of turn markers (`cli.json`
    /// `tool_icon`), one cell wide.
    pub tool_icon: String,
    /// The end-of-turn summary line's segments; `None` is the default
    /// (`turn_time`, `tps`), an empty list hides the line.
    pub turn_layout: Option<Vec<SegmentRef>>,
}

impl Default for TranscriptOptions {
    fn default() -> Self {
        Self {
            verbose: false,
            tool_icon: "❖".to_owned(),
            turn_layout: None,
        }
    }
}

/// Everything rendering a transcript depends on besides the entries.
#[derive(Clone, Copy)]
pub struct TranscriptCtx<'a> {
    pub render: RenderCtx<'a>,
    pub options: &'a TranscriptOptions,
    /// The client clock (the one the reducer was given), for the elapsed
    /// time on a running tool row. It only ever shows in provisional rows.
    pub now: Option<Duration>,
}

/// One frame of a transcript.
#[derive(Debug, Default)]
pub struct Frame {
    /// Rows that became final, in order: print them into scrollback.
    pub committed: Vec<Row>,
    /// Rows that can still change: paint them in the live region.
    pub live: Vec<Row>,
    /// A code block names a language and the highlighter is not ready:
    /// time to load it (`MarkdownStream::wants_highlighter`).
    pub wants_highlighter: bool,
}

/// The render state of a transcript: how far rows were handed out. Keep
/// one per printed transcript; drop it to render again from the top (at a
/// new width, after a theme or option change, on a thread switch).
///
/// A rewound exchange (`turn_rewound`) removes entries: their rows stay
/// printed, and the view goes on with what replaced them.
#[derive(Default)]
pub struct TranscriptView {
    /// Entries before this one are fully handed out.
    done: usize,
    /// The kind of each entry before `done`, to notice removed entries.
    kinds: Vec<EntryKind>,
    /// How far the assistant entry at `done` was handed out.
    active: Option<AssistantCursor>,
    /// The spacing after the last row handed out.
    spacing: Spacing,
    /// Exchanges held behind an open reply, as their collapsed rows.
    held: Vec<Held>,
}

/// The most rows of a held exchange's output drawn while the reply above it
/// is open.
const HELD_ROWS: usize = 4;

/// An exchange held behind an open reply, rendered once and drawn from
/// here on every frame until the reply settles.
struct Held {
    /// Which exchange: where its output is stored and how long it is (no
    /// two exchanges of a transcript share that storage), and the parts
    /// that tell apart two whose output is empty.
    output: (usize, usize),
    line: String,
    notes: Vec<String>,
    level: CommandLevel,
    width: usize,
    rows: Vec<Row>,
    wants_highlighter: bool,
    /// Drawn by the last pass: one that was not is no longer held.
    seen: bool,
}

impl Held {
    fn draws(&self, exchange: &CommandExchange, width: usize) -> bool {
        self.output == (exchange.output.as_ptr().addr(), exchange.output.len())
            && self.width == width
            && self.line == exchange.line
            && self.notes == exchange.notes
            && self.level == exchange.level
    }
}

/// What a pass does with an exchange held behind an open reply.
#[derive(Clone, Copy, PartialEq, Eq)]
enum HeldDraw {
    /// Collapsed, as a frame draws it.
    Collapsed,
    /// Whole: nothing later will print it.
    Whole,
}

/// A transcript rendered from data: the final rows followed by the
/// provisional ones. `settled` is how many leading entries are final
/// (`Session::settled_len`; the whole length for a loaded history).
#[must_use]
pub fn render_transcript(entries: &[Entry], settled: usize, ctx: &TranscriptCtx<'_>) -> Vec<Row> {
    let frame = TranscriptView::new().frame(entries, settled, ctx);
    let mut rows = frame.committed;
    rows.extend(frame.live);
    rows
}

impl TranscriptView {
    #[must_use]
    pub fn new() -> Self {
        Self::default()
    }

    /// One frame with no limit on the provisional rows. `settled` is
    /// `Session::settled_len` for these entries.
    pub fn frame(&mut self, entries: &[Entry], settled: usize, ctx: &TranscriptCtx<'_>) -> Frame {
        self.frame_within(entries, settled, ctx, usize::MAX)
    }

    /// One frame whose provisional rows should fit in `tail_budget` rows.
    /// While the rows of the entry at the frontier do not and it waits on a
    /// tool row, that row is committed as it stands: a running row in its
    /// running form, its finished form following at the next block boundary
    /// after the call lands (PLAN 4.3, "Commit frontier"); a landed row
    /// before artifacts still to come. That is the one place live rows
    /// differ from a later render from data, which shows the finished row
    /// alone, artifacts included. Rows held after that entry (a notice, a
    /// command's result) are not counted: no commit can make room for them.
    pub fn frame_within(
        &mut self,
        entries: &[Entry],
        settled: usize,
        ctx: &TranscriptCtx<'_>,
        tail_budget: usize,
    ) -> Frame {
        self.forget_removed(entries);
        let mut committed = Vec::new();
        loop {
            let sink = self.pass(entries, settled, ctx, HeldDraw::Collapsed);
            committed.extend(sink.committed);
            if sink.relievable <= tail_budget || !self.force_running_tool(entries) {
                return Frame {
                    committed,
                    live: sink.live,
                    wants_highlighter: sink.wants_highlighter,
                };
            }
        }
    }

    /// The last frame of a session: [`Self::frame`], with exchanges held
    /// behind an open reply drawn whole, since no later frame prints them.
    pub fn last_frame(
        &mut self,
        entries: &[Entry],
        settled: usize,
        ctx: &TranscriptCtx<'_>,
    ) -> Frame {
        self.forget_removed(entries);
        let sink = self.pass(entries, settled, ctx, HeldDraw::Whole);
        Frame {
            committed: sink.committed,
            live: sink.live,
            wants_highlighter: sink.wants_highlighter,
        }
    }

    /// Entries already handed out that are gone or replaced: rendering
    /// resumes at the first changed entry. A rewind, the one event that
    /// removes entries, cuts at a user message and appends its notice, so
    /// the entry kind changes at the cut; comparing kinds finds it without
    /// the caller passing on what each event changed.
    fn forget_removed(&mut self, entries: &[Entry]) {
        let kept = self
            .kinds
            .iter()
            .zip(entries)
            .take_while(|(kind, entry)| **kind == EntryKind::of(entry))
            .count();
        if kept < self.done {
            self.done = kept;
            self.kinds.truncate(kept);
            self.active = None;
        }
        if !matches!(entries.get(self.done), Some(Entry::Assistant(_))) {
            self.active = None;
        }
    }

    fn pass(
        &mut self,
        entries: &[Entry],
        settled: usize,
        ctx: &TranscriptCtx<'_>,
        held: HeldDraw,
    ) -> Sink {
        let mut sink = Sink::new(self.spacing);
        for (index, entry) in entries.iter().enumerate().skip(self.done) {
            let frontier = !sink.blocked;
            match entry {
                Entry::Assistant(message) => {
                    let live = index >= settled;
                    if frontier {
                        let cursor = self.active.get_or_insert_with(AssistantCursor::default);
                        if assistant::render(message, live, cursor, &mut sink, ctx) {
                            self.active = None;
                            self.advance(entry);
                        } else {
                            sink.relievable = sink.live.len();
                        }
                    } else {
                        let mut scratch = AssistantCursor::default();
                        assistant::render(message, live, &mut scratch, &mut sink, ctx);
                    }
                    continue;
                }
                Entry::User(message) => {
                    // Only its attached-context note can still change, and
                    // the echo does not draw it.
                    let rows = user_echo(message, ctx);
                    sink.block(
                        Kind::Echo,
                        Lead::Entry,
                        false,
                        rows,
                        Vec::new(),
                        Spacing::Resting,
                    );
                }
                Entry::Notice(notice) => {
                    let rows = notice_rows(notice, ctx);
                    let after = Spacing::After(Kind::Notice);
                    sink.block(Kind::Notice, Lead::Entry, false, rows, Vec::new(), after);
                }
                Entry::TurnSummary(summary) => {
                    let rows = summary_rows(summary, ctx);
                    // Under a summary line, not a blank row.
                    let after = if rows.len() > 1 {
                        Spacing::Ended
                    } else {
                        Spacing::Resting
                    };
                    sink.block(Kind::Summary, Lead::None, false, rows, Vec::new(), after);
                }
                Entry::Command(exchange) => {
                    let Output {
                        rows,
                        settled,
                        wants_highlighter,
                    } = if frontier || held == HeldDraw::Whole {
                        exchange_rows(exchange, ctx)
                    } else {
                        self.held_rows(exchange, ctx)
                    };
                    sink.wants_highlighter |= wants_highlighter;
                    // Drawn whole each pass until handed out, so its rows are
                    // all final or all provisional, never split.
                    let (final_rows, live_rows) = if settled {
                        (rows, Vec::new())
                    } else {
                        (Vec::new(), rows)
                    };
                    sink.block(
                        Kind::Command,
                        Lead::Apart,
                        false,
                        final_rows,
                        live_rows,
                        Spacing::After(Kind::Command),
                    );
                }
            }
            if frontier && !sink.blocked {
                self.advance(entry);
            }
        }
        self.spacing = sink.committed_spacing;
        self.held.retain_mut(|held| std::mem::take(&mut held.seen));
        sink
    }

    /// A held exchange's collapsed rows: from the last pass that drew it, or
    /// rendered now.
    fn held_rows(&mut self, exchange: &CommandExchange, ctx: &TranscriptCtx<'_>) -> Output {
        let width = ctx.render.width;
        let at = match self
            .held
            .iter()
            .position(|held| held.draws(exchange, width))
        {
            Some(at) => at,
            None => {
                let Output {
                    rows,
                    wants_highlighter,
                    ..
                } = collapsed_rows(exchange, ctx);
                self.held.push(Held {
                    output: (exchange.output.as_ptr().addr(), exchange.output.len()),
                    line: exchange.line.clone(),
                    notes: exchange.notes.clone(),
                    level: exchange.level,
                    width,
                    rows,
                    wants_highlighter,
                    seen: false,
                });
                self.held.len() - 1
            }
        };
        let held = &mut self.held[at];
        held.seen = true;
        Output {
            rows: held.rows.clone(),
            settled: false,
            wants_highlighter: held.wants_highlighter,
        }
    }

    fn advance(&mut self, entry: &Entry) {
        self.done += 1;
        self.kinds.push(EntryKind::of(entry));
    }

    /// Marks the running tool row the frontier waits on, if it waits on
    /// one, to be committed in its running form on the next pass.
    fn force_running_tool(&mut self, entries: &[Entry]) -> bool {
        match (self.active.as_mut(), entries.get(self.done)) {
            (Some(cursor), Some(Entry::Assistant(message))) => cursor.force_running(message),
            _ => false,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum EntryKind {
    User,
    Assistant,
    Notice,
    TurnSummary,
    Command,
}

impl EntryKind {
    fn of(entry: &Entry) -> Self {
        match entry {
            Entry::User(_) => Self::User,
            Entry::Assistant(_) => Self::Assistant,
            Entry::Notice(_) => Self::Notice,
            Entry::TurnSummary(_) => Self::TurnSummary,
            Entry::Command(_) => Self::Command,
        }
    }
}

/// Block kinds, for the blank row between blocks of different kinds.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Kind {
    Echo,
    Notice,
    Summary,
    Dispatch,
    Thinking,
    Tool,
    Text,
    Update,
    Error,
    Reload,
    Command,
}

/// What was printed last, for the blank row before the next block. The
/// Python client's `_last_rendered_block`, with `Resting` for its `None`
/// (after a user echo or a turn summary that showed no line, both of which
/// end in a blank row) and `Ended` after a summary line.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
enum Spacing {
    #[default]
    Resting,
    Ended,
    After(Kind),
}

/// When a block gets a blank row before it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Lead {
    /// A user echo or a notice: after anything but a resting point.
    Entry,
    /// A command exchange: after anything but a blank row, so its echo
    /// never sits right under a summary line.
    Apart,
    /// A block of a reply: the reply's first block after anything but a
    /// resting point, a later one when its kind differs from the block
    /// before.
    Block { first_of_entry: bool },
    /// Never (the block carries its own).
    None,
}

/// Where a pass puts rows: committed until the first provisional row, live
/// from then on.
struct Sink {
    committed: Vec<Row>,
    live: Vec<Row>,
    /// Of `live`, the rows of the entry that holds the frontier: the ones a
    /// commit of its tool row can make room for.
    relievable: usize,
    /// A provisional row was added, or an entry that can still change was
    /// reached: everything from here on is provisional.
    blocked: bool,
    spacing: Spacing,
    committed_spacing: Spacing,
    wants_highlighter: bool,
}

impl Sink {
    fn new(spacing: Spacing) -> Self {
        Self {
            committed: Vec::new(),
            live: Vec::new(),
            relievable: 0,
            blocked: false,
            spacing,
            committed_spacing: spacing,
            wants_highlighter: false,
        }
    }

    /// Adds one block: its final rows, then its provisional ones, with the
    /// blank row its `lead` asks for before the first row unless
    /// `lead_done` (handed out earlier with the block's first final rows).
    /// A block with no rows adds nothing and leaves the spacing alone.
    /// Returns whether final rows were committed.
    fn block(
        &mut self,
        kind: Kind,
        lead: Lead,
        lead_done: bool,
        final_rows: Vec<Row>,
        live_rows: Vec<Row>,
        after: Spacing,
    ) -> bool {
        if final_rows.is_empty() && live_rows.is_empty() {
            return false;
        }
        if !lead_done && self.wants_blank(kind, lead) {
            self.push(Row::blank(), !final_rows.is_empty(), after);
        }
        let committed = !self.blocked && !final_rows.is_empty();
        for row in final_rows {
            self.push(row, true, after);
        }
        for row in live_rows {
            self.push(row, false, after);
        }
        self.spacing = after;
        committed
    }

    fn wants_blank(&self, kind: Kind, lead: Lead) -> bool {
        match (self.spacing, lead) {
            (Spacing::Resting, _) | (_, Lead::None) => false,
            (Spacing::Ended, Lead::Apart) => true,
            (Spacing::Ended, _) => false,
            (Spacing::After(_), Lead::Entry | Lead::Apart) => true,
            (Spacing::After(previous), Lead::Block { first_of_entry }) => {
                first_of_entry || previous != kind
            }
        }
    }

    fn push(&mut self, row: Row, is_final: bool, after: Spacing) {
        if is_final && !self.blocked {
            self.committed.push(row);
            self.committed_spacing = after;
        } else {
            self.blocked = true;
            self.live.push(row);
        }
    }
}

/// The user echo: a rule, `› ` and the message wrapped with its whitespace
/// kept (deviation D11), continuation rows indented, the attachment count,
/// a closing rule, then one blank row.
fn user_echo(message: &UserMessage, ctx: &TranscriptCtx<'_>) -> Vec<Row> {
    let width = ctx.render.width.max(1);
    let theme = ctx.render.theme;
    let rule = if ctx.render.caps.unicode { '─' } else { '-' };
    let border = Row::from_spans(vec![Span::styled(
        rule.to_string().repeat(width),
        Style::fg(theme.input_border),
    )]);
    let mut rows = vec![border.clone()];
    rows.extend(prompted_rows(&message.text, ctx));
    if !message.attachments.is_empty() {
        let count = message.attachments.len();
        let label = if count == 1 {
            "attachment"
        } else {
            "attachments"
        };
        rows.push(fit_row(
            [
                Span::plain("  "),
                Span::styled(format!("{count} {label}"), Style::fg(theme.artifact)),
            ],
            width,
        ));
    }
    rows.push(border);
    rows.push(Row::blank());
    rows
}

/// `› ` and `text` wrapped with its whitespace kept, continuation rows
/// indented by two: the body of a user echo and the echo of a command.
fn prompted_rows(text: &str, ctx: &TranscriptCtx<'_>) -> Vec<Row> {
    let width = ctx.render.width.max(1);
    let theme = ctx.render.theme;
    let prompt = if ctx.render.caps.unicode {
        "› "
    } else {
        "> "
    };
    let text_style = Style::fg(theme.user_text);
    let body = width.saturating_sub(2).max(1);
    let source = text::sanitize(text);
    let mut lines: Vec<&str> = source.lines().collect();
    if lines.is_empty() {
        lines.push("");
    }
    let mut rows = Vec::new();
    for line in lines {
        let mut wrapped = wrap(&expand_tabs(line), body);
        if wrapped.is_empty() {
            wrapped.push(String::new());
        }
        for piece in wrapped {
            let lead = if rows.is_empty() {
                Span::styled(prompt, Style::fg(theme.prompt))
            } else {
                Span::plain("  ")
            };
            rows.push(fit_row([lead, Span::styled(piece, text_style)], width));
        }
    }
    rows
}

/// A command exchange (D89): the line echoed as the composer showed it,
/// without the rules that bound a turn; the output in the command voice;
/// the client's notes, dim and in the gutter. The blank row after it is
/// the next entry's (or, under the last one, the live region's), so a turn
/// summary that follows it is not two blank rows away. An exchange with
/// nothing to show draws nothing.
fn exchange_rows(exchange: &CommandExchange, ctx: &TranscriptCtx<'_>) -> Output {
    let render = RenderCtx {
        width: ctx.render.width.max(1),
        ..ctx.render
    };
    let mut rows = Vec::new();
    if !exchange.line.trim().is_empty() {
        rows.extend(prompted_rows(&exchange.line, ctx));
    }
    let output = output_rows(&exchange.output, exchange.level, &render);
    rows.extend(output.rows);
    let dim = Style::default().attr(Attrs::DIM);
    for note in &exchange.notes {
        let note = collapse(note);
        if !note.is_empty() {
            for piece in wrap(&note, render.width.saturating_sub(2).max(1)) {
                rows.push(fit_row(
                    [Span::plain("  "), Span::styled(piece, dim)],
                    render.width,
                ));
            }
        }
    }
    Output { rows, ..output }
}

/// An exchange held behind an open reply (D89): its echo, the first
/// [`HELD_ROWS`] rows of what follows, and one dim row saying how many more
/// print once the reply ends. One that fits in that is drawn whole.
fn collapsed_rows(exchange: &CommandExchange, ctx: &TranscriptCtx<'_>) -> Output {
    let echo = if exchange.line.trim().is_empty() {
        0
    } else {
        prompted_rows(&exchange.line, ctx).len()
    };
    let mut output = exchange_rows(exchange, ctx);
    let keep = echo + HELD_ROWS;
    if output.rows.len() > keep + 1 {
        let more = output.rows.len() - keep;
        let width = ctx.render.width.max(1);
        output.rows.truncate(keep);
        output.rows.push(fit_row(
            [
                Span::plain("  "),
                Span::styled(
                    format!("... {more} more rows print when the reply ends"),
                    Style::default().attr(Attrs::DIM),
                ),
            ],
            width,
        ));
    }
    output
}

/// A notice. An autonomous turn's start, a pickup mid-turn and a stop are
/// one marker row (the autonomous one with its text below); everything else
/// is a `System` rule with the text under it. The model keeps no clock
/// times, so the rule carries none.
fn notice_rows(notice: &Notice, ctx: &TranscriptCtx<'_>) -> Vec<Row> {
    let width = ctx.render.width.max(1);
    let theme = ctx.render.theme;
    let unicode = ctx.render.caps.unicode;
    let marker = if unicode {
        collapse(&ctx.options.tool_icon)
    } else {
        "-".to_owned()
    };
    let marker_style = Style::fg(theme.artifact).attr(Attrs::BOLD);
    let system = Style::fg(theme.diagnostic);
    match &notice.kind {
        NoticeKind::Autonomous => {
            let mut parts = vec!["Nymeria".to_owned(), "autonomous".to_owned()];
            let source = collapse(&detail_text(notice, "source"));
            if !source.is_empty() {
                parts.push(source);
            }
            let label = parts.join(if unicode { " · " } else { " - " });
            let mut rows = vec![fit_row(
                [Span::styled(
                    truncate(&format!("{marker} {label}"), width),
                    marker_style,
                )],
                width,
            )];
            if !collapse(&notice.text).is_empty() {
                rows.extend(indented_block(&notice.text, system, width));
            }
            rows
        }
        NoticeKind::QueuedInput | NoticeKind::TurnStopped => vec![fit_row(
            [Span::styled(
                truncate(&format!("{marker} {}", collapse(&notice.text)), width),
                marker_style,
            )],
            width,
        )],
        kind => {
            let mut rows = vec![system_rule(width, unicode, system)];
            rows.extend(indented_block(&system_text(notice, kind), system, width));
            rows
        }
    }
}

fn detail_text(notice: &Notice, key: &str) -> String {
    match notice.details.get(key) {
        Some(Value::String(text)) => text.clone(),
        _ => String::new(),
    }
}

/// `──── System ─────…`: Python's `format_turn_separator`.
fn system_rule(width: usize, unicode: bool, style: Style) -> Row {
    let rule = if unicode { '─' } else { '-' };
    let label = truncate("System", width.saturating_sub(7).max(1));
    let mut line = format!("{} {label} ", rule.to_string().repeat(width.min(4)));
    let remaining = width.saturating_sub(text::width(&line));
    line.extend(std::iter::repeat_n(rule, remaining));
    fit_row([Span::styled(truncate(&line, width), style)], width)
}

/// The words under a notice's rule (Python's `_system_text`).
fn system_text(notice: &Notice, kind: &NoticeKind) -> String {
    match kind {
        NoticeKind::Compaction(compaction) => {
            let mut text = "Context compacted.".to_owned();
            let summary = text::sanitize(&compaction.summary);
            if !summary.is_empty() {
                text.push(' ');
                text.push_str(&summary);
            }
            if compaction.messages_removed != 0 {
                text.push_str(&format!(
                    " Removed {} messages.",
                    compaction.messages_removed
                ));
            }
            text
        }
        NoticeKind::ToolReload => {
            let names: Vec<String> = match notice.details.get("tools") {
                Some(Value::Array(tools)) => tools
                    .iter()
                    .map(|tool| match tool {
                        Value::String(name) => name.clone(),
                        other => other.to_string(),
                    })
                    .collect(),
                _ => Vec::new(),
            };
            tools_reloaded(&names)
        }
        _ if !notice.text.trim().is_empty() => notice.text.clone(),
        NoticeKind::IterationLimit => "Reached turn safety limit.".to_owned(),
        NoticeKind::TurnRewound => "Turn Rewound".to_owned(),
        NoticeKind::ProviderStatus => "Provider Status".to_owned(),
        _ => "System".to_owned(),
    }
}

/// `Tools reloaded: a, b`, or `Tools reloaded.` when no name shows.
fn tools_reloaded(names: &[String]) -> String {
    let names = names
        .iter()
        .map(|name| collapse(name))
        .collect::<Vec<_>>()
        .join(", ");
    if names.is_empty() {
        "Tools reloaded.".to_owned()
    } else {
        format!("Tools reloaded: {names}")
    }
}

/// The turn's end: one blank row, then the summary line when it has
/// anything to say.
fn summary_rows(summary: &TurnSummary, ctx: &TranscriptCtx<'_>) -> Vec<Row> {
    let bar = BarCtx {
        width: ctx.render.width.max(1),
        theme: ctx.render.theme,
        caps: ctx.render.caps,
        spinner: None,
    };
    let mut rows = vec![Row::blank()];
    rows.extend(turn_summary(
        summary,
        ctx.options.turn_layout.as_deref(),
        &bar,
    ));
    rows
}
