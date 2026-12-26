//! R1: each transcript entry kind, the status bar and the welcome panel as
//! reviewed, at widths 40, 80 and 120, Unicode and ASCII.
//!
//! Format (`transcript_support::annotate`): `|` starts a hard row, `~` a row
//! that soft-wraps into the next; styled runs are `[style:text]` with the
//! style named by theme slot (`user`, `prompt`, `border`, `diag`, `thinking`,
//! `artifact`, `tool`, `icon`, `error`, `header`, `status`, `accent`, ...)
//! plus attributes (`b` bold, `i` italic). Every rendered row is also
//! checked for width, trailing space and unsafe characters.

mod transcript_support;

use std::time::Duration;

use nym_core::event::JsonMap;
use nym_core::state::{
    AssistantMessage, Attachment, CommandExchange, CommandLevel, Compaction, Dispatch, Entry,
    MessageStatus, Notice, NoticeKind, Outcome, Phase, Step, ToolReload, ToolStatus, ToolStep,
    TurnSummary, UserMessage,
};
use nym_render::status::{
    Activity, ActivityPhase, Connection, Cwd, NoticeLevel, StatusNotice, UsageFigures,
};
use nym_render::welcome::{
    AccountInfo, CallableInfo, LabelCount, SkillCounts, Starter, ThreadCounts, ToolCounts,
    UserInfo, WelcomeContext,
};
use nym_render::{
    BarCtx, RenderCaps, StatusInput, TranscriptOptions, WelcomeInfo, render_transcript, status_bar,
    welcome_panel,
};
use serde_json::{Value, json};
use transcript_support::{ASCII, UNICODE, annotate, check_rows, theme, transcript_ctx};

const WIDTHS: [usize; 3] = [40, 80, 120];

fn map(value: Value) -> JsonMap {
    match value {
        Value::Object(map) => map,
        other => panic!("not an object: {other}"),
    }
}

fn caps_name(caps: RenderCaps) -> &'static str {
    if caps.unicode { "unicode" } else { "ascii" }
}

/// The entries at each width, one section per width. Entries from
/// `settled` on are still live.
fn sections(
    entries: &[Entry],
    settled: usize,
    caps: RenderCaps,
    options: &TranscriptOptions,
) -> String {
    let theme = theme();
    let mut out = String::new();
    for width in WIDTHS {
        let ctx = transcript_ctx(
            width,
            &theme,
            caps,
            options,
            Some(Duration::from_millis(4_300)),
        );
        let rows = render_transcript(entries, settled, &ctx);
        check_rows(&rows, width, &format!("width {width}"));
        out.push_str(&format!("== width {width} ==\n{}", annotate(&rows)));
    }
    out
}

fn assistant(status: MessageStatus, steps: Vec<Step>) -> AssistantMessage {
    let mut message = AssistantMessage::new(Phase::Typing, Duration::ZERO);
    message.status = status;
    message.steps = steps;
    message
}

fn tool(
    name: &str,
    args: Value,
    result: Value,
    status: ToolStatus,
    duration_ms: Option<i64>,
) -> Step {
    Step::Tool(Box::new(ToolStep {
        id: format!("call-{name}"),
        name: name.to_owned(),
        args: map(args),
        result,
        status,
        artifacts: Vec::new(),
        duration_ms,
        started: Some(Duration::from_millis(1_000)),
        ended: None,
    }))
}

fn user_entries() -> Vec<Entry> {
    vec![
        Entry::User(UserMessage {
            text:
                "Summarize the build log\n\n\tthen list   the failing tests: 日本語のテスト and 🎉 \
                   with a long tail of words that has to wrap onto the next row"
                    .to_owned(),
            attachments: vec![
                Attachment {
                    name: "build.log".to_owned(),
                    mime_type: "text/plain".to_owned(),
                    path: None,
                },
                Attachment {
                    name: "screenshot.png".to_owned(),
                    mime_type: "image/png".to_owned(),
                    path: None,
                },
            ],
            context_summary: String::new(),
            ..UserMessage::default()
        }),
        Entry::User(UserMessage::default()),
    ]
}

