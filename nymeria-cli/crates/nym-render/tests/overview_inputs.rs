//! The thread overview as the welcome panel's and the status bar's inputs
//! (`nym_render::overview`), against the Python client's
//! `_snapshot_from_overview`.
//!
//! `fixtures/thread_overview.json` has the shape `build_thread_overview`
//! (`Nymeria/nymeria/api/thread_overview.py`) returns for a callable thread
//! on a CLIProxy Claude route. The expected panel values and lines are what
//! the Python client's `_snapshot_from_overview` and `_snapshot_info_lines`
//! give for the same file, run offline (no backend, no settings) with a
//! healthy `https://api.test` backend answering in 24 ms.

mod transcript_support;

use std::collections::BTreeMap;

use nym_core::event::JsonMap;
use nym_render::status::{Connection, ContextFigures, Trigger, UsageFigures};
use nym_render::welcome::{
    CallableInfo, LabelCount, SkillCounts, ToolCounts, UserInfo, WelcomeContext,
};
use nym_render::{OverviewSections, StatusInput, WelcomeInfo, welcome_panel};
use serde_json::{Value, json};
use transcript_support::{UNICODE, texts};

const ID: &str = "c0ffee12-3456-4789-abcd-ef0123456789";
const BACKEND: &str = "https://api.test";
const HEALTHY: Connection = Connection::Ok {
    latency_ms: Some(24),
};

/// An overview as the app holds it (the protocol's `ThreadOverview`): each
/// section a map, a missing or non-object section an empty one.
struct Overview {
    sections: [JsonMap; 10],
    errors: BTreeMap<String, String>,
}

impl Overview {
    fn parse(value: &Value) -> Self {
        let section = |name: &str| {
            value
                .get(name)
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default()
        };
        Self {
            sections: [
                "thread",
                "context",
                "config_summary",
                "llm",
                "callable",
                "tools",
                "skills",
                "todos",
                "triggers",
                "user",
            ]
            .map(section),
            errors: value
                .get("section_errors")
                .and_then(Value::as_object)
                .map(|errors| {
                    errors
                        .iter()
                        .filter_map(|(name, why)| Some((name.clone(), why.as_str()?.to_owned())))
                        .collect()
                })
                .unwrap_or_default(),
        }
    }

    fn sections(&self) -> OverviewSections<'_> {
        let [
            thread,
            context,
            config_summary,
            llm,
            callable,
            tools,
            skills,
            todos,
            triggers,
            user,
        ] = &self.sections;
        OverviewSections {
            thread,
            context,
            config_summary,
            llm,
            callable,
            tools,
            skills,
            todos,
            triggers,
            user,
            section_errors: &self.errors,
        }
    }
}

fn fixture() -> Value {
    serde_json::from_str(include_str!("fixtures/thread_overview.json")).expect("the fixture")
}

fn owned(texts: &[&str]) -> Vec<String> {
    texts.iter().map(|text| (*text).to_owned()).collect()
}

/// The fixture's context section as the bar reads it.
fn fixture_context() -> ContextFigures {
    ContextFigures {
        used: Some(181_234.0),
        limit: Some(400_000.0),
        percent: Some(181_234.0 / 400_000.0 * 100.0),
        trigger: Trigger::Tokens(360_000.0),
    }
}

/// The panel's text between its borders, from the first fact row on.
fn panel_lines(info: &WelcomeInfo) -> Vec<String> {
    let inner: Vec<String> = texts(&welcome_panel(info, 80, UNICODE))
        .iter()
        .filter_map(|row| row.strip_prefix("│ "))
        .map(|row| row.trim_end_matches('│').trim_end().to_owned())
        .collect();
    let first = inner
        .iter()
        .position(|row| row.starts_with("  Thread"))
        .expect("a Thread row");
    inner[first..].to_vec()
}

