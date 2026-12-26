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
//!
//! `fixtures/account_overview.json` has the shape `build_account_overview`
//! (same file) returns: what a session with no thread open shows.

mod transcript_support;

use std::collections::BTreeMap;

use nym_core::event::JsonMap;
use nym_render::status::{Connection, ContextFigures, Trigger, TriggerUnit, UsageFigures};
use nym_render::welcome::{
    CallableInfo, LabelCount, SkillCounts, Starter, ToolCounts, UserInfo, WelcomeContext,
};
use nym_render::{OverviewSections, StatusInput, WelcomeInfo, welcome_panel};
use serde_json::{Value, json};
use transcript_support::{UNICODE, texts};

const ID: &str = "c0ffee12-3456-4789-abcd-ef0123456789";
const BACKEND: &str = "https://api.test";
const HEALTHY: Connection = Connection::Ok {
    latency_ms: Some(24),
};

/// An overview as the app holds it (the protocol's `Overview`): each
/// section a map, a missing or non-object section an empty one.
struct Overview {
    sections: [JsonMap; 11],
    starters: Vec<JsonMap>,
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
                "threads",
            ]
            .map(section),
            starters: value
                .get("starters")
                .and_then(Value::as_array)
                .map(|starters| {
                    starters
                        .iter()
                        .filter_map(|starter| starter.as_object().cloned())
                        .collect()
                })
                .unwrap_or_default(),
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
            threads,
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
            threads,
            starters: &self.starters,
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
        trigger_unit: TriggerUnit::Percent,
        turns: None,
    }
}

/// The panel's text between its borders, from the first fact row on (the
/// one under the first rule).
fn panel_lines(info: &WelcomeInfo) -> Vec<String> {
    let inner: Vec<String> = texts(&welcome_panel(info, 80, UNICODE))
        .iter()
        .filter_map(|row| row.strip_prefix("│ "))
        .map(|row| row.trim_end_matches('│').trim_end().to_owned())
        .collect();
    let rule = inner
        .iter()
        .position(|row| row.starts_with('─'))
        .expect("a rule under the name");
    inner[rule + 1..].to_vec()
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
            account: None,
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
            active_threads: Some(3),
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
            active_threads: Some(3),
            usage: UsageFigures {
                context: fixture_context(),
                ..UsageFigures::default()
            },
            ..StatusInput::default()
        }
    );

    value["section_errors"] =
        json!({"llm": "resolver failed", "context": "stats failed", "threads": "log failed"});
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

// ----- no thread open: the account's overview --------------------------------

const NEW_THREAD: &str = "0000abcd";
const VERSION: &str = "0.2.0-beta.8";

fn account_fixture() -> Value {
    serde_json::from_str(include_str!("fixtures/account_overview.json")).expect("the fixture")
}

fn account_info(value: &Value, new_thread: &str) -> WelcomeInfo {
    let overview = Overview::parse(value);
    WelcomeInfo::from_account(&overview.sections(), new_thread, BACKEND, VERSION, HEALTHY)
}

/// How the panel closes with no thread open and no starter to show.
const BEGIN_NEW: [&str; 2] = [
    "               A new thread starts with your first message.",
    "                / lists the commands, help lists the keys.",
];

#[test]
fn with_no_thread_open_the_panel_is_about_the_account() {
    // The same rows as the Python client's, in its order: no Thread and no
    // Context, what a new thread starts with, then the account's counts.
    let info = account_info(&account_fixture(), NEW_THREAD);
    let rule = "─".repeat(75);
    let mut expected = vec![
        "  Provider   cliproxy Claude (messages/v1)",
        "  Model      claude-opus-5-5 (Adaptive High)",
        "  Tools      23 tools · 4 MCP tools · 2 callable",
        "  Skills     3 skills · 1 kit",
        "  Threads    42 · 1 working now",
        "  Todos      4 open · next: Draft supplier scorecard",
        "  Triggers   1 on",
        "  User       Ada · admin",
        "  Backend    https://api.test · api ok 24ms · v0.2.0-beta.8",
        &rule,
    ];
    expected.extend(BEGIN_NEW);
    expected.extend([
        "",
        "                    What should I check with you first?",
        "                       Always ask me before you ...",
    ]);
    assert_eq!(panel_lines(&info), expected);
}

#[test]
fn a_backend_that_says_nothing_of_the_account_leaves_no_count_and_no_starter() {
    // What the client passes for a backend without `GET /overview`, and for
    // one that could not answer it.
    let rule = "─".repeat(75);
    let mut expected = vec![
        "  Backend    https://api.test · api ok 24ms · v0.2.0-beta.8",
        &rule,
    ];
    expected.extend(BEGIN_NEW);
    assert_eq!(
        panel_lines(&account_info(&json!({}), NEW_THREAD)),
        expected,
        "no zero that reads as real"
    );
}

#[test]
fn a_part_of_the_account_the_server_could_not_build_has_no_row_and_is_named() {
    // The server sends its defaults, zeros, for a failed section.
    let mut value = account_fixture();
    value["section_errors"] = json!({"threads": "locked", "todos": "locked", "llm": "no model"});
    value["threads"] = json!({"total_count": 0, "working_count": 0});
    value["todos"]["active_count"] = json!(0);
    let lines = panel_lines(&account_info(&value, NEW_THREAD));
    let labels: Vec<&str> = lines
        .iter()
        .filter_map(|line| line.strip_prefix("  "))
        .filter_map(|line| line.split_once("  "))
        .map(|(label, _)| label)
        .filter(|label| !label.is_empty())
        .collect();
    assert_eq!(
        labels,
        ["Tools", "Skills", "Triggers", "User", "Backend", "Warning"]
    );
    assert!(
        lines.contains(&"  Warning    could not read llm, threads, todos".to_owned()),
        "{lines:#?}"
    );
}

