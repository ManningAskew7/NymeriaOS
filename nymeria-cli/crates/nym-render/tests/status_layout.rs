//! The status bar layout (m2 plan, Slice R item 3): the ref grammar and the
//! `status_bar` section exactly as the Python client's `statusbar_config.py`
//! reads and writes them, group refs expanded where the bar is drawn, and the
//! agent-pushed `cli_config` commands as `repl_runtime.py` answers them,
//! every refusal included.

mod transcript_support;

use std::time::Duration;

use nym_core::event::JsonMap;
use nym_core::state::{Outcome, TurnSummary};
use nym_render::status::{
    Activity, ActivityPhase, ContextFigures, DEFAULT_TOP, EXTRA_SEGMENTS, LayoutChange,
    NoticeLevel, SegmentGroup, SegmentKey, SegmentRef, StatusBarLayout, StatusNotice, Trigger,
    UsageFigures, cli_config_command, cli_config_save_failed,
};
use nym_render::{BarCtx, StatusInput, status_bar, turn_summary};
use serde_json::{Value, json};
use transcript_support::{UNICODE, theme};

/// The Python client's `ALL_SEGMENT_KEYS`, in its order.
const PYTHON_NAMES: &str = "activity, notice, context_percent, queued, thread, model, reasoning, \
                            context_tokens, tps, connection, cwd, turn_time, cost, \
                            context_window, context_bar, brand, context";

fn unknown(name: &str) -> String {
    format!(
        "Unknown segment: {name}. Built-in segments: {PYTHON_NAMES}; custom refs: \
         text:<literal>, script:<command>"
    )
}

fn refs(names: &[&str]) -> Vec<SegmentRef> {
    names
        .iter()
        .map(|name| SegmentRef::parse(name).unwrap())
        .collect()
}

fn args(value: Value) -> JsonMap {
    match value {
        Value::Object(map) => map,
        other => panic!("not an object: {other}"),
    }
}

#[test]
fn key_names_are_the_python_clients() {
    let names = |keys: &[SegmentKey]| keys.iter().map(|key| key.name()).collect::<Vec<_>>();
    assert_eq!(
        names(&DEFAULT_TOP),
        [
            "activity",
            "notice",
            "context_percent",
            "queued",
            "thread",
            "model",
            "reasoning",
            "context_tokens",
            "tps",
            "connection",
            "cwd"
        ]
    );
    assert_eq!(
        names(&EXTRA_SEGMENTS),
        [
            "turn_time",
            "cost",
            "context_window",
            "context_bar",
            "brand"
        ]
    );
    for key in DEFAULT_TOP.into_iter().chain(EXTRA_SEGMENTS) {
        assert_eq!(SegmentKey::from_name(key.name()), Some(key));
    }
    assert_eq!(SegmentKey::from_name("Model"), None, "exact names only");
    assert_eq!(
        names(SegmentGroup::Context.members()),
        [
            "context_percent",
            "context_window",
            "context_tokens",
            "context_bar"
        ]
    );
}

#[test]
fn refs_parse_as_the_python_client_normalizes_them() {
    let ok = [
        ("model", SegmentRef::Key(SegmentKey::Model), "model"),
        (" TPS\t", SegmentRef::Key(SegmentKey::Tps), "tps"),
        (
            "context",
            SegmentRef::Group(SegmentGroup::Context),
            "context",
        ),
        (
            "Context",
            SegmentRef::Group(SegmentGroup::Context),
            "context",
        ),
        ("text:hi", SegmentRef::Text("hi".into()), "text:hi"),
        (
            "  text:  two words ",
            SegmentRef::Text("  two words".into()),
            "text:  two words",
        ),
        (
            "script:~/bin/line.sh",
            SegmentRef::Script("~/bin/line.sh".into()),
            "script:~/bin/line.sh",
        ),
        // Python's strip() also takes the information separators.
        (
            "\u{1f}brand\u{1c}",
            SegmentRef::Key(SegmentKey::Brand),
            "brand",
        ),
    ];
    for (raw, parsed, stored) in ok {
        assert_eq!(SegmentRef::parse(raw), Ok(parsed.clone()), "{raw:?}");
        assert_eq!(parsed.to_string(), stored);
        assert_eq!(
            SegmentRef::parse(stored),
            Ok(parsed),
            "{stored:?} reads back"
        );
    }
    let refused = [
        ("", "Empty segment ref.".to_owned()),
        ("   ", "Empty segment ref.".to_owned()),
        (
            "text:",
            "text: ref needs a literal, e.g. text:hello".to_owned(),
        ),
        (
            "text:   ",
            "text: ref needs a literal, e.g. text:hello".to_owned(),
        ),
        (
            "script: ",
            "script: ref needs a command, e.g. script:~/bin/statusline.sh".to_owned(),
        ),
        ("bogus", unknown("bogus")),
        (" Bogus ", unknown(" Bogus ")),
        ("TEXT:hi", unknown("TEXT:hi")),
        ("off", unknown("off")),
    ];
    for (raw, error) in refused {
        assert_eq!(SegmentRef::parse(raw), Err(error), "{raw:?}");
    }
}

