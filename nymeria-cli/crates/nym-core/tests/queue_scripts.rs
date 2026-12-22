//! The shared queue scripts (`conformance/cli/queues/`), run through the
//! steering machine the way their README specifies. This file plays the
//! session: it carries out the machine's effects (a `Start` request's
//! stream is the turn on screen, a `Send` request's stream goes back as
//! queued events until the machine renders it), answers stops and
//! withdrawals when a step says, and checks after every step what the
//! client must show: requests made, texts handed back, notices, turns
//! rendered, the queued panel and whether the prompt is busy. Where a step
//! says the Rust client differs on purpose, its `rust` value is the one
//! held. Across a whole script, no text comes back twice, and none comes
//! back that a turn on screen showed picked up.

use std::collections::{HashMap, VecDeque};
use std::path::{Path, PathBuf};

use nym_core::event::{self, Event, Parsed, QueueKind};
use nym_core::state::Outcome;
use nym_core::steering::{
    Effect, Level, Message, MessageId, Restored, Steering, StopAnswer, Ticket, WithdrawAnswer,
};
use serde_json::{Value, json};

const THREAD: &str = "thread-1";

fn queues_dir() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../conformance/cli/queues")
}

fn scripts() -> Vec<(String, Value)> {
    let mut paths: Vec<PathBuf> = std::fs::read_dir(queues_dir())
        .expect("the queues directory")
        .map(|entry| entry.expect("an entry").path())
        .filter(|path| path.extension().is_some_and(|ext| ext == "json"))
        .collect();
    paths.sort();
    paths
        .into_iter()
        .map(|path| {
            let text = std::fs::read_to_string(&path).expect("readable");
            let value: Value = serde_json::from_str(&text)
                .unwrap_or_else(|error| panic!("{}: {error}", path.display()));
            let stem = path
                .file_stem()
                .expect("a name")
                .to_string_lossy()
                .into_owned();
            (stem, value)
        })
        .collect()
}

/// One request the script names by its message's text.
struct Request {
    id: MessageId,
    /// Its stream is the turn on screen (started, or rendered).
    on_screen: bool,
    let_go: bool,
    events: Vec<Parsed>,
}

#[derive(Default)]
struct Seen {
    requests: Vec<Value>,
    returned: Vec<Value>,
    notices: Vec<Value>,
    rendered: Vec<Value>,
}

struct Session {
    machine: Steering,
    requests: HashMap<String, Request>,
    stops: VecDeque<Ticket>,
    withdrawals: Vec<(Ticket, String)>,
    seen: Seen,
    returned: Vec<String>,
    picked_up: Vec<String>,
}

impl Session {
    fn new() -> Self {
        Self {
            machine: Steering::new(THREAD),
            requests: HashMap::new(),
            stops: VecDeque::new(),
            withdrawals: Vec::new(),
            seen: Seen::default(),
            returned: Vec::new(),
            picked_up: Vec::new(),
        }
    }

    fn apply(&mut self, effects: Vec<Effect>) {
        for effect in effects {
            match effect {
                Effect::Start { id, text } => {
                    self.seen.requests.push(json!({"turn": text}));
                    self.requests.insert(
                        text,
                        Request {
                            id,
                            on_screen: true,
                            let_go: false,
                            events: Vec::new(),
                        },
                    );
                }
                Effect::Send { id, text, .. } => {
                    self.seen.requests.push(json!({"steer": text}));
                    self.requests.insert(
                        text,
                        Request {
                            id,
                            on_screen: false,
                            let_go: false,
                            events: Vec::new(),
                        },
                    );
                }
                Effect::Withdraw {
                    ticket,
                    thread_id,
                    prompt_id,
                } => {
                    self.seen
                        .requests
                        .push(json!({"withdraw": {"prompt_id": prompt_id, "thread": thread_id}}));
                    self.withdrawals.push((ticket, prompt_id));
                }
                Effect::Stop { ticket, thread_id } => {
                    self.seen.requests.push(json!({"stop": thread_id}));
                    self.stops.push_back(ticket);
                }
                Effect::HandBack { texts } => {
                    self.returned.extend(texts.iter().cloned());
                    self.seen.returned.push(json!(texts));
                }
                Effect::Notice { level, text } => {
                    let level = match level {
                        Level::Info => "info",
                        Level::Warning => "warning",
                    };
                    self.seen.notices.push(json!([level, text]));
                }
                Effect::Render {
                    id,
                    text,
                    events,
                    ended,
                } => {
                    self.seen.rendered.push(json!(text));
                    let request = self.request_by_id(id);
                    request.on_screen = true;
                    let outcome = outcome(&request.events);
                    for parsed in &events {
                        self.on_screen_event(parsed);
                    }
                    if ended {
                        let effects = self.machine.turn_ended(outcome);
                        self.apply(effects);
                    }
                }
                Effect::LetGo { id } => self.request_by_id(id).let_go = true,
            }
        }
    }

