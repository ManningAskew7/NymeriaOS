//! An assistant reply as blocks: the dispatch line, one block per step in
//! step order, then the tool reload line. While the reply is open (not yet
//! settled) only its last step grows and tool calls land by id, so a block
//! is final once its step can no longer change: reply text and reasoning
//! once a later step exists or the reply settled (and, inside the block,
//! row by row as markdown settles), a tool row once its call landed and its
//! extras had their chance (`awaiting_extras`), or the reply settled. A
//! call made again under its id is the one exception to "steps only grow":
//! the reducer removes the earlier call and appends the new one
//! (`AssistantMessage::remove_tool_steps`), and the cursor finds its place
//! again by the identity of the steps it handed out (`StepKey`).

use std::time::Duration;

use nym_core::row::{Attrs, Row, Span, Style};
use nym_core::state::{AssistantMessage, Step, ToolStatus, ToolStep, UPDATE_LABEL};
use nym_core::text;

use super::tool_row::tool_row;
use super::{Kind, Lead, Sink, Spacing, TranscriptCtx, tools_reloaded};
use crate::markdown::{MarkdownStream, RenderCtx};
use crate::plain::{collapse, fit_row, indented_block, truncate};

/// How far one reply was handed out.
#[derive(Default)]
pub(crate) struct AssistantCursor {
    /// The block handed out next: 0 is the dispatch line, `i + 1` step `i`,
    /// one past the last step the tool reload line.
    next: usize,
    /// The steps whose blocks were handed out, in order.
    handed: Vec<StepKey>,
    /// Rows of this reply were handed out.
    started: bool,
    /// The state of block `next`.
    block: BlockState,
    /// Tool rows committed while running, whose finished rows are owed.
    owed: Vec<StepKey>,
    /// Commit the tool row at `next` now: a running row in its running
    /// form, a landed one as it stands.
    force: bool,
}

/// What a step is, to find it again after a call made again under its id
/// moved the steps after it: a tool call by its id and the moment the
/// reducer saw it made (the call made again is a new step under the same
/// id), any other step by its kind (only tool steps are ever removed).
#[derive(Clone, Debug, PartialEq, Eq)]
enum StepKey {
    Tool(String, Option<Duration>),
    Other(Kind),
}

impl StepKey {
    fn of(step: &Step) -> Self {
        match step {
            Step::Tool(tool) => Self::Tool(tool.id.clone(), tool.started),
            other => Self::Other(step_kind(other)),
        }
    }

    fn is(&self, step: &Step) -> bool {
        match (self, step) {
            (Self::Tool(id, started), Step::Tool(tool)) => {
                *id == tool.id && *started == tool.started
            }
            (Self::Other(kind), step) => *kind == step_kind(step),
            (Self::Tool(..), _) => false,
        }
    }
}

fn step_kind(step: &Step) -> Kind {
    match step {
        Step::Thinking(_) => Kind::Thinking,
        Step::Text(_) => Kind::Text,
        Step::Update(_) => Kind::Update,
        Step::Tool(_) => Kind::Tool,
        Step::Error(_) => Kind::Error,
    }
}

#[derive(Default)]
struct BlockState {
    /// The step this state belongs to.
    key: Option<StepKey>,
    /// Rows of the block were handed out, its leading blank row with them.
    lead_done: bool,
    /// The markdown of a reply, update or full reasoning block.
    stream: Option<MarkdownStream>,
    /// Bytes of the step's text pushed into `stream`.
    pushed: usize,
}

/// One block's rows.
struct Block {
    kind: Kind,
    final_rows: Vec<Row>,
    live_rows: Vec<Row>,
    /// Every row of the block is final and handed out.
    done: bool,
    /// The tool row was committed early, as it stood.
    forced: bool,
    wants_highlighter: bool,
}

impl Block {
    fn of(kind: Kind, final_rows: Vec<Row>, live_rows: Vec<Row>) -> Self {
        Self {
            kind,
            done: live_rows.is_empty(),
            final_rows,
            live_rows,
            forced: false,
            wants_highlighter: false,
        }
    }
}

impl AssistantCursor {
    /// Marks the tool row at the frontier that waits in the live region (a
    /// running call, or a landed one awaiting its extras) to be committed
    /// as it stands, if the frontier is one whose rows were not handed out.
    pub(crate) fn force_running(&mut self, message: &AssistantMessage) -> bool {
        let Some(step) = self.next.checked_sub(1) else {
            return false;
        };
        let waiting = match message.steps.get(step) {
            Some(Step::Tool(tool)) => in_flight(tool) || awaiting_extras(message, tool),
            _ => false,
        };
        if waiting && !self.force && !self.block.lead_done {
            self.force = true;
            return true;
        }
        false
    }