#[test]
fn a_section_reads_as_the_python_loader_reads_it() {
    let read = |section: Value| StatusBarLayout::from_section(&section);
    assert_eq!(
        read(json!({
            "top": ["activity", "MODEL", "context", "nope", 7, null, ["model"]],
            "under_prompt": ["cwd", "text:x"],
            "turn": [],
        })),
        StatusBarLayout {
            top: Some(refs(&["activity", "model", "context"])),
            under: refs(&["cwd", "text:x"]),
            turn: Some(Vec::new()),
        }
    );
    assert_eq!(
        read(json!({"top": ["nope"], "turn": ["gone", 1], "under_prompt": ["x"]})),
        StatusBarLayout::default(),
        "all refs dropped: the default, not a pinned blank bar"
    );
    assert_eq!(
        read(json!({"top": "model", "under_prompt": {"a": 1}, "turn": null})),
        StatusBarLayout::default()
    );
    assert_eq!(
        read(json!({"top": []})),
        StatusBarLayout {
            top: Some(Vec::new()),
            ..StatusBarLayout::default()
        },
        "a stored empty top stays pinned empty, as in Python"
    );
    assert_eq!(read(json!(["model"])), StatusBarLayout::default());
    assert_eq!(read(json!(null)), StatusBarLayout::default());
}

#[test]
fn a_layout_writes_the_python_shape_and_the_default_writes_nothing() {
    let layout = StatusBarLayout {
        top: None,
        under: refs(&["cwd", "script:~/s.sh"]),
        turn: Some(Vec::new()),
    };
    assert_eq!(
        layout.to_section(),
        Some(json!({"under_prompt": ["cwd", "script:~/s.sh"], "turn": []}))
    );
    let layout = StatusBarLayout {
        top: Some(refs(&["model", "context", "text: a"])),
        ..StatusBarLayout::default()
    };
    assert_eq!(
        layout.to_section(),
        Some(json!({"top": ["model", "context", "text: a"]}))
    );
    assert_eq!(StatusBarLayout::default().to_section(), None);
    assert!(StatusBarLayout::default().is_default());
    assert!(
        !StatusBarLayout {
            turn: Some(Vec::new()),
            ..StatusBarLayout::default()
        }
        .is_default()
    );
}

fn bar(layout: &[SegmentRef]) -> String {
    let theme = theme();
    let input = StatusInput {
        model: Some("m1".into()),
        usage: UsageFigures {
            context: ContextFigures {
                used: Some(400_000.0),
                limit: Some(1_000_000.0),
                percent: Some(40.0),
                trigger: Trigger::Tokens(200_000.0),
            },
            ..UsageFigures::default()
        },
        ..StatusInput::default()
    };
    status_bar(
        &input,
        Some(layout),
        &BarCtx {
            width: 200,
            theme: &theme,
            caps: UNICODE,
            spinner: None,
        },
    )
    .text()
}

#[test]
fn a_group_expands_in_place_and_a_segment_named_twice_shows_once() {
    let spelled_out = bar(&refs(&[
        "model",
        "context_percent",
        "context_window",
        "context_tokens",
        "context_bar",
    ]));
    assert_eq!(
        bar(&refs(&["model", "context", "context_percent"])),
        spelled_out
    );
    assert_eq!(
        bar(&refs(&["context_tokens", "context"]))
            .matches("400k")
            .count(),
        1
    );
    assert!(spelled_out.starts_with("m1 | ctx "), "{spelled_out}");
    assert_eq!(bar(&[]), "", "a pinned empty bar is a blank row");
}

