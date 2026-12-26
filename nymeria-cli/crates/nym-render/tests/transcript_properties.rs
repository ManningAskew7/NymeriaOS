//! Property tests over generated transcripts, status bars and welcome
//! panels with hostile text (escape sequences, bidi overrides, very long
//! tokens, CJK, emoji, empty strings) at widths 1 to 200. EBn is behavior n
//! of `PLAN.md` section 6.
//!
//! - R1 and EB20: no row is wider than the width, none ends in a space, no
//!   span carries a control, bidi or other unsafe character, nothing panics.
//! - EB19: a session reduced event by event (calls made again under their
//!   id, absorbed input, autonomous tasks and notices mid-reply included,
//!   the clock moving on most events), rendered frame by frame with
//!   committed rows kept, always equals the render of the same entries from
//!   data, and with a live region of a few rows differs only in tool rows;
//!   once the reducer settled everything, nothing is left provisional.
//!   Command exchanges added at any point (mid-reply included) keep both.
//! - R2: the status bar fits by priority drop and keeps its notice.
//! - R3: the welcome panel fits at every width, and so does one built
//!   from any overview.
//!
//! Failures are not persisted: a real regression becomes a named test.

mod transcript_support;

use std::time::Duration;

use nym_core::event::JsonMap;
use nym_core::row::Row;
use nym_core::state::{
    AssistantMessage, Attachment, CommandExchange, CommandLevel, Compaction, Dispatch, Entry,
    MessageStatus, Notice, NoticeKind, Outcome, Phase, Session, Step, ToolStatus, ToolStep,
    TurnSummary, UserMessage,
};
use nym_core::turn::TurnStream;
use nym_render::status::{
    Activity, ActivityPhase, Connection, Cwd, NoticeLevel, SegmentKey, SegmentRef, StatusNotice,
    UsageFigures,
};
use nym_render::welcome::{
    AccountInfo, CallableInfo, LabelCount, SkillCounts, Starter, ThreadCounts, ToolCounts,
    UserInfo, WelcomeContext,
};
use nym_render::{
    BarCtx, OverviewSections, RenderCaps, StatusInput, TranscriptOptions, TranscriptView,
    WelcomeInfo, render_transcript, status_bar, turn_summary, welcome_panel,
};
use proptest::prelude::*;
use proptest::test_runner::TestCaseError;
use serde_json::{Value, json};
use transcript_support::{ASCII, UNICODE, check_rows, theme, transcript_ctx};

const HOSTILE: &[&str] = &[
    "",
    "plain words",
    " ",
    "\n",
    "\n\n",
    "\t",
    "\r\n",
    "\r",
    "\u{1b}[31m",
    "\u{1b}[2J",
    "\u{1b}]8;;https://evil.example\u{7}",
    "\u{1b}]0;title",
    "\u{1b}P",
    "\u{9b}31m",
    "\u{7}",
    "\u{0}",
    "\u{7f}",
    "\u{202e}",
    "\u{2066}",
    "\u{2028}",
    "\u{200b}",
    "\u{feff}",
    "&#27;[2J",
    "&#13;",
    "&#x2028;",
    "日本語のテキスト",
    "😀",
    "👩‍💻",
    "e\u{301}",
    "1\u{fe0f}\u{20e3}",
    "**bold**",
    "`code`",
    "\n```\nfenced\n",
    "\n```py\nx = 1\n```\n",
    "# heading",
    "\n- item",
    "\n1. step",
    "\n> quote",
    "| a | b |\n|---|---|\n| 1 | 2 |",
    "[link](https://example.com)",
    "...",
    "supercalifragilisticexpialidocious_and_then_some_more_without_any_break_at_all",
    "https://example.com/a/very/long/path/that/goes/on/and/on/without/spaces/at/all",
];

fn hostile() -> impl Strategy<Value = String> {
    prop::collection::vec(0..HOSTILE.len(), 0..6)
        .prop_map(|picks| picks.into_iter().map(|pick| HOSTILE[pick]).collect())
}

/// Command output: the shapes a command body takes (the outcome
/// artifacts, aligned rows, tables, fences with and without a language,
/// lists, headings, rules) mixed with hostile text.
const COMMAND_PIECES: &[&str] = &[
    "**Done.** ",
    "**Error:** ",
    "**Warning:**",
    "Provider:   anthropic\n",
    "    indented    row\n",
    "| a | b |\n|---|:---:|\n| 1 | 2 |\n",
    "```\ncode\tline\n```\n",
    "```rust\nfn main() {}\n```\n",
    "- item\n- other\n",
    "1. first\n",
    "### Heading\n",
    "## Model   aligned\n",
    "---\n",
    "> quote\n",
    "**bold** *it* `code` [link](https://x.example) <https://y.example>\n",
    "\n",
    "\n\n",
];

