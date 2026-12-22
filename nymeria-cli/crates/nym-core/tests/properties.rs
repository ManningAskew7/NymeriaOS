//! Arbitrary streams, well-formed and not: the reducer, the history loader
//! and the one-shot mapping never panic, the projection stays plain JSON,
//! nothing unsafe reaches a string the session shows, an unknown event only
//! ever adds one diagnostic (`PLAN.md` behavior 40; its envelope's thread
//! id is read, as any event's is), entries below the settled prefix never
//! change, every change is reported, and streamed text cleans the same
//! however it is cut.

use std::time::Duration;

use nym_core::event::{Event, parse};
use nym_core::history::session_from_history;
use nym_core::oneshot::{OneShotJson, OneShotPlain, line};
use nym_core::projection::{digest, project};
use nym_core::pyjson;
use nym_core::state::{
    CommandExchange, CommandLevel, Entry, Session, Step as Block, TranscriptChange, continued,
};
use nym_core::text::{is_unsafe_char, sanitize};
use nym_core::turn::{Ending, StreamEnd, TurnStream};
use proptest::collection::{btree_map, vec};
use proptest::prelude::*;
use proptest::sample::select;
use serde_json::{Map, Value, json};

/// Text with the characters that break terminals and parsers mixed in.
fn text() -> impl Strategy<Value = String> {
    vec(
        prop_oneof![
            4 => select(vec!['a', 'b', ' ', '\n', '\t', '`', '|', '#', '*', 'é', '界']),
            1 => select(vec!['\u{1b}', '\r', '\u{7}', '\u{9b}', '\u{202e}', '\u{200b}', '\u{feff}', '\0']),
        ],
        0..12,
    )
    .prop_map(|chars| chars.into_iter().collect())
}

fn json_value() -> impl Strategy<Value = Value> {
    let leaf = prop_oneof![
        Just(Value::Null),
        any::<bool>().prop_map(Value::Bool),
        any::<i64>().prop_map(Value::from),
        (-1.0e20f64..1.0e20).prop_map(Value::from),
        text().prop_map(Value::String),
    ];
    leaf.prop_recursive(3, 24, 4, |inner| {
        prop_oneof![
            vec(inner.clone(), 0..4).prop_map(Value::Array),
            btree_map(text(), inner, 0..4).prop_map(|map| Value::Object(map.into_iter().collect())),
        ]
    })
}

const TYPES: &[&str] = &[
    "turn_started",
    "llm_call_started",
    "context_usage",
    "thinking",
    "tool_call_delta",
    "tool_call",
    "tool_result",
    "response",
    "workspace_artifact",
    "tool_reload",
    "dispatched",
    "queued",
    "compacting",
    "compacted",
    "context_attached",
    "iteration_limit",
    "turn_rewound",
    "task_started",
    "task_completed",
    "provider_fallback",
    "fallback_hold_reclaimed",
    "provider_retry",
    "error",
    "done",
    "prompt_queued",
    "prompt_injected",
    "prompt_absorbed",
    "turn_halted",
    "subagent_start",
    "hook_approval",
    "turn_replay_gap",
    "not_a_real_type",
];

const KEYS: &[&str] = &[
    "content",
    "id",
    "name",
    "args",
    "result",
    "status",
    "code",
    "update",
    "model",
    "context_stats",
    "dispatched_to",
    "target_thread_id",
    "summary",
    "auto_resumed",
    "messages_removed",
    "autonomous",
    "prompts",
    "prompt_id",
    "source",
    "text",
    "usage",
    "path",
    "tool_call_id",
    "seq",
    "thread_id",
    "duration_ms",
    "held_seconds",
    "dedupe_key",
];