fn layout_of(top: Option<&[&str]>, under: &[&str], turn: Option<&[&str]>) -> StatusBarLayout {
    StatusBarLayout {
        top: top.map(refs),
        under: refs(under),
        turn: turn.map(refs),
    }
}

#[test]
fn every_script_command_of_the_three_bars_runs_once_in_first_seen_order() {
    // S1: the rest of the ref is the command, spaces and all.
    let layout = layout_of(
        Some(&["script:b.sh", "model", "script:a.sh"]),
        &["script:a.sh", "script: a.sh", "text:x"],
        Some(&["script:c.sh --flag 'two words'", "script:b.sh"]),
    );
    assert_eq!(
        layout.script_commands(),
        ["b.sh", "a.sh", " a.sh", "c.sh --flag 'two words'"]
    );
    assert!(StatusBarLayout::default().script_commands().is_empty());
}

#[test]
fn a_script_segment_shows_its_commands_last_line_cleaned_and_nothing_before_one() {
    // S1, S2, S3: the line as the runner kept it for exactly that command;
    // a command with none shows nothing.
    let theme = theme();
    let input = StatusInput {
        scripts: vec![
            (
                "a.sh".to_owned(),
                "\u{1b}[31mbranch\tmain\u{1b}[0m".to_owned(),
            ),
            ("b.sh".to_owned(), "other".to_owned()),
        ],
        ..StatusInput::default()
    };
    let ctx = BarCtx {
        width: 200,
        theme: &theme,
        caps: UNICODE,
        spinner: None,
    };
    let drawn = |names: &[&str]| status_bar(&input, Some(&refs(names)), &ctx).text();
    assert_eq!(drawn(&["script:a.sh", "text:end"]), "branch main | end");
    assert_eq!(
        drawn(&["script:never.sh", "script: a.sh", "text:end"]),
        "end"
    );
}

#[test]
fn the_summary_line_shows_the_script_lines_kept_with_its_turn() {
    let theme = theme();
    let ctx = BarCtx {
        width: 80,
        theme: &theme,
        caps: UNICODE,
        spinner: None,
    };
    let summary = |scripts: &[(&str, &str)]| TurnSummary {
        duration: Some(Duration::from_secs(12)),
        outcome: Outcome::Complete,
        model: String::new(),
        context_stats: JsonMap::new(),
        scripts: scripts
            .iter()
            .map(|(command, line)| ((*command).to_owned(), (*line).to_owned()))
            .collect(),
    };
    let layout = refs(&["script:branch.sh", "turn_time"]);
    let drawn =
        |summary: &TurnSummary| turn_summary(summary, Some(&layout), &ctx).map(|row| row.text());
    assert_eq!(
        drawn(&summary(&[("other.sh", "no"), ("branch.sh", "main *")])).as_deref(),
        Some("❋ main * · 12s")
    );
    assert_eq!(
        drawn(&summary(&[])).as_deref(),
        Some("❋ 12s"),
        "a command that gave nothing yet"
    );
}

#[test]
fn statusbar_get_answers_with_the_python_payload() {
    let current = layout_of(Some(&["model", "context"]), &["cwd"], None);
    let (body, change) = cli_config_command("statusbar_get", &JsonMap::new(), &current);
    assert_eq!(change, None);
    assert_eq!(
        body,
        json!({
            "ok": true,
            "status": "success",
            "data": {
                "top": ["model", "context"],
                "under_prompt": ["cwd"],
                "turn": null,
                "turn_default_segments": ["turn_time", "tps"],
                "builtin_segments": [
                    "activity", "notice", "context_percent", "queued", "thread", "model",
                    "reasoning", "context_tokens", "tps", "connection", "cwd"
                ],
                "extra_segments": ["turn_time", "cost", "context_window", "context_bar", "brand"],
                "segment_groups": {
                    "context": ["context_percent", "context_window", "context_tokens", "context_bar"]
                },
            },
        })
    );
    let keys: Vec<&str> = body["data"]
        .as_object()
        .unwrap()
        .keys()
        .map(String::as_str)
        .collect();
    assert_eq!(
        keys,
        [
            "top",
            "under_prompt",
            "turn",
            "turn_default_segments",
            "builtin_segments",
            "extra_segments",
            "segment_groups"
        ],
        "in Python's order"
    );
    let (body, _) = cli_config_command(
        "statusbar_get",
        &JsonMap::new(),
        &layout_of(None, &[], Some(&[])),
    );
    assert_eq!(body["data"]["top"], Value::Null, "None: the default order");
    assert_eq!(
        body["data"]["turn"],
        json!([]),
        "[]: the summary line is hidden"
    );
}