    /// Finds the steps handed out again in `message`. A call made again
    /// under its id removes the earlier call and appends the new one, so
    /// the steps after a removed call move up one: a handed-out step no
    /// longer where it was is that removed call. Its row stays printed,
    /// nothing is owed for it any more, and rendering goes on from the
    /// first step not handed out.
    fn resync(&mut self, message: &AssistantMessage) {
        let before = self.handed.len();
        let mut at = 0;
        let owed = &mut self.owed;
        self.handed.retain(|key| {
            let kept = message.steps.get(at).is_some_and(|step| key.is(step));
            if kept {
                at += 1;
            } else {
                owed.retain(|owed| owed != key);
            }
            kept
        });
        self.next -= before - self.handed.len();
    }
}

fn in_flight(tool: &ToolStep) -> bool {
    matches!(tool.status, ToolStatus::Running | ToolStatus::Pending)
}

/// The server sends a call's extras (its `workspace_artifact` events) right
/// after its result, before anything else, so a landed call can still gain
/// artifacts until the reply does something at a later clock reading:
/// output, a call, a result or a model call all move `phase_since`, an
/// artifact does not. Until then (or until the live region runs out of
/// room, or the reply settles) its row waits in the live region, so the row
/// printed carries them. Judged on the reducer's clock (`ended`), which a
/// reply still open has; a call without it is final once landed.
fn awaiting_extras(message: &AssistantMessage, tool: &ToolStep) -> bool {
    tool.ended
        .is_some_and(|landed| !in_flight(tool) && message.phase_since <= landed)
}

/// Renders `message` from `cursor` on into `sink`. `open`: the reply is not
/// settled (`Session::settled_len`), so output and tool results can still
/// reach it. Returns whether the reply is handed out completely and can no
/// longer change.
pub(crate) fn render(
    message: &AssistantMessage,
    open: bool,
    cursor: &mut AssistantCursor,
    sink: &mut Sink,
    ctx: &TranscriptCtx<'_>,
) -> bool {
    cursor.resync(message);
    let blocks = message.steps.len() + 2;
    let mut started = cursor.started;
    let mut index = cursor.next;
    while index < blocks {
        let frontier = !sink.blocked && index == cursor.next;
        if frontier && !cursor.block.lead_done {
            started |= settle_owed(message, open, cursor, sink, ctx);
        }
        let mut scratch = BlockState::default();
        let (state, force) = if frontier {
            (&mut cursor.block, cursor.force)
        } else {
            (&mut scratch, false)
        };
        let block = render_block(message, index, open, state, force, ctx);
        let lead_done = state.lead_done;
        sink.wants_highlighter |= block.wants_highlighter;
        let has_rows = !block.final_rows.is_empty() || !block.live_rows.is_empty();
        // The reload line sits right under the reply (Python's replay).
        let lead = if block.kind == Kind::Reload && started {
            Lead::None
        } else {
            Lead::Block {
                first_of_entry: !started,
            }
        };
        let committed = sink.block(
            block.kind,
            lead,
            lead_done,
            block.final_rows,
            block.live_rows,
            Spacing::After(block.kind),
        );
        started |= has_rows;
        if frontier {
            if committed {
                cursor.block.lead_done = true;
                cursor.started = true;
            }
            if block.forced {
                cursor.owed.extend(cursor.block.key.clone());
                cursor.force = false;
            }
            if block.done {
                if let Some(step) = index.checked_sub(1).and_then(|at| message.steps.get(at)) {
                    cursor.handed.push(StepKey::of(step));
                }
                cursor.next += 1;
                cursor.block = BlockState::default();
                cursor.force = false;
            } else {
                sink.blocked = true;
            }
        }
        index += 1;
    }
    if !sink.blocked && cursor.next == blocks {
        settle_owed(message, open, cursor, sink, ctx);
    }
    if open {
        // Output still to come belongs before anything after this reply.
        sink.blocked = true;
    }
    !open && cursor.next == blocks && cursor.owed.is_empty() && !sink.blocked
}