    fn request_by_id(&mut self, id: MessageId) -> &mut Request {
        self.requests
            .values_mut()
            .find(|request| request.id == id)
            .expect("a request the machine made")
    }

    fn on_screen_event(&mut self, parsed: &Parsed) {
        if let Event::PromptQueue {
            kind: QueueKind::PromptInjected,
            prompts,
            ..
        } = &parsed.event
        {
            self.picked_up.extend(
                prompts
                    .iter()
                    .filter_map(|prompt| prompt.get("text").and_then(Value::as_str))
                    .map(str::to_owned),
            );
        }
        let effects = self.machine.turn_event(&parsed.event);
        self.apply(effects);
    }

    /// Plays one step; `Err` when it answers a request the machine never
    /// made (the machine went another way, so the rest of the script is moot).
    fn step(&mut self, step: &Value) -> Result<(), String> {
        match step["do"].as_str().expect("a step kind") {
            "submit" => {
                let text = step["text"].as_str().expect("text").to_owned();
                let typed = step["typed"].as_str().unwrap_or(&text).to_owned();
                let message = Message {
                    text,
                    typed,
                    attachments: step["attachments"].as_bool().unwrap_or(false),
                };
                let (_, effects) = self.machine.submit(message);
                self.apply(effects);
            }
            "stream" => {
                let of = step["of"].as_str().expect("of");
                for payload in step["events"].as_array().expect("events") {
                    let parsed =
                        event::parse(&payload.to_string(), Some(THREAD)).expect("a payload");
                    let request = self
                        .requests
                        .get_mut(of)
                        .ok_or_else(|| format!("{of:?} was never sent"))?;
                    request.events.push(parsed.clone());
                    if request.let_go {
                        continue;
                    }
                    if request.on_screen {
                        self.on_screen_event(&parsed);
                    } else {
                        let id = request.id;
                        let effects = self.machine.queued_event(id, &parsed);
                        self.apply(effects);
                    }
                }
                if step["end"].as_bool().unwrap_or(false) {
                    let request = self
                        .requests
                        .get(of)
                        .ok_or_else(|| format!("{of:?} was never sent"))?;
                    if request.let_go {
                        return Ok(());
                    }
                    let effects = if request.on_screen {
                        let outcome = outcome(&request.events);
                        self.machine.turn_ended(outcome)
                    } else {
                        self.machine.queued_end(request.id)
                    };
                    self.apply(effects);
                }
            }
            "stop" => {
                let effects = self.machine.stop_asked();
                self.apply(effects);
            }
            "stop_answer" => {
                let ticket = self.stops.pop_front().ok_or("no stop to answer")?;
                let answer = if step["fails"].as_bool().unwrap_or(false) {
                    None
                } else {
                    Some(StopAnswer {
                        idle: step["status"] == "idle",
                        restored: step["restored"]
                            .as_array()
                            .expect("restored")
                            .iter()
                            .map(|prompt| Restored {
                                prompt_id: prompt["prompt_id"].as_str().unwrap_or("").to_owned(),
                                text: prompt["text"].as_str().unwrap_or("").to_owned(),
                            })
                            .collect(),
                    })
                };
                let effects = self.machine.stop_answered(ticket, answer);
                self.apply(effects);
            }
            "withdraw_answer" => {
                let prompt_id = step["prompt_id"].as_str().expect("prompt_id");
                let at = self
                    .withdrawals
                    .iter()
                    .position(|(_, id)| id == prompt_id)
                    .ok_or_else(|| format!("no withdrawal of {prompt_id} to answer"))?;
                let (ticket, _) = self.withdrawals.remove(at);
                let answer = match step["answer"].as_str() {
                    Some("withdrawn") => WithdrawAnswer::Withdrawn,
                    Some("not_queued") => WithdrawAnswer::NotQueued,
                    Some("fails") => WithdrawAnswer::Unreached,
                    other => panic!("unknown withdrawal answer {other:?}"),
                };
                let effects = self.machine.withdraw_answered(ticket, answer);
                self.apply(effects);
            }
            "recall" => {
                let effects = self.machine.recall_asked();
                self.apply(effects);
            }
            "switch" => {
                let effects = self
                    .machine
                    .thread_switched(step["thread"].as_str().expect("thread"));
                self.apply(effects);
            }
            other => panic!("unknown step {other}"),
        }
        Ok(())
    }