/// A set from `current`: the new layout, its notice, and that the body is
/// the success payload of exactly that layout.
fn accepted(current: &StatusBarLayout, set: Value) -> LayoutChange {
    let (body, change) = cli_config_command("statusbar_set", &args(set.clone()), current);
    let change = change.unwrap_or_else(|| panic!("refused {set}: {body}"));
    let (get, _) = cli_config_command("statusbar_get", &JsonMap::new(), &change.layout);
    assert_eq!(body, get, "{set}");
    change
}

#[test]
fn statusbar_set_pins_hides_and_resets_one_bar_at_a_time() {
    let start = layout_of(None, &["cwd"], Some(&["tps"]));

    let change = accepted(
        &start,
        json!({"bar": "top", "segments": ["model", " TPS ", "context", "text:hi"]}),
    );
    assert_eq!(
        change.layout,
        layout_of(
            Some(&["model", "tps", "context", "text:hi"]),
            &["cwd"],
            Some(&["tps"])
        )
    );
    assert_eq!(
        change.notice,
        "Agent set top bar: model TPS context text:hi"
    );

    let change = accepted(&start, json!({"bar": "under", "segments": ["hidden"]}));
    assert_eq!(change.layout, layout_of(None, &[], Some(&["tps"])));
    assert_eq!(change.notice, "Agent set under bar: hidden");

    let change = accepted(&start, json!({"bar": " Summary ", "segments": ["OFF"]}));
    assert_eq!(
        change.layout,
        layout_of(None, &["cwd"], Some(&[])),
        "hidden"
    );
    assert_eq!(change.notice, "Agent set turn summary line: OFF");

    let change = accepted(&start, json!({"bar": "turn", "segments": []}));
    assert_eq!(change.layout, layout_of(None, &["cwd"], None), "reset");
    assert_eq!(change.notice, "Agent set turn summary line: defaults");

    let pinned = layout_of(Some(&["model"]), &[], None);
    let change = accepted(&pinned, json!({"bar": "TOP", "segments": []}));
    assert_eq!(
        change.layout,
        StatusBarLayout::default(),
        "an empty list resets the top bar"
    );

    for alias in ["under", "under_prompt", "bottom"] {
        let change = accepted(&start, json!({"bar": alias, "segments": ["brand"]}));
        assert_eq!(change.layout.under, refs(&["brand"]), "{alias}");
    }
    // Python reads every item through str(): a lone null is "None", which
    // is the hide sentinel.
    let change = accepted(&start, json!({"bar": "under", "segments": [null]}));
    assert_eq!(change.layout.under, Vec::new());
    // The sentinel ignores blank items around it.
    let change = accepted(&start, json!({"bar": "turn", "segments": ["", " none "]}));
    assert_eq!(change.layout.turn, Some(Vec::new()));
}

#[test]
fn the_notice_is_cleaned_and_cut_to_seventy_columns() {
    let start = StatusBarLayout::default();
    let long: Vec<String> = (0..20).map(|i| format!("text:word{i}")).collect();
    let change = accepted(&start, json!({"bar": "under", "segments": long}));
    assert_eq!(nym_core::text::width(&change.notice), 70);
    assert!(change.notice.ends_with("..."));
    let change = accepted(
        &start,
        json!({"bar": "under", "segments": ["text:a\u{1b}[2J\nb"]}),
    );
    assert_eq!(change.notice, "Agent set under bar: text:a b");
}