/// Commits the finished rows owed for tool rows committed while running:
/// those whose call landed, or all of them once the reply closed. Returns
/// whether rows were added.
fn settle_owed(
    message: &AssistantMessage,
    open: bool,
    cursor: &mut AssistantCursor,
    sink: &mut Sink,
    ctx: &TranscriptCtx<'_>,
) -> bool {
    let mut added = false;
    for key in std::mem::take(&mut cursor.owed) {
        // Owed rows are for steps handed out, which `resync` just found.
        let Some(tool) = message.steps.iter().find_map(|step| match step {
            Step::Tool(tool) if key.is(step) => Some(tool),
            _ => None,
        }) else {
            continue;
        };
        if open && (in_flight(tool) || awaiting_extras(message, tool)) {
            cursor.owed.push(key);
            continue;
        }
        sink.block(
            Kind::Tool,
            Lead::Block {
                first_of_entry: false,
            },
            false,
            vec![tool_row(tool, ctx, None)],
            Vec::new(),
            Spacing::After(Kind::Tool),
        );
        added = true;
    }
    added
}

fn render_block(
    message: &AssistantMessage,
    index: usize,
    open: bool,
    state: &mut BlockState,
    force: bool,
    ctx: &TranscriptCtx<'_>,
) -> Block {
    let Some(step_index) = index.checked_sub(1) else {
        return dispatch(message, open, ctx);
    };
    let Some(step) = message.steps.get(step_index) else {
        return reload(message, open, ctx);
    };
    // A step can only change while it is the reply's last one (tool calls
    // aside, which change by id until they land).
    let closed = !open || step_index + 1 < message.steps.len();
    let kind = step_kind(step);
    if !state.key.as_ref().is_some_and(|key| key.is(step)) {
        *state = BlockState {
            key: Some(StepKey::of(step)),
            ..BlockState::default()
        };
    }
    match step {
        // Blank reasoning shows as its preview in either mode.
        Step::Thinking(text) if ctx.options.verbose && !text.trim().is_empty() => {
            let mut block = markdown(kind, text, "", closed, state, thinking_width(ctx), ctx);
            let style = thinking_style(ctx);
            let bar = bar(ctx);
            let width = ctx.render.width.max(1);
            for rows in [&mut block.final_rows, &mut block.live_rows] {
                let laid = std::mem::take(rows);
                rows.extend(
                    laid.into_iter()
                        .map(|row| reasoning_row(row, bar, style, width)),
                );
            }
            block
        }
        Step::Thinking(text) => thinking_preview(text, closed, ctx),
        Step::Text(text) => markdown(kind, text, "", closed, state, ctx.render.width, ctx),
        Step::Update(text) => markdown(
            kind,
            text,
            UPDATE_LABEL,
            closed,
            state,
            ctx.render.width,
            ctx,
        ),
        Step::Tool(tool) if open && in_flight(tool) => {
            if force {
                let mut block = Block::of(kind, vec![tool_row(tool, ctx, None)], Vec::new());
                block.forced = true;
                block
            } else {
                Block::of(kind, Vec::new(), vec![tool_row(tool, ctx, ctx.now)])
            }
        }
        Step::Tool(tool) if open && !force && awaiting_extras(message, tool) => {
            Block::of(kind, Vec::new(), vec![tool_row(tool, ctx, None)])
        }
        Step::Tool(tool) => Block::of(kind, vec![tool_row(tool, ctx, None)], Vec::new()),
        Step::Error(text) => {
            let style = Style::fg(ctx.render.theme.error);
            let rows = indented_block(&format!("Error: {text}"), style, ctx.render.width.max(1));
            Block::of(kind, rows, Vec::new())
        }
    }
}

/// `  Response from <title> (<id>)` for a dispatched turn. The dispatch
/// event leads the stream, so the line is decided once output began or the
/// reply closed; until then it may still come, or change.
fn dispatch(message: &AssistantMessage, open: bool, ctx: &TranscriptCtx<'_>) -> Block {
    let decided = !open || !message.steps.is_empty();
    let Some(dispatch) = &message.dispatch else {
        let mut block = Block::of(Kind::Dispatch, Vec::new(), Vec::new());
        block.done = decided;
        return block;
    };
    let width = ctx.render.width.max(1);
    let label = truncate(&collapse(&dispatch.label()), width.saturating_sub(2).max(1));
    let style = Style::fg(ctx.render.theme.assistant_header).attr(Attrs::BOLD);
    let row = vec![fit_row(
        [Span::plain("  "), Span::styled(label, style)],
        width,
    )];
    if decided {
        Block::of(Kind::Dispatch, row, Vec::new())
    } else {
        Block::of(Kind::Dispatch, Vec::new(), row)
    }
}