fn command_output() -> impl Strategy<Value = String> {
    prop::collection::vec(
        prop_oneof![
            2 => (0..COMMAND_PIECES.len()).prop_map(|pick| COMMAND_PIECES[pick].to_owned()),
            1 => hostile(),
        ],
        0..8,
    )
    .prop_map(|pieces| pieces.concat())
}

fn command_level() -> impl Strategy<Value = CommandLevel> {
    prop_oneof![
        Just(CommandLevel::Info),
        Just(CommandLevel::Success),
        Just(CommandLevel::Warning),
        Just(CommandLevel::Error),
    ]
}

fn exchange() -> impl Strategy<Value = CommandExchange> {
    (
        hostile(),
        command_output(),
        command_level(),
        prop::collection::vec(hostile(), 0..2),
    )
        .prop_map(|(line, output, level, notes)| CommandExchange {
            line: format!("/{line}"),
            output,
            level,
            notes,
        })
}

fn json_value() -> impl Strategy<Value = Value> {
    let leaf = prop_oneof![
        Just(Value::Null),
        any::<bool>().prop_map(Value::from),
        any::<i64>().prop_map(Value::from),
        (-1e9f64..1e9).prop_map(Value::from),
        hostile().prop_map(Value::from),
    ];
    leaf.prop_recursive(2, 12, 4, |inner| {
        prop_oneof![
            prop::collection::vec(inner.clone(), 0..4).prop_map(Value::Array),
            prop::collection::vec((hostile(), inner), 0..4)
                .prop_map(|pairs| Value::Object(pairs.into_iter().collect())),
        ]
    })
}

fn json_map() -> impl Strategy<Value = JsonMap> {
    prop::collection::vec((hostile(), json_value()), 0..4)
        .prop_map(|pairs| pairs.into_iter().collect())
}

fn tool_status() -> impl Strategy<Value = ToolStatus> {
    prop_oneof![
        Just(ToolStatus::Pending),
        Just(ToolStatus::Running),
        Just(ToolStatus::Success),
        Just(ToolStatus::Error),
        Just(ToolStatus::Cancelled),
    ]
}

fn step() -> impl Strategy<Value = Step> {
    prop_oneof![
        hostile().prop_map(Step::Thinking),
        hostile().prop_map(Step::Text),
        hostile().prop_map(Step::Update),
        hostile().prop_map(Step::Error),
        (
            hostile(),
            hostile(),
            json_map(),
            json_value(),
            tool_status(),
            prop::option::of(-5i64..200_000),
            prop::collection::vec((hostile(), hostile()), 0..3),
        )
            .prop_map(|(id, name, args, result, status, duration_ms, artifacts)| {
                Step::Tool(Box::new(ToolStep {
                    id,
                    name,
                    args,
                    result,
                    status,
                    artifacts: artifacts
                        .into_iter()
                        .map(|(path, name)| nym_core::state::Artifact {
                            path,
                            name,
                            ..nym_core::state::Artifact::default()
                        })
                        .collect(),
                    duration_ms,
                    started: Some(Duration::from_millis(500)),
                    ended: Some(Duration::from_millis(1_700)),
                }))
            }),
    ]
}

fn notice_kind() -> impl Strategy<Value = NoticeKind> {
    prop_oneof![
        (hostile(), any::<i64>(), any::<bool>()).prop_map(|(summary, removed, resumed)| {
            NoticeKind::Compaction(Compaction {
                summary,
                messages_removed: removed,
                auto_resumed: resumed,
            })
        }),
        Just(NoticeKind::IterationLimit),
        Just(NoticeKind::TurnRewound),
        Just(NoticeKind::TurnStopped),
        Just(NoticeKind::ToolReload),
        Just(NoticeKind::Autonomous),
        Just(NoticeKind::ProviderStatus),
        Just(NoticeKind::QueuedInput),
        Just(NoticeKind::System),
    ]
}

fn outcome() -> impl Strategy<Value = Outcome> {
    prop_oneof![
        Just(Outcome::None),
        Just(Outcome::Complete),
        Just(Outcome::Cancelled),
        Just(Outcome::Error),
    ]
}