    /// What this step showed, in the scripts' shape.
    fn shown(&mut self) -> Value {
        let seen = std::mem::take(&mut self.seen);
        let panel: Vec<&str> = self.machine.rows().iter().map(|row| row.text).collect();
        json!({
            "requests": seen.requests,
            "returned": seen.returned,
            "notices": seen.notices,
            "rendered": seen.rendered,
            "panel": panel,
            "busy": self.machine.busy(),
        })
    }
}

/// The outcome the session's reducer gives a turn: stopped when it said
/// `cancelled`, failed on another error, else complete.
fn outcome(events: &[Parsed]) -> Outcome {
    let last_error = events.iter().rev().find_map(|parsed| match &parsed.event {
        Event::Error { code, .. } => Some(code.as_str()),
        _ => None,
    });
    match last_error {
        None => Outcome::Complete,
        Some(code) if code == event::code::CANCELLED => Outcome::Cancelled,
        Some(_) => Outcome::Error,
    }
}

/// The value the Rust client is held to for `key`: the `rust` override
/// when the step has one, else the shared value, else (for the lists every
/// step checks) none.
fn held(expect: &Value, key: &str) -> Option<Value> {
    if let Some(value) = expect.get("rust").and_then(|rust| rust.get(key)) {
        return Some(value.clone());
    }
    if let Some(value) = expect.get(key) {
        return Some(value.clone());
    }
    ["requests", "returned", "notices", "rendered"]
        .contains(&key)
        .then(|| json!([]))
}

/// Every difference between what the script expects and what the machine
/// did, as lines naming the script and step.
fn run(id: &str, script: &Value) -> Vec<String> {
    let mut session = Session::new();
    let mut failures = Vec::new();
    for (number, step) in script["steps"]
        .as_array()
        .expect("steps")
        .iter()
        .enumerate()
    {
        if let Err(why) = session.step(step) {
            failures.push(format!("{id} step {} ({}): {why}", number + 1, step["do"]));
            break;
        }
        let shown = session.shown();
        let expect = step.get("expect").cloned().unwrap_or_else(|| json!({}));
        for key in [
            "requests", "returned", "notices", "rendered", "panel", "busy",
        ] {
            if let Some(wanted) = held(&expect, key)
                && wanted != shown[key]
            {
                failures.push(format!(
                    "{id} step {} ({}): {key} expected {wanted}, got {}",
                    number + 1,
                    step["do"],
                    shown[key]
                ));
            }
        }
    }
    let mut once = std::collections::HashSet::new();
    for text in &session.returned {
        if !once.insert(text) {
            failures.push(format!("{id}: {text:?} came back to the composer twice"));
        }
        if session.picked_up.contains(text) {
            failures.push(format!(
                "{id}: {text:?} came back although the turn on screen picked it up"
            ));
        }
    }
    failures
}

#[test]
fn every_queue_script_holds_for_the_steering_machine() {
    let scripts = scripts();
    assert!(scripts.len() >= 20, "the corpus is there");
    let failures: Vec<String> = scripts
        .iter()
        .flat_map(|(id, script)| run(id, script))
        .collect();
    assert!(failures.is_empty(), "\n{}", failures.join("\n"));
}

#[test]
fn the_scripts_cover_the_races_the_plan_names() {
    let ids: Vec<String> = scripts().into_iter().map(|(id, _)| id).collect();
    for wanted in [
        "absorbed-at-a-boundary",
        "two-quick-messages",
        "message-becomes-its-own-turn",
        "stranded-withdrawn",
        "stranded-not-queued",
        "stranded-unreachable",
        "stop-answer-first",
        "stop-restore-first",
        "stop-before-the-receipt",
        "stop-without-a-receipt",
        "late-turn-after-stop",
        "recall-partial-failure",
        "recall-racing-a-stop",
        "observer-lost-after-receipt",
        "observer-lost-without-receipt",
        "picked-up-out-of-sight",
        "attachment-holds-the-line",
        "mention-waits",
        "other-clients-prompts-in-the-stop",
        "thread-switch-with-messages-outstanding",
        "queued-only-request-withdrawn",
    ] {
        assert!(ids.iter().any(|id| id == wanted), "missing script {wanted}");
    }
}

#[test]
fn the_reader_sees_a_broken_expectation() {
    // The harness must catch a difference, not only echo the machine.
    let (_, mut script) = scripts()
        .into_iter()
        .find(|(id, _)| id == "stop-answer-first")
        .expect("the script");
    let steps = script["steps"].as_array_mut().expect("steps");
    let answer = steps
        .iter_mut()
        .find(|step| step["do"] == "stop_answer")
        .expect("a stop answer");
    answer["expect"]["returned"] = json!([["second"]]);
    let failures = run("stop-answer-first", &script);
    assert!(
        failures
            .iter()
            .any(|line| line.contains("returned expected")),
        "{failures:?}"
    );
}