#[test]
fn real_zeros_are_said_and_a_count_goes_with_what_is_known_of_it() {
    let row = |value: &Value, label: &str| {
        panel_lines(&account_info(value, NEW_THREAD))
            .into_iter()
            .find_map(|line| {
                line.strip_prefix(&format!("  {label:<11}"))
                    .map(str::to_owned)
            })
    };
    let mut value = account_fixture();
    value["threads"] = json!({"total_count": 0, "working_count": 0});
    value["todos"] = json!({"active_count": 0, "next_scheduled_item": null});
    value["triggers"] = json!({"enabled_count": 0, "first_labels": []});
    assert_eq!(row(&value, "Threads").as_deref(), Some("none yet"));
    assert_eq!(row(&value, "Todos").as_deref(), Some("none"));
    assert_eq!(row(&value, "Triggers").as_deref(), Some("none"));
    // Nothing works, nothing is due: only the count.
    value["threads"] = json!({"total_count": 1_042, "working_count": 0});
    value["todos"] = json!({"active_count": 2, "next_scheduled_item": null});
    assert_eq!(row(&value, "Threads").as_deref(), Some("1,042"));
    assert_eq!(row(&value, "Todos").as_deref(), Some("2 open"));
    // Values of the wrong type: the fact is out, never a guess.
    value["threads"] = json!({"total_count": "42", "working_count": 1});
    value["todos"] = json!({"active_count": 2, "next_scheduled_item": {"task": 5}});
    assert_eq!(row(&value, "Threads"), None);
    assert_eq!(row(&value, "Todos").as_deref(), Some("2 open"));
}

#[test]
fn the_new_threads_id_draws_the_starter_and_every_one_is_drawn() {
    let value = account_fixture();
    let drawn = |id: &str| {
        let starter = account_info(&value, id).account.expect("no thread").starter;
        starter.expect("a starter")
    };
    assert_eq!(
        drawn(NEW_THREAD),
        Starter {
            question: "What should I check with you first?".to_owned(),
            prompt: "Always ask me before you ".to_owned(),
        }
    );
    let questions: std::collections::BTreeSet<String> = (0..200_u32)
        .map(|number| drawn(&format!("{:08x}", number.wrapping_mul(0x9E37_79B9))).question)
        .collect();
    let listed = value["starters"].as_array().expect("a list").len();
    assert_eq!(questions.len(), listed, "{questions:?}");

    // One that lacks a part, or would show nothing of it, is never drawn;
    // with none left there is no line.
    let broken = json!([
        {"question": "What's my role?"},
        {"prompt": "Your role: "},
        {"question": 5, "prompt": "Your role: "},
        {"question": "What's my role?", "prompt": " \u{200b}\u{1b}[31m"},
        "What's my role?",
    ]);
    let mut value = json!({ "starters": broken });
    let starter = |value: &Value, id: &str| account_info(value, id).account.unwrap().starter;
    assert_eq!(starter(&value, NEW_THREAD), None);
    value["starters"][1]["question"] = json!("Whole?");
    for id in ["", "a", "b", "c", "d", "e"] {
        assert_eq!(starter(&value, id).unwrap().question, "Whole?", "{id:?}");
    }
}

#[test]
fn hostile_text_in_a_starter_or_a_todo_reaches_the_panel_clean_and_bounded() {
    let mut value = account_fixture();
    let hostile = "\u{1b}]0;owned\u{7}\u{1b}[2JFeed\r\n\tthe \u{202e}cat\u{9b}31m";
    value["todos"]["next_scheduled_item"]["task"] = json!(hostile);
    value["threads"]["total_count"] = json!(1);
    value["starters"] = json!([{"question": hostile, "prompt": "word ".repeat(20_000)}]);
    let info = account_info(&value, NEW_THREAD);
    let lines = panel_lines(&info);
    assert!(
        lines.contains(&"  Todos      4 open · next: Feed the cat".to_owned()),
        "{lines:#?}"
    );
    assert!(
        lines.iter().any(|line| line.trim() == "Feed the cat"),
        "the question, on one row: {lines:#?}"
    );
    assert!(
        !lines.iter().any(|line| line.contains("owned")),
        "{lines:#?}"
    );
    let prompt = lines.iter().filter(|line| line.contains("word wo"));
    assert_eq!(prompt.count(), 3, "a prompt of any length ends: {lines:#?}");
    value["starters"] = json!([{"question": "word ".repeat(20_000), "prompt": "Do"}]);
    let lines = panel_lines(&account_info(&value, NEW_THREAD));
    let question = lines.iter().filter(|line| line.contains("word wo"));
    assert_eq!(question.count(), 3, "and so does a question: {lines:#?}");
    for width in 1..=100 {
        for caps in [UNICODE, transcript_support::ASCII] {
            let rows = welcome_panel(&info, width, caps);
            transcript_support::check_rows(&rows, width, &format!("at {width}"));
        }
    }
}

#[test]
fn the_accounts_overview_gives_the_bar_what_a_new_thread_starts_with() {
    let overview = Overview::parse(&account_fixture());
    assert_eq!(
        StatusInput::from_overview(&overview.sections()),
        StatusInput {
            model: Some("claude-opus-5-5".to_owned()),
            reasoning: Some("think high".to_owned()),
            ..StatusInput::default()
        },
        "no title and no context figures: there is no thread"
    );
}