fn entry() -> impl Strategy<Value = Entry> {
    prop_oneof![
        (hostile(), prop::collection::vec(hostile(), 0..3)).prop_map(|(text, names)| {
            Entry::User(UserMessage {
                text,
                attachments: names
                    .into_iter()
                    .map(|name| Attachment {
                        name,
                        mime_type: String::new(),
                        path: None,
                    })
                    .collect(),
                context_summary: String::new(),
                ..UserMessage::default()
            })
        }),
        (
            prop_oneof![
                Just(MessageStatus::Streaming),
                Just(MessageStatus::Complete),
                Just(MessageStatus::Error),
            ],
            prop::collection::vec(step(), 0..6),
            prop::option::of((hostile(), hostile())),
        )
            .prop_map(|(status, steps, dispatch)| {
                let mut message = AssistantMessage::new(Phase::Typing, Duration::ZERO);
                message.status = status;
                message.steps = steps;
                message.dispatch = dispatch.map(|(thread_id, title)| Dispatch {
                    thread_id,
                    title,
                    ..Dispatch::default()
                });
                Entry::Assistant(message)
            }),
        (
            notice_kind(),
            hostile(),
            hostile(),
            prop::collection::vec(hostile(), 0..3)
        )
            .prop_map(|(kind, text, source, tools)| {
                Entry::Notice(Notice {
                    kind,
                    text,
                    dedupe_key: None,
                    details: json!({"source": source, "tools": tools})
                        .as_object()
                        .cloned()
                        .unwrap_or_default(),
                })
            }),
        (
            prop::option::of(0u64..10_000_000),
            outcome(),
            hostile(),
            json_map(),
            prop::option::of(-10.0f64..500.0),
        )
            .prop_map(|(duration, outcome, model, mut stats, rate)| {
                if let Some(rate) = rate {
                    stats.insert("tokens_per_second".to_owned(), Value::from(rate));
                }
                Entry::TurnSummary(TurnSummary {
                    duration: duration.map(Duration::from_millis),
                    outcome,
                    model,
                    context_stats: stats,
                    scripts: Vec::new(),
                })
            }),
        exchange().prop_map(Entry::Command),
    ]
}

fn caps() -> impl Strategy<Value = RenderCaps> {
    prop_oneof![Just(UNICODE), Just(ASCII)]
}

fn options() -> impl Strategy<Value = TranscriptOptions> {
    (
        any::<bool>(),
        prop_oneof![Just("❖"), Just(""), Just("日"), Just("\u{1b}[5m*")],
    )
        .prop_map(|(verbose, icon)| TranscriptOptions {
            verbose,
            tool_icon: icon.to_owned(),
            turn_layout: None,
        })
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 300,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// R1, EB20: any transcript at any width renders clean rows that fit.
    #[test]
    fn any_transcript_renders_clean_rows_that_fit(
        entries in prop::collection::vec(entry(), 0..8),
        width in 1usize..=200,
        caps in caps(),
        options in options(),
        now in prop::option::of(0u64..100_000),
        settled in 0usize..10,
    ) {
        let theme = theme();
        let ctx = transcript_ctx(width, &theme, caps, &options, now.map(Duration::from_millis));
        let rows = render_transcript(&entries, settled, &ctx);
        check_rows(&rows, width, "transcript");
    }
}

// ----- EB19 over generated sessions -------------------------------------- //

/// One thing that happens in a session: a stream payload, a new turn, or
/// time passing.
#[derive(Clone, Debug)]
enum Op {
    Start(String),
    Thinking(String),
    Text(String),
    Update(String),
    /// A tool call with these arguments: a new call, or (`Some`) a call
    /// made again under an id issued before, which the reducer moves to
    /// the end of the reply.
    Call(Option<usize>, String),
    Result(usize, &'static str, String, Option<i64>),
    /// A workspace artifact for the call that just landed, as the server
    /// sends it right after the result; nothing when no call just landed.
    Artifact(String),
    Error(String),
    Notice(usize, String),
    /// Queued input the turn absorbed: the user's own message, or input
    /// from another source.
    Absorb(bool, String),
    TaskStart(String),
    TaskDone(bool, String),
    /// The next model call starts (`llm_call_started`), or its tool call
    /// streams in (`tool_call_delta`): the reply moves on without a step.
    ModelCall(bool),
    Dispatch(String),
    Done,
    Tick(u64),
    /// A command's result added to the transcript (`Session::command`),
    /// during a reply or between turns.
    Command(CommandExchange),
}

const STATUSES: [&str; 6] = [
    "success",
    "error",
    "cancelled",
    "running",
    "pending",
    "failed",
];

fn op() -> impl Strategy<Value = Op> {
    prop_oneof![
        1 => hostile().prop_map(Op::Start),
        3 => hostile().prop_map(Op::Thinking),
        6 => hostile().prop_map(Op::Text),
        2 => hostile().prop_map(Op::Update),
        2 => hostile().prop_map(|args| Op::Call(None, args)),
        1 => (0usize..8, hostile()).prop_map(|(which, args)| Op::Call(Some(which), args)),
        2 => (0usize..8, 0..STATUSES.len(), hostile(), prop::option::of(0i64..20_000))
            .prop_map(|(which, status, result, ms)| Op::Result(which, STATUSES[status], result, ms)),
        2 => hostile().prop_map(Op::Artifact),
        1 => hostile().prop_map(Op::Error),
        2 => (0usize..5, hostile()).prop_map(|(kind, text)| Op::Notice(kind, text)),
        1 => (any::<bool>(), hostile()).prop_map(|(user, text)| Op::Absorb(user, text)),
        1 => hostile().prop_map(Op::TaskStart),
        1 => (any::<bool>(), hostile()).prop_map(|(error, text)| Op::TaskDone(error, text)),
        1 => any::<bool>().prop_map(Op::ModelCall),
        1 => hostile().prop_map(Op::Dispatch),
        1 => Just(Op::Done),
        1 => (1u64..5_000).prop_map(Op::Tick),
        1 => exchange().prop_map(Op::Command),
    ]
}

/// An op, the clock step before it (0 for events of one network read), and
/// whether a frame follows it (frames skip some events, as a real frame
/// rate does).
fn timed_op() -> impl Strategy<Value = (Op, u64, bool)> {
    (
        op(),
        prop_oneof![1 => Just(0u64), 3 => 1u64..400],
        prop_oneof![3 => Just(true), 1 => Just(false)],
    )
}

/// The calls of a generated session. Every tool call event gets a name of
/// its own (`c1`, `c2`, ...), so a test can tell tool rows and the call
/// behind each apart.
#[derive(Default)]
struct Calls {
    /// Calls in flight: a call's result lands once (a running or pending
    /// result keeps it in flight).
    open: Vec<String>,
    issued: usize,
    named: usize,
    /// The name each id was last called under.
    names: Vec<(String, String)>,
    /// The call that landed with the last payload, the one artifacts can
    /// follow.
    landed: Option<String>,
    /// Names of calls made again under their id: the reducer removed them
    /// from their reply, and a row printed for one stays printed.
    gone: Vec<String>,
}

impl Calls {
    fn name(&mut self, id: &str) -> String {
        self.named += 1;
        let name = format!("c{}", self.named);
        match self.names.iter_mut().find(|(known, _)| known == id) {
            Some((_, old)) => self.gone.push(std::mem::replace(old, name.clone())),
            None => self.names.push((id.to_owned(), name.clone())),
        }
        name
    }