fn reply_entries() -> Vec<Entry> {
    let mut read = tool(
        "read_file",
        json!({"path": "logs/build.log", "limit": 200}),
        Value::from("error[E0425]: cannot find value `width` in this scope\n  --> src/lib.rs:12"),
        ToolStatus::Success,
        Some(840),
    );
    if let Step::Tool(step) = &mut read {
        step.artifacts = vec![nym_core::state::Artifact {
            path: "reports/summary.md".to_owned(),
            name: "summary.md".to_owned(),
            mime_type: "text/markdown".to_owned(),
            size_bytes: Some(2_048),
        }];
    }
    let mut message = assistant(
        MessageStatus::Complete,
        vec![
            Step::Thinking(
                "The user wants the failures. Let me read the build log first, then group \
                 the errors by crate."
                    .to_owned(),
            ),
            Step::Update("Reading the log now.".to_owned()),
            read,
            tool(
                "bash",
                json!({"command": "cargo test --workspace", "env": {"RUST_LOG": "debug", "CI": true}}),
                json!({"exit_code": 101, "stderr": "2 tests failed"}),
                ToolStatus::Error,
                Some(12_500),
            ),
            tool(
                "web_search",
                json!({"query": "rust 1.100 release notes"}),
                Value::Null,
                ToolStatus::Cancelled,
                None,
            ),
            Step::Text(
                "The build fails in **two** places:\n\n- `nym-core`: a missing import\n\
                 - `nym-render`: a row wider than the terminal\n"
                    .to_owned(),
            ),
            Step::Error("upstream provider returned 529 (overloaded)".to_owned()),
        ],
    );
    message.dispatch = Some(Dispatch {
        thread_id: "a1b2c3d4e5f6".to_owned(),
        title: "Build doctor".to_owned(),
        ..Dispatch::default()
    });
    message.tool_reload = Some(ToolReload {
        tools: vec!["web_search".to_owned(), "read_file".to_owned()],
        source: "skill".to_owned(),
        ..ToolReload::default()
    });
    vec![Entry::Assistant(message)]
}

fn streaming_entries() -> Vec<Entry> {
    vec![
        Entry::User(UserMessage {
            text: "Run the tests".to_owned(),
            ..UserMessage::default()
        }),
        Entry::Assistant(assistant(
            MessageStatus::Streaming,
            vec![
                tool(
                    "bash",
                    json!({"command": "cargo build"}),
                    Value::from("Finished dev profile"),
                    ToolStatus::Success,
                    Some(2_250),
                ),
                tool(
                    "bash",
                    json!({"command": "cargo test"}),
                    Value::from(""),
                    ToolStatus::Running,
                    None,
                ),
                tool(
                    "read_file",
                    json!({"path": "Cargo.toml"}),
                    Value::from(""),
                    ToolStatus::Pending,
                    None,
                ),
            ],
        )),
    ]
}

fn reasoning_entries() -> Vec<Entry> {
    vec![
        Entry::Assistant(assistant(
            MessageStatus::Complete,
            vec![
                Step::Thinking(
                    "## Plan\n\nFirst **read** the log, then:\n\n1. find the failing test\n\
                     2. fix it\n\n```\ncargo test -p nym-render\n```\n"
                        .to_owned(),
                ),
                Step::Text("Done: both tests pass now.".to_owned()),
            ],
        )),
        // Reasoning with nothing to show reads as its preview in either mode.
        Entry::Assistant(assistant(
            MessageStatus::Complete,
            vec![
                Step::Thinking(" \n ".to_owned()),
                Step::Text("Nothing to think about.".to_owned()),
            ],
        )),
    ]
}