#[test]
fn the_fixture_overview_fills_the_panel_in_the_python_clients_order() {
    let overview = Overview::parse(&fixture());
    let info = WelcomeInfo::from_overview(&overview.sections(), ID, BACKEND, HEALTHY);
    assert_eq!(
        info,
        WelcomeInfo {
            thread_id: ID.to_owned(),
            title: Some("Analyst".to_owned()),
            platform: Some("cli".to_owned()),
            pinned: true,
            callable: Some(CallableInfo {
                name: "Analyst".to_owned(),
                team: "Ops".to_owned(),
            }),
            provider: Some("cliproxy Claude".to_owned()),
            api_mode: Some("messages/v1".to_owned()),
            model: Some("claude-opus-5-5".to_owned()),
            thinking: Some("adaptive (high)".to_owned()),
            context: Some(WelcomeContext {
                tokens: Some(181_234),
                limit: Some(400_000),
                percent: Some(45.3),
                compactions: Some(2),
            }),
            tools: Some(ToolCounts {
                builtin: 23,
                mcp: 4,
                callable: 2,
            }),
            skills: Some(SkillCounts { skills: 3, kits: 1 }),
            todos: Some(LabelCount {
                count: 4,
                labels: owned(&["Chase the Q3 invoices", "Draft supplier scorecard"]),
            }),
            triggers: Some(LabelCount {
                count: 1,
                labels: owned(&["Morning brief"]),
            }),
            user: Some(UserInfo {
                name: "Ada".to_owned(),
                role: "admin".to_owned(),
            }),
            backend_url: BACKEND.to_owned(),
            connection: HEALTHY,
            flags: owned(&[
                "instructions",
                "TODOs",
                "callable Analyst",
                "team Ops",
                "prompt metadata",
                "notifications all_autonomous",
            ]),
            failures: owned(&["mcp"]),
        }
    );
    // The Python panel's lines at 80 columns (body width 75), its footers
    // (the flags that fit in 60 cells, and the failed section), then how
    // to begin.
    assert_eq!(
        panel_lines(&info),
        [
            "  Thread     Analyst · c0ffee12 · cli · pinned · callable Analyst team Ops",
            "  Provider   cliproxy Claude (messages/v1)",
            "  Model      claude-opus-5-5 (Adaptive High)",
            "  Context    181,234 / 400,000 (45%) · 2 compactions",
            "  Tools      23 tools · 4 MCP tools · 2 callable",
            "  Skills     3 skills · 1 kit",
            "  Todos      Chase the Q3 invoices, Draft supplier scorecard, +2 more",
            "  Triggers   Morning brief",
            "  Team       Ops",
            "  User       Ada · admin",
            "  Backend    https://api.test · api ok 24ms",
            &"─".repeat(75),
            "  Config     instructions  TODOs  callable Analyst  team Ops",
            "  Warning    could not read mcp",
            &"─".repeat(75),
            "        Type a message. / lists the commands, help lists the keys.",
        ]
    );
}

#[test]
fn the_fixture_overview_fills_the_bar_fields_it_knows() {
    let overview = Overview::parse(&fixture());
    assert_eq!(
        StatusInput::from_overview(&overview.sections()),
        StatusInput {
            thread: Some("Analyst".to_owned()),
            model: Some("claude-opus-5-5".to_owned()),
            reasoning: Some("think high".to_owned()),
            usage: UsageFigures {
                context: fixture_context(),
                tokens_per_second: None,
                cost_usd: None,
            },
            ..StatusInput::default()
        },
        "the last turn's rate stays out: it describes a turn this session did not see"
    );
}

#[test]
fn an_empty_overview_leaves_every_fact_out() {
    let overview = Overview::parse(&json!({}));
    let info = WelcomeInfo::from_overview(&overview.sections(), ID, "", Connection::Local);
    assert_eq!(
        info,
        WelcomeInfo {
            thread_id: ID.to_owned(),
            connection: Connection::Local,
            ..WelcomeInfo::default()
        }
    );
    assert_eq!(
        panel_lines(&info),
        [
            "  Thread     c0ffee12",
            "  Backend    local · local",
            &"─".repeat(75),
            "        Type a message. / lists the commands, help lists the keys.",
        ]
    );
    assert_eq!(
        StatusInput::from_overview(&overview.sections()),
        StatusInput::default(),
        "the id is not the overview's to say"
    );
}