    fn name_of(&self, id: &str) -> String {
        self.names
            .iter()
            .find(|(known, _)| known == id)
            .map(|(_, name)| name.clone())
            .unwrap_or_default()
    }
}

/// The wire payload for `op`, when it is one.
fn payload(op: &Op, calls: &mut Calls) -> Option<Value> {
    if let Op::Artifact(name) = op {
        let id = calls.landed.clone()?;
        return Some(json!({"type": "workspace_artifact", "tool_call_id": id,
            "tool_name": calls.name_of(&id), "path": format!("out/{name}"), "name": name,
            "mime_type": "text/plain", "size_bytes": 12}));
    }
    calls.landed = None;
    Some(match op {
        Op::Thinking(text) => json!({"type": "thinking", "content": text}),
        Op::Update(text) => json!({"type": "thinking", "content": text, "update": true}),
        Op::Text(text) => json!({"type": "response", "content": text}),
        Op::Call(again, args) => {
            let id = match again {
                None => {
                    calls.issued += 1;
                    format!("call-{}", calls.issued)
                }
                Some(_) if calls.issued == 0 => return None,
                Some(which) => format!("call-{}", 1 + which % calls.issued),
            };
            if !calls.open.contains(&id) {
                calls.open.push(id.clone());
            }
            let name = calls.name(&id);
            json!({"type": "tool_call", "id": id, "name": name, "args": {"command": args}})
        }
        Op::Result(which, status, result, ms) => {
            let at = which % calls.open.len().max(1);
            let id = calls.open.get(at)?.clone();
            if !matches!(*status, "running" | "pending") {
                calls.open.remove(at);
                calls.landed = Some(id.clone());
            }
            json!({"type": "tool_result", "id": id, "name": calls.name_of(&id),
                   "result": result, "status": status, "duration_ms": ms})
        }
        Op::Error(text) => json!({"type": "error", "content": text, "code": "agent_runtime_error"}),
        Op::Notice(kind, text) => match kind {
            0 => json!({"type": "iteration_limit", "content": text, "max_iterations": 25}),
            1 => json!({"type": "compacted", "summary": text, "messages_removed": 3}),
            2 => json!({"type": "tool_reload", "tools": [text], "source": "skill"}),
            3 => json!({"type": "provider_retry", "model": text, "attempt": 1,
                        "max_retries": 3, "reason": "overloaded"}),
            _ => json!({"type": "notice", "content": text}),
        },
        Op::Absorb(user, text) => json!({"type": "prompt_injected", "prompts": [{
            "source": if *user { "user" } else { "todo" }, "text": text, "prompt_id": ""}]}),
        Op::TaskStart(text) => {
            calls.open.clear();
            json!({"type": "task_started", "task_id": "t1", "prompt": text, "source": "todo"})
        }
        Op::TaskDone(error, text) => {
            calls.open.clear();
            json!({"type": "task_completed", "task_id": "t1", "content": text, "error": error})
        }
        Op::ModelCall(true) => json!({"type": "llm_call_started", "reasoning": true}),
        Op::ModelCall(false) => json!({"type": "tool_call_delta", "content": "{"}),
        Op::Dispatch(title) => {
            json!({"type": "dispatched", "target_thread_id": "thread-9", "title": title})
        }
        Op::Done => json!({"type": "done", "context_stats": {
            "tokens_per_second": 42.0, "total_tokens": 1200, "context_limit": 200000}}),
        Op::Start(_) | Op::Tick(_) | Op::Artifact(_) | Op::Command(_) => return None,
    })
}

/// Whether `row` shows the call named `name` (` c12(`, or ` c12` ending
/// the row or followed by a space when the call has no arguments).
fn shows_call(row: &str, name: &str) -> bool {
    row.match_indices(&format!(" {name}")).any(|(at, found)| {
        matches!(
            row[at + found.len()..].chars().next(),
            None | Some('(' | ' ')
        )
    })
}

/// Whether `row` is a tool row: it shows some call `c<digits>`.
fn is_tool_row(row: &str) -> bool {
    row.match_indices(" c").any(|(at, _)| {
        let rest = &row[at + 2..];
        let digits = rest.chars().take_while(char::is_ascii_digit).count();
        digits > 0 && matches!(rest[digits..].chars().next(), None | Some('(' | ' '))
    })
}

/// The rows that are not blank and not dropped by `drop`, as text.
fn kept(rows: &[Row], drop: impl Fn(&str) -> bool) -> Vec<String> {
    rows.iter()
        .map(Row::text)
        .filter(|row| !row.is_empty() && !drop(row))
        .collect()
}

/// Reduces `steps` event by event (the real reducer, payloads as the wire
/// sends them), framing as each step says with committed rows kept, and
/// compares what was printed plus the live region with the render of the
/// entries from data after every frame:
/// - with no budget, exactly; once a call was made again under its id, the
///   rows of the calls it replaced (printed, they stay) and blank rows are
///   left out of the comparison;
/// - with a budget, tool rows and blank rows are left out (the registered
///   exception: a tool row committed early for room).
///
/// Either way, once the reducer settled everything nothing is left
/// provisional.
fn check_session(
    first: &str,
    steps: &[(Op, u64, bool)],
    width: usize,
    caps: RenderCaps,
    options: &TranscriptOptions,
    budget: usize,
) -> Result<(), TestCaseError> {
    let theme = theme();
    let thread = "thread-1";
    let mut session = Session::new(Some(thread.to_owned()));
    let _ = session.start_turn(first, Vec::new(), Duration::ZERO);
    let mut stream = TurnStream::new(thread);
    let mut calls = Calls::default();
    let mut now = Duration::ZERO;
    let mut seq = 0;
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    let last = (Op::Done, 1, true);
    for (op, ms, frame) in steps.iter().chain([&last]) {
        now += Duration::from_millis(*ms);
        match op {
            Op::Start(text) => {
                let _ = session.start_turn(text, Vec::new(), now);
                stream = TurnStream::new(thread);
                calls.open.clear();
                calls.landed = None;
            }
            Op::Tick(more) => now += Duration::from_millis(*more),
            Op::Command(exchange) => {
                let _ = session.command(exchange.clone());
            }
            // The dispatch event leads a dispatched turn's stream, before
            // any output.
            Op::Dispatch(_)
                if !matches!(session.transcript.last(),
                    Some(Entry::Assistant(reply)) if reply.steps.is_empty()) => {}
            _ => {
                if let Some(mut body) = payload(op, &mut calls) {
                    seq += 1;
                    body["thread_id"] = Value::from(thread);
                    body["seq"] = Value::from(seq);
                    if let Some(parsed) = stream.accept(&body.to_string()) {
                        let _ = session.apply(&parsed, now);
                    }
                }
            }
        }
        if !frame {
            continue;
        }
        let ctx = transcript_ctx(width, &theme, caps, options, Some(now));
        let settled = session.settled_len();
        let frame = view.frame_within(&session.transcript, settled, &ctx, budget);
        check_rows(&frame.committed, width, "committed");
        check_rows(&frame.live, width, "live");
        printed.extend(frame.committed);
        if settled == session.transcript.len() {
            prop_assert!(
                frame.live.is_empty(),
                "rows left provisional after everything settled"
            );
        }
        let shown: Vec<Row> = printed.iter().chain(&frame.live).cloned().collect();
        let fresh = render_transcript(&session.transcript, settled, &ctx);
        let report = || {
            format!(
                "after {op:?}\n--- live ---\n{}--- from data ---\n{}",
                transcript_support::annotate(&shown),
                transcript_support::annotate(&fresh),
            )
        };
        if budget < usize::MAX {
            prop_assert!(
                kept(&shown, is_tool_row) == kept(&fresh, is_tool_row),
                "{}",
                report()
            );
        } else if calls.gone.is_empty() {
            prop_assert!(shown == fresh, "{}", report());
        } else if width >= 16 {
            // Narrower, a tool row may be cut before the call's name.
            let gone = |row: &str| calls.gone.iter().any(|name| shows_call(row, name));
            prop_assert!(kept(&shown, gone) == kept(&fresh, gone), "{}", report());
        }
    }
    Ok(())
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 300,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// EB19: a live session's printed rows plus its live region always
    /// equal the render of its entries from data.
    #[test]
    fn live_frames_equal_the_render_from_data(
        first in hostile(),
        steps in prop::collection::vec(timed_op(), 1..40),
        width in 1usize..=200,
        caps in caps(),
        options in options(),
    ) {
        check_session(&first, &steps, width, caps, &options, usize::MAX)?;
    }

    /// EB19 with a live region of a few rows: forced commits change tool
    /// rows and blank rows only.
    #[test]
    fn with_little_room_only_tool_rows_differ(
        first in hostile(),
        steps in prop::collection::vec(timed_op(), 1..40),
        width in 16usize..=200,
        caps in caps(),
        options in options(),
        budget in 0usize..6,
    ) {
        check_session(&first, &steps, width, caps, &options, budget)?;
    }
}

// ----- R2: the status bar ------------------------------------------------ //

/// Literal segments, so the row can be read back: lowercase words with no
/// separator inside.
fn word() -> impl Strategy<Value = String> {
    "[a-z]{1,24}"
}

proptest! {
    #![proptest_config(ProptestConfig {
        cases: 400,
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    /// The row fits; the segments shown are whole and a leading run of the
    /// layout in order (a lower one never shows in place of a higher one),
    /// apart from the notice, which is cut rather than dropped, and the
    /// first segment, which is cut rather than leave the bar blank; the
    /// notice shows whenever the first segment leaves it the room the rule
    /// promises (the separator plus four columns).
    #[test]
    fn the_bar_drops_by_priority_and_keeps_its_notice(
        before in prop::collection::vec(word(), 0..5),
        after in prop::collection::vec(word(), 0..5),
        notice in "[A-Z][a-z]{0,70}",
        width in 1usize..=200,
        caps in caps(),
    ) {
        let theme = theme();
        let ctx = BarCtx { width, theme: &theme, caps, spinner: None };
        let input = StatusInput {
            notice: Some(StatusNotice { text: notice.clone(), level: NoticeLevel::Info }),
            ..StatusInput::default()
        };
        let mut layout: Vec<SegmentRef> = before.iter().cloned().map(SegmentRef::Text).collect();
        layout.push(SegmentRef::Key(SegmentKey::Notice));
        layout.extend(after.iter().cloned().map(SegmentRef::Text));
        let row = status_bar(&input, Some(&layout), &ctx);
        check_rows(std::slice::from_ref(&row), width, "bar");

        let shown_text = row.text();
        let shown: Vec<&str> = shown_text.split(" | ").collect();
        let mut words = before.iter().chain(&after);
        let mut notice_seen = false;
        for (index, piece) in shown.iter().enumerate() {
            let is_notice = !notice_seen
                && (notice.starts_with(*piece)
                    || piece.strip_suffix("...").is_some_and(|cut| notice.starts_with(cut)))
                && piece.starts_with(|c: char| c.is_ascii_uppercase());
            if is_notice {
                notice_seen = true;
                continue;
            }
            let expected = if notice_seen {
                after.get(index - 1 - before.len().min(index - 1))
            } else {
                words.next()
            };
            let Some(expected) = expected else {
                prop_assert!(false, "{piece:?} shown beyond the layout: {shown:?}");
                unreachable!();
            };
            let cut_first = index == 0 && shown.len() == 1 && expected.starts_with(
                piece.trim_end_matches('.'),
            );
            prop_assert!(
                piece == expected || cut_first,
                "{piece:?} is not the next segment {expected:?}: {shown:?} of {layout:?}"
            );
        }
        let joint = 3;
        let first = before.first().map_or(notice.len(), String::len);
        if before.is_empty() || width >= first + joint + 4 {
            prop_assert!(notice_seen, "the notice is gone at width {width}: {shown:?}");
        }
    }

    /// Segments whose data is missing are left out; with room for all,
    /// every segment with data shows, in the default order.
    #[test]
    fn missing_data_leaves_segments_out(
        model in any::<bool>(),
        reasoning in any::<bool>(),
        connection in any::<bool>(),
        context in any::<bool>(),
        active in prop::option::of(0i64..100),
        queued in 0usize..3,
    ) {
        let theme = theme();
        let ctx = BarCtx { width: 1_000, theme: &theme, caps: UNICODE, spinner: None };
        let stats = if context { json!({"total_tokens": 35_000}) } else { json!({}) };
        let input = StatusInput {
            activity: Some(Activity::Ready),
            usage: UsageFigures::from_stats(stats.as_object().expect("an object")),
            queued,
            model: model.then(|| "MODEL".to_owned()),
            reasoning: reasoning.then(|| "think EFFORT".to_owned()),
            active_threads: active,
            connection: connection.then_some(Connection::Local),
            ..StatusInput::default()
        };
        let row = status_bar(&input, None, &ctx).text();
        let mut expected = vec!["Ready".to_owned()];
        if model { expected.push(if reasoning { "MODEL/EFFORT" } else { "MODEL" }.to_owned()); }
        if context { expected.push("ctx 35k".to_owned()); }
        if queued > 0 { expected.push(format!("queued {queued}")); }
        if let Some(active) = active { expected.push(format!("Active threads {active}")); }
        if connection { expected.push("local".to_owned()); }
        prop_assert_eq!(row, expected.join(" | "));
    }

    /// Any input, hostile text included, gives a clean row that fits.
    #[test]
    fn any_bar_renders_a_clean_row_that_fits(
        texts in prop::collection::vec(hostile(), 6),
        stats in json_map(),
        width in 1usize..=200,
        caps in caps(),
        spinner in prop::option::of(any::<usize>()),
        elapsed in 0u64..10_000_000,
        layout in prop::option::of(prop::collection::vec(hostile(), 0..4)),
    ) {
        let theme = theme();
        let ctx = BarCtx { width, theme: &theme, caps, spinner };
        let input = StatusInput {
            activity: Some(Activity::Working {
                phase: ActivityPhase::Compacting,
                elapsed: Duration::from_millis(elapsed),
                detail: texts[0].clone(),
            }),
            notice: Some(StatusNotice { text: texts[1].clone(), level: NoticeLevel::Error }),
            usage: UsageFigures::from_stats(&stats),
            queued: 1,
            thread: Some(texts[2].clone()),
            model: Some(texts[3].clone()),
            reasoning: Some(texts[4].clone()),
            active_threads: Some(i64::MAX),
            connection: Some(Connection::Error),
            cwd: Some(Cwd { path: texts[5].clone(), home: Some(texts[2].clone()) }),
            scripts: vec![("clock".to_owned(), texts[5].clone())],
            ..StatusInput::default()
        };
        let layout: Option<Vec<SegmentRef>> = layout.map(|literals| {
            let mut refs = vec![SegmentRef::Script("clock".to_owned())];
            refs.extend(literals.into_iter().map(SegmentRef::Text));
            refs.extend(
                [SegmentKey::Notice, SegmentKey::Cost, SegmentKey::ContextBar,
                 SegmentKey::ContextWindow, SegmentKey::Brand, SegmentKey::TurnTime,
                 SegmentKey::Thread, SegmentKey::Model, SegmentKey::Reasoning,
                 SegmentKey::ContextPercent, SegmentKey::ContextTokens, SegmentKey::Tps,
                 SegmentKey::Cwd, SegmentKey::ModelEffort, SegmentKey::ContextUsage,
                 SegmentKey::ActiveThreads]
                    .map(SegmentRef::Key),
            );
            refs
        });
        let row = status_bar(&input, layout.as_deref(), &ctx);
        check_rows(std::slice::from_ref(&row), width, "bar");
        let summary = TurnSummary {
            duration: Some(Duration::from_millis(elapsed)),
            outcome: Outcome::Cancelled,
            model: texts[3].clone(),
            context_stats: stats,
            scripts: input.scripts.clone(),
        };
        if let Some(line) = turn_summary(&summary, layout.as_deref(), &ctx) {
            check_rows(&[line], width, "turn summary");
        }
    }

    /// R3: the welcome panel fits at every width, whatever the overview
    /// holds.
    #[test]
    fn the_welcome_panel_fits_at_every_width(
        texts in prop::collection::vec(hostile(), 12),
        counts in prop::collection::vec(any::<i64>(), 8),
        percent in prop::option::of(-1e3f64..1e6),
        some in any::<bool>(),
        no_thread in any::<bool>(),
        width in 1usize..=200,
        caps in caps(),
    ) {
        let info = WelcomeInfo {
            thread_id: texts[0].clone(),
            title: some.then(|| texts[1].clone()),
            platform: Some(texts[2].clone()),
            pinned: some,
            callable: some.then(|| CallableInfo { name: texts[3].clone(), team: texts[4].clone() }),
            provider: Some(texts[5].clone()),
            api_mode: some.then(|| texts[6].clone()),
            model: Some(texts[7].clone()),
            thinking: Some(texts[8].clone()),
            context: some.then_some(WelcomeContext {
                tokens: Some(counts[0]),
                limit: Some(counts[1]),
                percent,
                compactions: Some(counts[2]),
            }),
            tools: Some(ToolCounts { builtin: counts[3], mcp: counts[4], callable: counts[5] }),
            skills: some.then_some(SkillCounts { skills: counts[6], kits: counts[7] }),
            todos: Some(LabelCount { count: counts[0], labels: vec![texts[9].clone(), texts[10].clone()] }),
            triggers: Some(LabelCount { count: counts[1], labels: Vec::new() }),
            user: Some(UserInfo { name: texts[11].clone(), role: texts[1].clone() }),
            backend_url: texts[2].clone(),
            connection: if some { Connection::Disconnected } else { Connection::Ok { latency_ms: Some(5) } },
            flags: texts.clone(),
            failures: texts[3..6].to_vec(),
            account: no_thread.then(|| AccountInfo {
                threads: some.then_some(ThreadCounts { total: counts[0], working: counts[1] }),
                next_todo: some.then(|| texts[6].clone()),
                version: texts[7].clone(),
                starter: Some(Starter { question: texts[8].clone(), prompt: texts[9].clone() }),
            }),
        };
        let rows = welcome_panel(&info, width, caps);
        check_rows(&rows, width, "welcome");
    }

    /// Whatever the overview holds, under every key the mapping reads,
    /// mapping it never panics and the panel and bar built from it fit
    /// (R2, R3, EB20).
    #[test]
    fn any_overview_maps_to_a_panel_and_a_bar_that_fit(
        sections in prop::collection::vec(overview_section(), 11),
        starters in prop::collection::vec(overview_section(), 0..4),
        failed in prop::collection::btree_map(
            prop::sample::select(OVERVIEW_ERRORS).prop_map(str::to_owned),
            hostile(),
            0..4,
        ),
        thread_id in hostile(),
        width in 1usize..=200,
        caps in caps(),
    ) {
        let overview = OverviewSections {
            thread: &sections[0],
            context: &sections[1],
            config_summary: &sections[2],
            llm: &sections[3],
            callable: &sections[4],
            tools: &sections[5],
            skills: &sections[6],
            todos: &sections[7],
            triggers: &sections[8],
            user: &sections[9],
            threads: &sections[10],
            starters: &starters,
            section_errors: &failed,
        };
        let connection = Connection::Ok { latency_ms: Some(5) };
        let info = WelcomeInfo::from_overview(&overview, &thread_id, "https://api.test", connection);
        check_rows(&welcome_panel(&info, width, caps), width, "overview panel");
        let info = WelcomeInfo::from_account(&overview, &thread_id, "https://api.test", "1.0.0", connection);
        check_rows(&welcome_panel(&info, width, caps), width, "account panel");
        let theme = theme();
        let ctx = BarCtx { width, theme: &theme, caps, spinner: Some(3) };
        let row = status_bar(&StatusInput::from_overview(&overview), None, &ctx);
        check_rows(std::slice::from_ref(&row), width, "overview bar");
    }
}

/// Every key the overview mapping reads, offered in every section.
const OVERVIEW_KEYS: &[&str] = &[
    "title",
    "platform",
    "pinned",
    "model",
    "total_tokens",
    "used_tokens",
    "context_tokens",
    "input_tokens",
    "context_limit",
    "max_tokens",
    "context_window",
    "limit",
    "usage_percentage",
    "percent_used",
    "percent",
    "compaction_count",
    "compactions",
    "compact_trigger_tokens",
    "compact_threshold_mode",
    "context_cycles",
    "sliding_window_cycles",
    "instructions_present",
    "system_prompt_override_present",
    "inject_todos_in_prompt",
    "inject_profile_in_prompt",
    "show_autonomous_prompts",
    "show_prompt_metadata",
    "telegram_autonomous_delivery",
    "in_app_notification_level",
    "provider_label",
    "provider",
    "api_mode_label",
    "api_mode",
    "thinking_label",
    "enabled",
    "name",
    "team_name",
    "team_id",
    "effective_builtin_count",
    "effective_mcp_count",
    "effective_callable_count",
    "active_skill_count",
    "active_skill_kit_count",
    "active_count",
    "enabled_count",
    "first_labels",
    "display_name",
    "id",
    "role",
    "total_count",
    "working_count",
    "next_scheduled_item",
    "question",
    "prompt",
];

/// Section failure names the server reports.
const OVERVIEW_ERRORS: &[&str] = &[
    "thread",
    "context",
    "config",
    "llm",
    "callable",
    "tools",
    "skills",
    "todos",
    "triggers",
    "user",
    "threads",
    "mcp",
    "recovery_todos",
];

/// Mostly the scalars the mapping reads, so most keys are read as something.
fn overview_section() -> impl Strategy<Value = JsonMap> {
    let value = prop_oneof![
        3 => hostile().prop_map(Value::from),
        1 => any::<i64>().prop_map(Value::from),
        1 => (-1e3f64..1e3).prop_map(Value::from),
        1 => json_value(),
    ];
    prop::collection::vec((prop::sample::select(OVERVIEW_KEYS), value), 0..24).prop_map(|pairs| {
        pairs
            .into_iter()
            .map(|(key, value)| (key.to_owned(), value))
            .collect()
    })
}