fn notice(kind: NoticeKind, text: &str, details: Value) -> Entry {
    Entry::Notice(Notice {
        kind,
        text: text.to_owned(),
        dedupe_key: None,
        details: map(details),
    })
}

fn notice_entries() -> Vec<Entry> {
    vec![
        notice(
            NoticeKind::Autonomous,
            "Daily digest: three new issues were filed overnight.",
            json!({"source": "todo"}),
        ),
        notice(
            NoticeKind::Compaction(Compaction {
                summary: "Kept the plan and the open questions.".to_owned(),
                messages_removed: 42,
                auto_resumed: true,
            }),
            "",
            json!({}),
        ),
        notice(
            NoticeKind::IterationLimit,
            "Reached the turn safety limit (25 iterations). Send /continue to keep going.",
            json!({}),
        ),
        notice(
            NoticeKind::TurnRewound,
            "Turn rewound: the model refused.",
            json!({}),
        ),
        notice(
            NoticeKind::ToolReload,
            "Tools reloaded",
            json!({"tools": ["web_search", "read_file"]}),
        ),
        notice(
            NoticeKind::ProviderStatus,
            "Switched to claude-opus-4-8 after claude-opus-5 returned 529.",
            json!({}),
        ),
        notice(NoticeKind::QueuedInput, "Picked up mid-turn", json!({})),
        notice(NoticeKind::TurnStopped, "Stopped.", json!({})),
        notice(
            NoticeKind::System,
            "A stored system note\n\nwith two paragraphs.",
            json!({}),
        ),
    ]
}

fn summary(duration_ms: Option<u64>, outcome: Outcome, stats: Value) -> Entry {
    Entry::TurnSummary(TurnSummary {
        duration: duration_ms.map(Duration::from_millis),
        outcome,
        model: "claude-opus-5".to_owned(),
        context_stats: map(stats),
        scripts: Vec::new(),
    })
}

fn summary_entries() -> Vec<Entry> {
    let stats = json!({"tokens_per_second": 45.3, "cost_usd_last": 0.0123});
    vec![
        summary(Some(12_400), Outcome::Complete, stats.clone()),
        summary(
            Some(3_200),
            Outcome::Cancelled,
            json!({"tokens_per_second": 9.87}),
        ),
        summary(Some(1_000), Outcome::Error, stats),
        summary(None, Outcome::Complete, json!({})),
    ]
}

fn command(line: &str, output: &str, level: CommandLevel, notes: &[&str]) -> Entry {
    Entry::Command(CommandExchange {
        line: line.to_owned(),
        output: output.to_owned(),
        level,
        notes: notes.iter().map(|note| (*note).to_owned()).collect(),
    })
}

/// Command exchanges (D89, D90): after a turn's summary line, one after
/// another, in each voice the output takes.
fn command_entries() -> Vec<Entry> {
    vec![
        summary(
            Some(1_000),
            Outcome::Complete,
            json!({"tokens_per_second": 42.0}),
        ),
        command(
            "/model",
            "Provider:  anthropic\nModel:     claude-opus-5\nEffort:    high",
            CommandLevel::Info,
            &[],
        ),
        command(
            "/think high",
            "**Done.** Reasoning set to high for this thread.",
            CommandLevel::Success,
            &[],
        ),
        command(
            "/thread delete nope",
            "**Error:** No thread named `nope`. Try `/thread list`.",
            CommandLevel::Error,
            &[],
        ),
        command(
            "/tools",
            "### Tools\n\n| Name | State |\n| --- | --- |\n| bash | on |\n| web_search | off |\n\n```\n/tools enable <name>\n```",
            CommandLevel::Info,
            &[],
        ),
        command(
            "/provider",
            "",
            CommandLevel::Info,
            &["Form closed, nothing sent."],
        ),
    ]
}