/// A value for a key: often the shape the server sends, sometimes anything.
fn field(key: &'static str) -> BoxedStrategy<Value> {
    let typical: BoxedStrategy<Value> = match key {
        "id" | "tool_call_id" | "prompt_id" | "thread_id" => select(vec!["a", "b", "c", ""])
            .prop_map(Value::from)
            .boxed(),
        "name" => select(vec!["bash", "read", ""])
            .prop_map(Value::from)
            .boxed(),
        "code" => select(vec!["cancelled", "agent_runtime_error", ""])
            .prop_map(Value::from)
            .boxed(),
        "source" => select(vec!["user", "system", "trigger"])
            .prop_map(Value::from)
            .boxed(),
        "update" | "auto_resumed" | "autonomous" => any::<bool>().prop_map(Value::Bool).boxed(),
        "seq" | "messages_removed" | "duration_ms" => (0i64..50).prop_map(Value::from).boxed(),
        "context_stats" | "usage" => (figure(), figure(), figure(), any::<bool>())
            .prop_map(|(input, output, total, recorded)| {
                json!({"input_tokens": input, "output_tokens": output, "total_tokens": total,
                       "turn_recorded": recorded})
            })
            .boxed(),
        "dispatched_to" => prop_oneof![
            Just(json!({})),
            Just(json!({"thread_id": "t2", "title": "T"}))
        ]
        .boxed(),
        "prompts" => vec(
            (
                select(vec!["user", "system"]),
                text(),
                select(vec!["a", "p"]),
            )
                .prop_map(
                    |(source, text, id)| json!({"source": source, "text": text, "prompt_id": id}),
                ),
            0..3,
        )
        .prop_map(Value::Array)
        .boxed(),
        _ => text().prop_map(Value::String).boxed(),
    };
    prop_oneof![4 => typical, 1 => json_value()].boxed()
}

/// A token figure: small, at the ends of the integer ranges, a float of
/// any size, or the wrong type.
fn figure() -> impl Strategy<Value = Value> {
    prop_oneof![
        3 => (0i64..100).prop_map(Value::from),
        2 => any::<i64>().prop_map(Value::from),
        1 => any::<u64>().prop_map(Value::from),
        1 => select(vec![i64::MAX, i64::MIN, i64::MAX - 1]).prop_map(Value::from),
        1 => any::<f64>().prop_map(Value::from),
        1 => select(vec![json!("7"), json!(true), json!(null), json!([1]), json!({"n": 1})]),
    ]
}