/// `Tools reloaded: a, b` right under the reply, for tools reloaded during
/// it, as the Python client's replay draws it (`_assistant_lines`). Final
/// once the reply closed: until then output can still come before it.
fn reload(message: &AssistantMessage, open: bool, ctx: &TranscriptCtx<'_>) -> Block {
    let rows = message
        .tool_reload
        .as_ref()
        .map_or_else(Vec::new, |reload| {
            indented_block(
                &tools_reloaded(&reload.tools),
                Style::fg(ctx.render.theme.diagnostic),
                ctx.render.width.max(1),
            )
        });
    let mut block = if open {
        Block::of(Kind::Reload, Vec::new(), rows)
    } else {
        Block::of(Kind::Reload, rows, Vec::new())
    };
    block.done = !open;
    block
}

/// A markdown block. Rows settle as the stream judges them; the block is
/// done once its step closed and every row was handed out.
fn markdown(
    kind: Kind,
    source: &str,
    label: &str,
    closed: bool,
    state: &mut BlockState,
    width: usize,
    ctx: &TranscriptCtx<'_>,
) -> Block {
    let stream = state.stream.get_or_insert_with(|| {
        let mut stream = MarkdownStream::new();
        stream.push(label);
        stream
    });
    if let Some(fresh) = source.get(state.pushed..) {
        stream.push(fresh);
        state.pushed = source.len();
    }
    if closed && !stream.is_flushed() {
        stream.flush();
    }
    let render = RenderCtx {
        width: width.max(1),
        ..ctx.render
    };
    let (final_rows, live_rows) = stream.frame(&render);
    Block {
        kind,
        done: closed && stream.is_finished(),
        final_rows,
        live_rows,
        forced: false,
        wants_highlighter: stream.wants_highlighter(),
    }
}

fn bar(ctx: &TranscriptCtx<'_>) -> &'static str {
    if ctx.render.caps.unicode {
        "│ "
    } else {
        "| "
    }
}

fn thinking_style(ctx: &TranscriptCtx<'_>) -> Style {
    Style::fg(ctx.render.theme.thinking).attr(Attrs::ITALIC)
}

/// Full reasoning is laid out four columns narrower than the terminal and
/// shown behind `  │ `.
fn thinking_width(ctx: &TranscriptCtx<'_>) -> usize {
    ctx.render.width.saturating_sub(4).max(1)
}

/// One row of full reasoning: the markdown gutter (the two unstyled columns
/// that open a prose row; code rows have none) replaced by `  │ `, the text
/// in the reasoning color, italic. Blank rows stay blank.
fn reasoning_row(row: Row, bar: &str, style: Style, width: usize) -> Row {
    if row.text().trim().is_empty() {
        return Row::blank();
    }
    let mut spans = row.spans;
    if let Some(first) = spans.first_mut()
        && first.style.is_plain()
        && first.link.is_none()
        && let Some(rest) = first.text.strip_prefix("  ")
    {
        first.text = rest.to_owned();
        if first.text.is_empty() {
            spans.remove(0);
        }
    }
    let mut out = vec![Span::plain("  "), Span::styled(bar, style)];
    out.extend(spans.into_iter().map(|span| Span {
        style: Style {
            fg: style.fg,
            attrs: span.style.attrs.with(Attrs::ITALIC),
            ..span.style
        },
        ..span
    }));
    fit_row(out, width)
}

/// The one-row reasoning preview: `  │ ` and the reasoning folded to one
/// line, cut with `...`. Final once the reasoning closed, or once it is too
/// long for the row (more text can no longer change what shows).
fn thinking_preview(source: &str, closed: bool, ctx: &TranscriptCtx<'_>) -> Block {
    let width = ctx.render.width.max(1);
    let budget = thinking_width(ctx);
    let folded = collapse(source);
    let preview = if folded.is_empty() {
        "...".to_owned()
    } else if folded.ends_with("...") {
        truncate(&folded, budget)
    } else {
        truncate(&format!("{folded}..."), budget)
    };
    let row = fit_row(
        [
            Span::plain("  "),
            Span::styled(format!("{}{preview}", bar(ctx)), thinking_style(ctx)),
        ],
        width,
    );
    if closed || text::width(&folded) > budget {
        Block::of(Kind::Thinking, vec![row], Vec::new())
    } else {
        Block::of(Kind::Thinking, Vec::new(), vec![row])
    }
}