#[test]
fn entry_kinds_render_as_reviewed() {
    let plain = TranscriptOptions::default();
    let verbose = TranscriptOptions {
        verbose: true,
        ..TranscriptOptions::default()
    };
    // The streaming turn's reply is not settled: its running and pending
    // calls show live, with the running one's elapsed time.
    let cases: [(&str, Vec<Entry>, usize, &TranscriptOptions); 8] = [
        ("user_echo", user_entries(), usize::MAX, &plain),
        ("reply", reply_entries(), usize::MAX, &plain),
        ("streaming", streaming_entries(), 1, &plain),
        ("reasoning_preview", reasoning_entries(), usize::MAX, &plain),
        (
            "reasoning_verbose",
            reasoning_entries(),
            usize::MAX,
            &verbose,
        ),
        ("notices", notice_entries(), usize::MAX, &plain),
        ("turn_summaries", summary_entries(), usize::MAX, &plain),
        ("command_exchanges", command_entries(), usize::MAX, &plain),
    ];
    for (name, entries, settled, options) in &cases {
        for caps in [UNICODE, ASCII] {
            insta::assert_snapshot!(
                format!("{name}_{}", caps_name(caps)),
                sections(entries, *settled, caps, options)
            );
        }
    }
}

#[test]
fn corpus_turns_render_as_reviewed() {
    // Whole turns as a live session leaves them, at 80 columns.
    let theme = theme();
    let options = TranscriptOptions::default();
    for id in [
        "tool-call",
        "thinking-reply",
        "parallel-tools",
        "dispatched",
        "compaction-auto-resume",
        "error-mid-turn",
        "queued-absorbed",
        "stop-mid-turn",
        "markdown-reply",
    ] {
        let fixture = nym_testkit::corpus::streams()
            .into_iter()
            .find(|fixture| fixture.id == id)
            .expect("the fixture");
        let session = transcript_support::replay(&fixture, |_, _| {});
        let ctx = transcript_ctx(80, &theme, UNICODE, &options, None);
        let rows = render_transcript(&session.transcript, session.settled_len(), &ctx);
        check_rows(&rows, 80, id);
        insta::assert_snapshot!(format!("corpus_{id}"), annotate(&rows));
    }
}

fn busy_input() -> StatusInput {
    StatusInput {
        activity: Some(Activity::Working {
            phase: ActivityPhase::Thinking,
            elapsed: Duration::from_millis(4_200),
            detail: String::new(),
        }),
        notice: Some(StatusNotice {
            text: "Provider fallback: claude-opus-4-8 is answering".to_owned(),
            level: NoticeLevel::Warning,
        }),
        usage: UsageFigures::from_stats(&map(json!({
            "total_tokens": 181_234,
            "context_limit": 400_000,
            "compact_trigger_tokens": 200_000,
            "compact_threshold_mode": "tokens",
            "tokens_per_second": 45.3,
        }))),
        queued: 2,
        thread: Some("Build doctor: the failing tests".to_owned()),
        model: Some("claude-opus-5".to_owned()),
        reasoning: Some("think high".to_owned()),
        active_threads: Some(3),
        connection: Some(Connection::Ok {
            latency_ms: Some(24),
        }),
        cwd: Some(Cwd {
            path: "/home/me/src/nymeria/crates".to_owned(),
            home: Some("/home/me".to_owned()),
        }),
        ..StatusInput::default()
    }
}

#[test]
fn status_bars_render_as_reviewed() {
    let theme = theme();
    let idle = StatusInput {
        activity: Some(Activity::Ready),
        thread: Some("New Chat".to_owned()),
        active_threads: Some(0),
        connection: Some(Connection::Disconnected),
        model: Some("hidden while disconnected".to_owned()),
        ..StatusInput::default()
    };
    for caps in [UNICODE, ASCII] {
        let mut out = String::new();
        for (label, input) in [("busy", busy_input()), ("idle", idle.clone())] {
            for width in [20, 40, 80, 120, 200] {
                let ctx = BarCtx {
                    width,
                    theme: &theme,
                    caps,
                    spinner: Some(3),
                };
                let row = status_bar(&input, None, &ctx);
                check_rows(std::slice::from_ref(&row), width, label);
                out.push_str(&format!("== {label} at {width} ==\n{}", annotate(&[row])));
            }
        }
        insta::assert_snapshot!(format!("status_bar_{}", caps_name(caps)), out);
    }
}