#[test]
fn every_refusal_answers_with_the_python_wording_and_changes_nothing() {
    let list = "segments must be a list of segment refs";
    let script = "script: segments cannot be pushed remotely; add them locally with /statusbar set";
    let top = "The top bar cannot be hidden; send an empty segments list to reset it to the \
               defaults instead.";
    let cases: Vec<(Value, String)> = vec![
        (json!({}), list.into()),
        (json!({"bar": "top"}), list.into()),
        (json!({"bar": "top", "segments": "model"}), list.into()),
        (json!({"bar": "top", "segments": {"model": 1}}), list.into()),
        (json!({"bar": "top", "segments": null}), list.into()),
        (
            json!({"bar": "under", "segments": ["cwd", "script:~/x.sh"]}),
            script.into(),
        ),
        (
            json!({"bar": "under", "segments": ["  script:x"]}),
            script.into(),
        ),
        // The script check comes before the bar is read.
        (
            json!({"bar": "nope", "segments": ["script:x"]}),
            script.into(),
        ),
        (
            json!({"bar": "nope", "segments": ["cwd"]}),
            "Unknown bar: nope. Use one of: top, under, turn".into(),
        ),
        (
            json!({"segments": ["cwd"]}),
            "Unknown bar: . Use one of: top, under, turn".into(),
        ),
        (
            json!({"bar": null, "segments": ["cwd"]}),
            "Unknown bar: None. Use one of: top, under, turn".into(),
        ),
        (
            json!({"bar": 3, "segments": ["cwd"]}),
            "Unknown bar: 3. Use one of: top, under, turn".into(),
        ),
        (json!({"bar": "top", "segments": ["off"]}), top.into()),
        (
            json!({"bar": " Top", "segments": ["  Hidden "]}),
            top.into(),
        ),
        (json!({"bar": "top", "segments": ["", "NONE"]}), top.into()),
        (json!({"bar": "top", "segments": [null]}), top.into()),
        (
            json!({"bar": "top", "segments": ["model", ""]}),
            "Empty segment ref.".into(),
        ),
        (
            json!({"bar": "under", "segments": ["text:  "]}),
            "text: ref needs a literal, e.g. text:hello".into(),
        ),
        (
            json!({"bar": "under", "segments": ["cwd", "bogus"]}),
            unknown("bogus"),
        ),
        (
            json!({"bar": "under", "segments": ["cwd", 7]}),
            unknown("7"),
        ),
        (json!({"bar": "under", "segments": [1.5]}), unknown("1.5")),
        (json!({"bar": "under", "segments": [true]}), unknown("True")),
        (
            json!({"bar": "under", "segments": ["off", "cwd"]}),
            unknown("off"),
        ),
    ];
    let current = layout_of(Some(&["model"]), &["cwd"], Some(&[]));
    for (set, error) in cases {
        let (body, change) = cli_config_command("statusbar_set", &args(set.clone()), &current);
        assert_eq!(
            body,
            json!({"ok": false, "status": "error", "error": error}),
            "{set}"
        );
        assert_eq!(change, None, "{set}");
    }
}

#[test]
fn an_unknown_command_type_is_an_error_result() {
    let current = StatusBarLayout::default();
    for (command, named) in [
        ("statusbar_reset", "statusbar_reset"),
        ("", "(missing)"),
        ("STATUSBAR_GET", "STATUSBAR_GET"),
    ] {
        let (body, change) = cli_config_command(command, &JsonMap::new(), &current);
        assert_eq!(
            body,
            json!({
                "ok": false,
                "status": "error",
                "error": format!("Unknown cli_config command type: {named}"),
            })
        );
        assert_eq!(change, None);
    }
}

#[test]
fn a_layout_that_could_not_be_saved_is_reported_as_python_reports_it() {
    assert_eq!(
        cli_config_save_failed(&"disk full"),
        json!({
            "ok": false,
            "status": "error",
            "error": "Could not persist the layout: disk full",
        })
    );
}

#[test]
fn a_long_compaction_message_is_cut_and_leaves_an_error_its_place() {
    let theme = theme();
    let bar = |detail: &str| {
        let ctx = BarCtx {
            width: 80,
            theme: &theme,
            caps: UNICODE,
            spinner: None,
        };
        let input = StatusInput {
            activity: Some(Activity::Working {
                phase: ActivityPhase::Compacting,
                elapsed: Duration::from_secs(12),
                detail: detail.to_owned(),
            }),
            notice: Some(StatusNotice {
                text: "Model overloaded".to_owned(),
                level: NoticeLevel::Error,
            }),
            ..StatusInput::default()
        };
        status_bar(&input, None, &ctx).text()
    };
    assert_eq!(
        bar("Summarizing 120 messages"),
        "Compacting... 12s Summarizing 120 messages | Error: Model overloaded"
    );
    assert_eq!(
        bar(&"Summarizing the thread ".repeat(9)),
        "Compacting... 12s Summarizing the thread Summ... | Error: Model overloaded"
    );
}