#[test]
fn a_section_the_server_could_not_build_reads_as_missing() {
    // The server sends its defaults for a failed section and names it in
    // section_errors (`config` for config_summary); those defaults are not
    // the thread's figures.
    let mut value = fixture();
    value["section_errors"] = json!({
        "thread": "metadata unreadable",
        "llm": "resolver failed",
        "callable": "teams unreadable",
        "tools": "registry failed",
        "skills": "skills unreadable",
        "todos": "todos unreadable",
        "triggers": "triggers unreadable",
        "config": "config unreadable",
        "recovery_todos": "todos unreadable",
    });
    let overview = Overview::parse(&value);
    let info = WelcomeInfo::from_overview(&overview.sections(), ID, BACKEND, HEALTHY);
    assert_eq!(
        info,
        WelcomeInfo {
            thread_id: ID.to_owned(),
            model: Some("claude-opus-5-5".to_owned()),
            context: Some(WelcomeContext {
                tokens: Some(181_234),
                limit: Some(400_000),
                percent: Some(45.3),
                compactions: Some(2),
            }),
            user: Some(UserInfo {
                name: "Ada".to_owned(),
                role: "admin".to_owned(),
            }),
            backend_url: BACKEND.to_owned(),
            connection: HEALTHY,
            failures: owned(&[
                "callable",
                "config",
                "llm",
                "recovery_todos",
                "skills",
                "thread",
                "todos",
                "tools",
                "triggers",
            ]),
            ..WelcomeInfo::default()
        },
        "the model falls back to the context section's, as Python's does"
    );
    assert_eq!(
        StatusInput::from_overview(&overview.sections()),
        StatusInput {
            model: Some("claude-opus-5-5".to_owned()),
            usage: UsageFigures {
                context: fixture_context(),
                ..UsageFigures::default()
            },
            ..StatusInput::default()
        }
    );

    value["section_errors"] = json!({"llm": "resolver failed", "context": "stats failed"});
    let overview = Overview::parse(&value);
    let info = WelcomeInfo::from_overview(&overview.sections(), ID, BACKEND, HEALTHY);
    assert_eq!(
        (info.model, info.context, info.provider),
        (None, None, None)
    );
    assert_eq!(info.title.as_deref(), Some("Analyst"));
    assert_eq!(
        StatusInput::from_overview(&overview.sections()),
        StatusInput {
            thread: Some("Analyst".to_owned()),
            ..StatusInput::default()
        }
    );
}

#[test]
fn keys_of_the_wrong_type_leave_their_fields_out() {
    let value = json!({
        "thread": {"title": 5, "platform": ["cli"], "pinned": "yes"},
        "context": {
            "model": "context-model",
            "total_tokens": "181234",
            "context_limit": true,
            "usage_percentage": 0.5,
            "compaction_count": null
        },
        "config_summary": {
            "instructions_present": 1,
            "system_prompt_override_present": "",
            "show_prompt_metadata": [0],
            "telegram_autonomous_delivery": 3,
            "in_app_notification_level": "notify_only"
        },
        "llm": {
            "provider_label": "",
            "provider": "anthropic",
            "api_mode_label": null,
            "api_mode": {"mode": "responses"},
            "model": 5,
            "thinking_label": true
        },
        "callable": {"enabled": 1, "name": null, "team_name": "", "team_id": 7},
        "tools": {
            "effective_builtin_count": 3,
            "effective_mcp_count": "4",
            "effective_callable_count": 1
        },
        "skills": {"active_skill_count": true, "active_skill_kit_count": 1},
        "todos": {"active_count": 2.9, "first_labels": "Chase the Q3 invoices"},
        "triggers": {
            "enabled_count": -3,
            "first_labels": [1, "", "Morning brief", null, "Invoice inbox", "Third"]
        },
        "user": {"display_name": "", "id": "u-17", "role": 5},
        "section_errors": "not a map"
    });
    let overview = Overview::parse(&value);
    assert_eq!(
        WelcomeInfo::from_overview(&overview.sections(), ID, BACKEND, HEALTHY),
        WelcomeInfo {
            thread_id: ID.to_owned(),
            // Python's truthiness, as `bool(thread.get("pinned"))`.
            pinned: true,
            callable: Some(CallableInfo::default()),
            provider: Some("anthropic".to_owned()),
            model: Some("context-model".to_owned()),
            context: Some(WelcomeContext {
                percent: Some(50.0),
                ..WelcomeContext::default()
            }),
            todos: Some(LabelCount {
                count: 2,
                labels: Vec::new(),
            }),
            triggers: Some(LabelCount {
                count: 0,
                labels: owned(&["Morning brief", "Invoice inbox"]),
            }),
            user: Some(UserInfo {
                name: "u-17".to_owned(),
                role: String::new(),
            }),
            backend_url: BACKEND.to_owned(),
            connection: HEALTHY,
            flags: owned(&["instructions", "callable callable", "prompt metadata"]),
            ..WelcomeInfo::default()
        }
    );
    assert_eq!(
        StatusInput::from_overview(&overview.sections()),
        StatusInput {
            model: Some("context-model".to_owned()),
            usage: UsageFigures {
                context: ContextFigures {
                    percent: Some(0.5),
                    ..ContextFigures::default()
                },
                ..UsageFigures::default()
            },
            ..StatusInput::default()
        }
    );
}