fn full_welcome() -> WelcomeInfo {
    WelcomeInfo {
        thread_id: "0f3c9a7e-55aa-4c1e-9d1a-7b0c2e4f6a8b".to_owned(),
        title: Some("Build doctor".to_owned()),
        platform: Some("cli".to_owned()),
        pinned: true,
        callable: Some(CallableInfo {
            name: "doctor".to_owned(),
            team: "ops".to_owned(),
        }),
        provider: Some("Anthropic".to_owned()),
        api_mode: Some("Messages".to_owned()),
        model: Some("claude-opus-5".to_owned()),
        thinking: Some("adaptive (high)".to_owned()),
        context: Some(WelcomeContext {
            tokens: Some(181_234),
            limit: Some(400_000),
            percent: Some(45.3),
            compactions: Some(2),
        }),
        tools: Some(ToolCounts {
            builtin: 42,
            mcp: 7,
            callable: 3,
        }),
        skills: Some(SkillCounts { skills: 5, kits: 1 }),
        todos: Some(LabelCount {
            count: 4,
            labels: vec!["Morning digest".to_owned(), "Check backups".to_owned()],
        }),
        triggers: Some(LabelCount::default()),
        user: Some(UserInfo {
            name: "Ada".to_owned(),
            role: "admin".to_owned(),
        }),
        backend_url: "http://127.0.0.1:8000".to_owned(),
        connection: Connection::Ok {
            latency_ms: Some(24),
        },
        flags: vec![
            "instructions".to_owned(),
            "TODOs".to_owned(),
            "callable doctor".to_owned(),
            "team ops".to_owned(),
        ],
        failures: vec!["mcp".to_owned()],
        account: None,
    }
}

/// No thread open, on a backend that says everything of the account.
fn account_welcome() -> WelcomeInfo {
    WelcomeInfo {
        thread_id: String::new(),
        title: None,
        platform: None,
        pinned: false,
        callable: None,
        context: None,
        triggers: Some(LabelCount {
            count: 2,
            labels: vec!["Inbox".to_owned()],
        }),
        flags: Vec::new(),
        failures: vec!["skills".to_owned()],
        account: Some(AccountInfo {
            threads: Some(ThreadCounts {
                total: 1_042,
                working: 3,
            }),
            next_todo: Some("Morning digest".to_owned()),
            version: "0.2.0-beta.8".to_owned(),
            starter: Some(Starter {
                question: "How should I be configured?".to_owned(),
                prompt: "Set yourself up with the model, tools and instructions you need to "
                    .to_owned(),
            }),
        }),
        ..full_welcome()
    }
}

#[test]
fn welcome_panels_render_as_reviewed() {
    let disconnected = WelcomeInfo {
        thread_id: "0f3c9a7e-55aa-4c1e-9d1a-7b0c2e4f6a8b".to_owned(),
        backend_url: "http://127.0.0.1:8000".to_owned(),
        connection: Connection::Disconnected,
        failures: vec!["overview".to_owned()],
        ..WelcomeInfo::default()
    };
    for caps in [UNICODE, ASCII] {
        let mut out = String::new();
        for (label, info) in [
            ("full", full_welcome()),
            ("disconnected", disconnected.clone()),
            ("account", account_welcome()),
        ] {
            for width in [20, 40, 80, 120] {
                let rows = welcome_panel(&info, width, caps);
                check_rows(&rows, width, label);
                out.push_str(&format!("== {label} at {width} ==\n{}", annotate(&rows)));
            }
        }
        insta::assert_snapshot!(format!("welcome_{}", caps_name(caps)), out);
    }
}