fn event_payload() -> impl Strategy<Value = String> {
    let keys = vec(select(KEYS), 0..6);
    (select(TYPES), keys)
        .prop_flat_map(|(kind, keys)| {
            let fields: Vec<BoxedStrategy<(&'static str, Value)>> = keys
                .into_iter()
                .map(|key| field(key).prop_map(move |value| (key, value)).boxed())
                .collect();
            (Just(kind), fields)
        })
        .prop_map(|(kind, fields)| {
            let mut map = Map::new();
            map.insert("type".to_owned(), Value::from(kind));
            for (key, value) in fields {
                map.insert(key.to_owned(), value);
            }
            Value::Object(map).to_string()
        })
}

/// A NUL character marks the hole: serialized JSON never holds a raw one.
const HOLE: char = '\u{0}';

/// An event payload with one value left as a [`HOLE`], at the top level or
/// inside the figures a `done` carries.
fn payload_with_hole() -> impl Strategy<Value = String> {
    let hole = prop_oneof![
        select(KEYS).prop_map(|key| format!(r#""{key}":{HOLE}"#)),
        Just(format!(
            r#""context_stats":{{"cost":{HOLE},"input_tokens":1}}"#
        )),
        Just(format!(r#""usage":{{"total_tokens":{HOLE}}}"#)),
    ];
    (event_payload(), hole).prop_map(|(text, hole)| {
        // The object's closing brace is its last character.
        let body = &text[..text.len() - 1];
        let separator = if body.ends_with('{') { "" } else { "," };
        format!("{body}{separator}{hole}}}")
    })
}

fn fill(hole: &str, token: &str) -> String {
    hole.replacen(HOLE, token, 1)
}

fn non_finite() -> impl Strategy<Value = &'static str> {
    select(vec!["NaN", "Infinity", "-Infinity"])
}

/// Well-formed events, arbitrary JSON, Python's non-finite numbers, and
/// text that is not JSON at all.
fn payload() -> impl Strategy<Value = String> {
    prop_oneof![
        8 => event_payload(),
        1 => json_value().prop_map(|value| value.to_string()),
        1 => (payload_with_hole(), non_finite()).prop_map(|(hole, token)| fill(&hole, token)),
        1 => event_payload().prop_map(|text| text.chars().take(text.chars().count() / 2).collect()),
    ]
}

#[derive(Clone, Debug)]
enum Step {
    Payload(String),
    StartTurn(String),
    /// A slash command run in the session: the echoed line, the output and
    /// a note.
    Command(String, String, String),
}

fn steps() -> impl Strategy<Value = Vec<Step>> {
    vec(
        prop_oneof![
            12 => payload().prop_map(Step::Payload),
            1 => text().prop_map(Step::StartTurn),
            1 => (text(), text(), text()).prop_map(|(line, output, note)| Step::Command(line, output, note)),
        ],
        0..40,
    )
}

fn exchange(line: &str, output: &str, note: &str) -> CommandExchange {
    CommandExchange {
        line: line.to_owned(),
        output: output.to_owned(),
        level: CommandLevel::Error,
        notes: vec![note.to_owned()],
    }
}

/// Every string in the projected transcript, with the key it sits under
/// (`dedupe_key` is an identifier, kept exact, never shown).
fn transcript_strings(value: &Value, key: &str, out: &mut Vec<(String, String)>) {
    match value {
        Value::String(text) if key != "dedupe_key" => out.push((key.to_owned(), text.clone())),
        Value::Array(items) => items
            .iter()
            .for_each(|item| transcript_strings(item, key, out)),
        Value::Object(map) => {
            for (child, item) in map {
                out.push((key.to_owned(), child.clone()));
                transcript_strings(item, child, out);
            }
        }
        _ => {}
    }
}

fn json_strings(value: &Value, out: &mut Vec<String>) {
    match value {
        Value::String(text) => out.push(text.clone()),
        Value::Array(items) => items.iter().for_each(|item| json_strings(item, out)),
        Value::Object(map) => {
            for (key, item) in map {
                out.push(key.clone());
                json_strings(item, out);
            }
        }
        _ => {}
    }
}

/// Every string the session holds for display, read from the session
/// itself rather than the projection. The identifiers the client keeps
/// exact (tool call ids, dedupe keys, queued request ids, the thread id)
/// are left out: they are never shown.
fn display_strings(session: &Session) -> Vec<String> {
    let mut out = Vec::new();
    let json = |value: Value, out: &mut Vec<String>| json_strings(&value, out);
    for entry in &session.transcript {
        match entry {
            Entry::User(user) => {
                out.extend([user.text.clone(), user.context_summary.clone()]);
                for attachment in &user.attachments {
                    out.extend([attachment.name.clone(), attachment.mime_type.clone()]);
                }
            }
            Entry::Assistant(message) => {
                for step in &message.steps {
                    match step {
                        Block::Text(text)
                        | Block::Thinking(text)
                        | Block::Update(text)
                        | Block::Error(text) => {
                            out.push(text.clone());
                        }
                        Block::Tool(tool) => {
                            out.push(tool.name.clone());
                            json(Value::Object(tool.args.clone()), &mut out);
                            json(tool.result.clone(), &mut out);
                            for artifact in &tool.artifacts {
                                out.extend([
                                    artifact.path.clone(),
                                    artifact.name.clone(),
                                    artifact.mime_type.clone(),
                                ]);
                            }
                        }
                    }
                }
                if let Some(dispatch) = &message.dispatch {
                    out.extend([
                        dispatch.thread_id.clone(),
                        dispatch.title.clone(),
                        dispatch.original_thread_id.clone(),
                        dispatch.matched_ref.clone(),
                    ]);
                }
                if let Some(reload) = &message.tool_reload {
                    out.extend(reload.tools.iter().cloned());
                    out.extend([
                        reload.ttl.clone(),
                        reload.source.clone(),
                        reload.reason.clone(),
                    ]);
                    out.extend(reload.skill_name.iter().cloned());
                }
            }
            Entry::Notice(notice) => {
                out.push(notice.text.clone());
                json(Value::Object(notice.details.clone()), &mut out);
            }
            Entry::TurnSummary(summary) => {
                out.push(summary.model.clone());
                json(Value::Object(summary.context_stats.clone()), &mut out);
            }
            Entry::Command(exchange) => {
                out.extend([exchange.line.clone(), exchange.output.clone()]);
                out.extend(exchange.notes.iter().cloned());
            }
        }
    }
    for error in &session.errors {
        out.extend([error.code.clone(), error.text.clone()]);
        json(Value::Object(error.details.clone()), &mut out);
    }
    for diagnostic in &session.diagnostics {
        out.extend([diagnostic.source_type.clone(), diagnostic.message.clone()]);
        json(Value::Object(diagnostic.payload.clone()), &mut out);
    }
    json(Value::Object(session.context_stats.clone()), &mut out);
    out.push(session.model.clone());
    out.extend(session.context_attached.iter().cloned());
    out.extend(
        session
            .last_compaction
            .iter()
            .map(|compaction| compaction.summary.clone()),
    );
    out.extend(session.turn.compacting.iter().cloned());
    if let Some(queue) = &session.turn.queue {
        out.extend([queue.message.clone(), queue.holder.clone()]);
    }
    for artifact in &session.artifacts {
        out.extend([
            artifact.path.clone(),
            artifact.name.clone(),
            artifact.mime_type.clone(),
        ]);
    }
    out
}

fn check_projection(session: &Session) -> Result<(), TestCaseError> {
    let projection = project(session);
    let text = serde_json::to_string(&projection).expect("serializable");
    prop_assert_eq!(
        serde_json::from_str::<Value>(&text).expect("parses back"),
        projection.clone()
    );
    prop_assert_eq!(digest(&projection).len(), 16);
    prop_assert!(pyjson::canonical(&projection).len() >= 2);
    prop_assert!(session.segment_start <= session.transcript.len());
    let mut strings = Vec::new();
    transcript_strings(&projection["transcript"], "transcript", &mut strings);
    for (key, text) in strings {
        prop_assert!(
            !text.chars().any(is_unsafe_char),
            "unsafe text under {}: {:?}",
            key,
            text
        );
    }
    for text in display_strings(session) {
        prop_assert!(
            !text.chars().any(is_unsafe_char),
            "unsafe text held: {:?}",
            text
        );
    }
    Ok(())
}

/// What a change report and the settled prefix promise, checked against the
/// transcript before and after one step.
fn check_change(
    before: &[Entry],
    settled_before: usize,
    change: TranscriptChange,
    session: &Session,
) -> Result<(), TestCaseError> {
    let after = &session.transcript;
    let kept = before.len() - change.removed;
    prop_assert_eq!(after.len(), kept + change.appended, "{:?}", change);
    match change.first {
        None => prop_assert_eq!(after, before),
        Some(first) => {
            prop_assert!(first <= kept, "{:?}", change);
            prop_assert_eq!(&after[..first], &before[..first], "below {:?}", change);
        }
    }
    prop_assert!(change.removed == 0 || change.first.is_some());
    let floor = settled_before.min(kept);
    prop_assert_eq!(
        &after[..floor],
        &before[..floor],
        "a settled entry changed: {:?}",
        change
    );
    // A reply part a later part continues (D66) is printed as final.
    for index in (0..kept.min(before.len())).filter(|index| continued(before, *index)) {
        prop_assert_eq!(
            &after[index],
            &before[index],
            "a continued reply part changed: {:?}",
            change
        );
    }
    if change.removed == 0 {
        prop_assert!(
            session.settled_len() >= settled_before,
            "the prefix shrank without a removal"
        );
    }
    prop_assert!(session.settled_len() >= floor);
    prop_assert!(session.settled_len() <= after.len());
    Ok(())
}

proptest! {
    // Persisted failures would land beside the crate root; failing inputs
    // worth keeping become named unit tests. Case counts follow
    // PROPTEST_CASES (default 256).
    #![proptest_config(ProptestConfig {
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    #[test]
    fn any_stream_reduces_without_panicking_to_plain_json(steps in steps()) {
        let mut session = Session::new(Some("t1".to_owned()));
        let mut protocol = TurnStream::new("t1");
        let mut clock = Duration::ZERO;
        for step in steps {
            clock += Duration::from_millis(7);
            match step {
                Step::StartTurn(message) => {
                    session.start_turn(&message, Vec::new(), clock);
                    protocol = TurnStream::new("t1");
                }
                Step::Payload(payload) => {
                    if let Some(parsed) = protocol.accept(&payload) {
                        session.apply(&parsed, clock);
                    }
                }
                Step::Command(line, output, note) => {
                    session.command(exchange(&line, &output, &note));
                }
            }
            check_projection(&session)?;
        }
        let ending = match protocol.finish(StreamEnd::Clean) {
            Ending::Finished => None,
            Ending::LocalDone(done) => Some(done),
            Ending::Recover { .. } => Some(protocol.turn_lost("http://x", "gone")),
        };
        if let Some(parsed) = ending {
            session.apply(&parsed, clock);
        }
        check_projection(&session)?;
    }

    #[test]
    fn settled_entries_never_change_and_every_change_is_reported(steps in steps()) {
        let mut session = Session::new(Some("t1".to_owned()));
        let mut protocol = TurnStream::new("t1");
        let mut clock = Duration::ZERO;
        for step in steps {
            clock += Duration::from_millis(7);
            let before = session.transcript.clone();
            let settled = session.settled_len();
            let change = match step {
                Step::StartTurn(message) => {
                    protocol = TurnStream::new("t1");
                    session.start_turn(&message, Vec::new(), clock)
                }
                Step::Payload(payload) => match protocol.accept(&payload) {
                    Some(parsed) => session.apply(&parsed, clock),
                    None => continue,
                },
                Step::Command(line, output, note) => session.command(exchange(&line, &output, &note)),
            };
            check_change(&before, settled, change, &session)?;
        }
    }

    /// The Python client keeps no command exchange in its state: whatever
    /// commands run between the events, the projection after every event is
    /// the one the same events give without them.
    #[test]
    fn command_exchanges_never_change_the_projection(steps in steps()) {
        let run = |with_commands: bool| {
            let mut session = Session::new(Some("t1".to_owned()));
            let mut protocol = TurnStream::new("t1");
            let mut projections = Vec::new();
            for step in &steps {
                match step {
                    Step::StartTurn(message) => {
                        protocol = TurnStream::new("t1");
                        session.start_turn(message, Vec::new(), Duration::ZERO);
                    }
                    Step::Payload(payload) => {
                        if let Some(parsed) = protocol.accept(payload) {
                            session.apply(&parsed, Duration::ZERO);
                        }
                    }
                    Step::Command(line, output, note) => {
                        if with_commands {
                            session.command(exchange(line, output, note));
                        }
                        continue;
                    }
                }
                projections.push(project(&session));
            }
            projections
        };
        prop_assert_eq!(run(true), run(false));
    }

    #[test]
    fn streamed_text_cleans_the_same_however_it_is_cut(
        chars in vec(
            prop_oneof![
                3 => select(vec!['a', ' ', '\n', 'é', '界']),
                2 => select(vec!['\u{1b}', '[', ']', ';', '1', 'm', 'P', '\\', '\u{7}', '\r']),
                1 => select(vec!['\u{9b}', '\u{9c}', '\u{9d}', '\u{18}', '\u{2028}', '\u{202e}']),
            ],
            0..40,
        ),
        cuts in vec(any::<prop::sample::Index>(), 0..5),
    ) {
        let text: String = chars.iter().collect();
        let mut points: Vec<usize> = cuts.iter().map(|cut| cut.index(chars.len() + 1)).collect();
        points.sort_unstable();
        let mut session = Session::new(Some("t1".to_owned()));
        session.start_turn("hi", Vec::new(), Duration::ZERO);
        let mut from = 0;
        for point in points.into_iter().chain([chars.len()]) {
            let piece: String = chars[from..point].iter().collect();
            from = point;
            let payload = json!({"type": "response", "content": piece}).to_string();
            session.apply(&parse(&payload, Some("t1")).expect("a payload"), Duration::ZERO);
        }
        let Some(Entry::Assistant(reply)) = session.transcript.get(1) else {
            return Err(TestCaseError::fail("no reply"));
        };
        let shown: String = reply
            .steps
            .iter()
            .map(|step| match step {
                Block::Text(text) => text.as_str(),
                _ => "",
            })
            .collect();
        prop_assert_eq!(reply.steps.len(), 1);
        prop_assert_eq!(shown, sanitize(&text).into_owned());
    }

    #[test]
    fn a_non_finite_number_reads_as_null(hole in payload_with_hole(), token in non_finite()) {
        let with_token = parse(&fill(&hole, token), Some("t1"));
        prop_assert!(with_token.is_some(), "dropped: {}", fill(&hole, token));
        prop_assert_eq!(with_token, parse(&fill(&hole, "null"), Some("t1")));
    }

    #[test]
    fn an_unknown_event_only_adds_one_diagnostic(steps in steps(), fields in vec(select(KEYS), 0..4)) {
        let mut session = Session::new(Some("t1".to_owned()));
        for step in steps {
            match step {
                Step::StartTurn(message) => {
                    session.start_turn(&message, Vec::new(), Duration::ZERO);
                }
                Step::Payload(payload) => {
                    if let Some(parsed) = parse(&payload, Some("t1")) {
                        session.apply(&parsed, Duration::ZERO);
                    }
                }
                Step::Command(line, output, note) => {
                    session.command(exchange(&line, &output, &note));
                }
            }
        }
        // Any field but the thread id, which every event carrying one sets,
        // known or not, as in the Python client: the event is read as
        // belonging to the thread the session shows.
        let mut unknown = Map::new();
        unknown.insert("type".to_owned(), Value::from("never_heard_of_it"));
        for key in fields.into_iter().filter(|key| *key != "thread_id") {
            unknown.insert(key.to_owned(), Value::from("x"));
        }
        let before = project(&session);
        let parsed = parse(&Value::Object(unknown).to_string(), session.thread_id.as_deref()).expect("an object");
        session.apply(&parsed, Duration::ZERO);
        let mut after = project(&session);
        let added = after["diagnostics"].as_array().map_or(0, Vec::len)
            - before["diagnostics"].as_array().map_or(0, Vec::len);
        prop_assert_eq!(added, 1);
        after["diagnostics"] = before["diagnostics"].clone();
        prop_assert_eq!(after, before);
    }

    #[test]
    fn any_history_loads_without_panicking(
        messages in vec(
            prop_oneof![
                3 => (select(vec!["user", "assistant", "system", "ai", "human", "x"]),
                      vec(select(vec!["content", "steps", "tool_calls", "kind", "queued_batch",
                                      "attachments", "hidden", "tool_reload_info", "context_summary"]), 0..5))
                    .prop_flat_map(|(role, keys)| {
                        let fields: Vec<_> = keys.into_iter().map(|key| json_value().prop_map(move |value| (key, value))).collect();
                        (Just(role), fields)
                    })
                    .prop_map(|(role, fields)| {
                        let mut map = Map::new();
                        map.insert("role".to_owned(), Value::from(role));
                        for (key, value) in fields {
                            map.insert(key.to_owned(), value);
                        }
                        Value::Object(map)
                    }),
                1 => json_value(),
            ],
            0..8,
        ),
    ) {
        let session = session_from_history(&json!({"messages": messages}), Some("t1"));
        check_projection(&session)?;
        let session = session_from_history(&Value::Array(messages), None);
        check_projection(&session)?;
    }

    #[test]
    fn one_shot_output_is_json_lines_ending_on_one_done(payloads in vec(payload(), 0..30)) {
        let mut protocol = TurnStream::new("t1");
        let mut mapping = OneShotJson::new();
        let mut out = Vec::new();
        for payload in &payloads {
            if let Some(parsed) = protocol.accept(payload) {
                out.extend(mapping.event(&parsed).as_ref().map(line));
            }
        }
        out.extend(mapping.finish().as_ref().map(line));
        prop_assert!(mapping.finish().is_none(), "one done only");
        for text in &out {
            let object: Value = serde_json::from_str(text).expect("a JSON line");
            prop_assert!(object.is_object());
            prop_assert!(!text.contains('\n'), "one object per line");
        }
        let last: Value = serde_json::from_str(out.last().expect("a done at least")).expect("JSON");
        prop_assert_eq!(&last["type"], "done");
    }

    #[test]
    fn plain_one_shot_output_is_clean_and_ends_its_line(payloads in vec(payload(), 0..30)) {
        let mut protocol = TurnStream::new("t1");
        let mut mapping = OneShotPlain::new();
        let mut stdout = String::new();
        let mut stderr = String::new();
        let mut errors = 0;
        for payload in &payloads {
            if let Some(parsed) = protocol.accept(payload) {
                errors += usize::from(matches!(parsed.event, Event::Error { .. }));
                let output = mapping.event(&parsed);
                stdout.push_str(&output.stdout);
                stderr.push_str(&output.stderr);
            }
        }
        stdout.push_str(&mapping.finish().stdout);
        prop_assert!(!stdout.chars().chain(stderr.chars()).any(is_unsafe_char));
        prop_assert!(stdout.is_empty() || stdout.ends_with('\n'));
        prop_assert!(stderr.is_empty() || stderr.ends_with('\n'));
        prop_assert_eq!(mapping.failed(), errors > 0);
        prop_assert!(stderr.matches("Error: ").count() >= errors);
    }
}
