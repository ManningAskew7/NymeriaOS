//! Property test: the steering machine against a model backend. One thread
//! and one client; every request travels to the backend and every event and
//! answer travels back, in a random order across connections (in order
//! within one stream). Streams drop, and stops and withdrawals get lost on
//! the way. Whatever the order, the rules hold:
//!
//! - a text comes back to the composer at most once;
//! - a text a turn picked up (absorbed, or ran and showed output) never
//!   comes back, unless the client lost sight of it (its stream dropped, or
//!   a withdrawal for it went unanswered) and said so;
//! - a message is sent at most once, and never after it came back;
//! - nothing that was queued when the user's stop went out is sent later,
//!   and nothing is sent into a turn this client asked to stop;
//! - once everything has arrived, nothing is busy or listed, and every
//!   message is accounted for: back in the composer, picked up, or shown as
//!   a turn of its own.

use std::collections::{BTreeMap, HashMap, HashSet};

use proptest::collection::vec;
use proptest::prelude::*;

use super::*;
use crate::event::parse;

const THREAD: &str = "thread-1";
const MESSAGES: usize = 8;
const FILE: &str = " @f.txt";
const UNSURE: &str = "Check the thread before resending.";

const TOOK: &str = r#"{"type": "turn_started", "turn_id": "turn"}"#;
const RESPONSE: &str = r#"{"type": "response", "content": "Done. "}"#;
const ABSORBED: &str = r#"{"type": "prompt_absorbed"}"#;
const DONE: &str = r#"{"type": "done"}"#;
const CANCELLED: &str =
    r#"{"type": "error", "code": "cancelled", "content": "Operation was cancelled."}"#;
const RESTORED: &str = r#"{"type": "error", "code": "restored", "content": "Turn stopped; this queued message was returned to you unprocessed."}"#;
const WITHDRAWN: &str =
    r#"{"type": "error", "code": "withdrawn", "content": "Queued prompt withdrawn."}"#;

fn receipt(prompt_id: &str) -> String {
    format!(
        r#"{{"type": "prompt_queued", "prompt_id": "{prompt_id}", "queue_thread_id": "{THREAD}", "position": 1}}"#
    )
}

fn injected(queue: &[Queued]) -> String {
    let ids: Vec<String> = queue
        .iter()
        .map(|q| format!("\"{}\"", q.prompt_id))
        .collect();
    let prompts: Vec<String> = queue
        .iter()
        .map(|q| {
            format!(
                r#"{{"prompt_id": "{}", "text": "{}"}}"#,
                q.prompt_id, q.text
            )
        })
        .collect();
    format!(
        r#"{{"type": "prompt_injected", "prompt_ids": [{}], "prompts": [{}]}}"#,
        ids.join(", "),
        prompts.join(", ")
    )
}

#[derive(Debug)]
enum Item {
    /// A payload, and the texts a `prompt_injected` in it names.
    Event(String, Vec<String>),
    End,
}

#[derive(Debug, Default)]
struct Stream {
    /// The message it carries.
    text: String,
    items: VecDeque<Item>,
    on_screen: bool,
    seen: Vec<Parsed>,
    closed: bool,
}

#[derive(Debug)]
enum ToServer {
    Chat(MessageId, String),
    Stop(Ticket),
    Withdraw(Ticket, String),
}

#[derive(Debug)]
enum ToClient {
    Stop(Ticket, Option<StopAnswer>),
    Withdraw(Ticket, WithdrawAnswer),
}

#[derive(Debug)]
struct Queued {
    id: MessageId,
    prompt_id: String,
    text: String,
}

/// The backend's side of the thread: what runs, what is queued behind it.
#[derive(Debug, Default)]
struct Backend {
    running: Option<(MessageId, String)>,
    queue: Vec<Queued>,
    prompts: u32,
    texts: HashMap<String, String>,
    /// Texts a turn picked up or ran with output.
    delivered: HashSet<String>,
}

/// One input to the world, picked from what can happen next.
#[derive(Clone, Copy, Debug)]
enum Act {
    Submit,
    Stop,
    Recall,
    Deliver(MessageId),
    Answer(usize),
    Arrive(usize),
    Boundary,
    Output,
    Finish,
    Drop,
}

struct World {
    machine: Steering,
    backend: Backend,
    streams: BTreeMap<MessageId, Stream>,
    dropped: HashSet<MessageId>,
    to_server: Vec<ToServer>,
    to_client: Vec<ToClient>,
    submitted: Vec<String>,
    screen: Option<MessageId>,
    /// Requests whose turn this client asked to stop.
    stopping: HashSet<MessageId>,
    sent: HashSet<String>,
    /// Texts started as the turn on screen.
    started: HashSet<String>,
    /// Texts the transcript shows picked up, or rendered as a turn.
    shown: HashSet<String>,
    returned: Vec<String>,
    /// Texts the client lost sight of: the backend may have them still.
    blind: HashSet<String>,
    /// Rows listed when the user's stop went out.
    frozen: HashSet<String>,
    rows_before: Vec<String>,
    unsure_notices: usize,
    trace: Vec<String>,
    broken: Vec<String>,
}

/// The text a message was submitted as: what comes back may carry its
/// `@file` token.
fn plain(text: &str) -> String {
    text.trim_end_matches(FILE).to_owned()
}

fn outcome(events: &[Parsed]) -> Outcome {
    let last_error = events.iter().rev().find_map(|parsed| match &parsed.event {
        Event::Error { code, .. } => Some(code.as_str()),
        _ => None,
    });
    match last_error {
        None => Outcome::Complete,
        Some(code) if code == code::CANCELLED => Outcome::Cancelled,
        Some(_) => Outcome::Error,
    }
}

impl World {
    fn new() -> Self {
        Self {
            machine: Steering::new(THREAD),
            backend: Backend::default(),
            streams: BTreeMap::new(),
            dropped: HashSet::new(),
            to_server: Vec::new(),
            to_client: Vec::new(),
            submitted: Vec::new(),
            screen: None,
            stopping: HashSet::new(),
            sent: HashSet::new(),
            started: HashSet::new(),
            shown: HashSet::new(),
            returned: Vec::new(),
            blind: HashSet::new(),
            frozen: HashSet::new(),
            rows_before: Vec::new(),
            unsure_notices: 0,
            trace: Vec::new(),
            broken: Vec::new(),
        }
    }

    fn rows(&self) -> Vec<String> {
        self.machine
            .rows()
            .iter()
            .map(|row| row.text.to_owned())
            .collect()
    }

    // The backend.

    fn push(&mut self, id: MessageId, payload: &str, injected: Vec<String>) {
        if !self.dropped.contains(&id) {
            let stream = self.streams.entry(id).or_default();
            stream
                .items
                .push_back(Item::Event(payload.to_owned(), injected));
        }
    }

    fn close(&mut self, id: MessageId, last: &str) {
        self.push(id, last, Vec::new());
        self.push(id, DONE, Vec::new());
        if !self.dropped.contains(&id) {
            self.streams
                .entry(id)
                .or_default()
                .items
                .push_back(Item::End);
        }
    }

    fn arrive(&mut self, id: MessageId, text: String) {
        if self.backend.running.is_none() {
            self.backend.running = Some((id, text));
            self.push(id, TOOK, Vec::new());
        } else {
            self.backend.prompts += 1;
            let prompt_id = format!("p{}", self.backend.prompts);
            self.push(id, &receipt(&prompt_id), Vec::new());
            self.backend.texts.insert(prompt_id.clone(), text.clone());
            self.backend.queue.push(Queued {
                id,
                prompt_id,
                text,
            });
        }
    }

    /// The running turn reaches a tool boundary and absorbs the queue.
    fn boundary(&mut self) {
        let Some((running, _)) = self.backend.running.clone() else {
            return;
        };
        let queue = std::mem::take(&mut self.backend.queue);
        let payload = injected(&queue);
        let texts: Vec<String> = queue.iter().map(|q| q.text.clone()).collect();
        self.push(running, &payload, texts.clone());
        for q in queue {
            self.backend.delivered.insert(q.text.clone());
            self.push(q.id, &payload, texts.clone());
            self.close(q.id, ABSORBED);
        }
    }

    fn output(&mut self) {
        if let Some((id, text)) = self.backend.running.clone() {
            self.backend.delivered.insert(text);
            self.push(id, RESPONSE, Vec::new());
        }
    }

    /// The running turn ends; the oldest queued prompt takes the thread.
    fn finish(&mut self) {
        let Some((id, text)) = self.backend.running.take() else {
            return;
        };
        self.backend.delivered.insert(text);
        self.close(id, RESPONSE);
        if !self.backend.queue.is_empty() {
            let next = self.backend.queue.remove(0);
            self.push(next.id, TOOK, Vec::new());
            self.backend.running = Some((next.id, next.text));
        }
    }

    fn stop(&mut self, ticket: Ticket, lost: bool) {
        if lost {
            self.to_client.push(ToClient::Stop(ticket, None));
            return;
        }
        let idle = self.backend.running.is_none();
        if let Some((id, _)) = self.backend.running.take() {
            self.close(id, CANCELLED);
        }
        let mut restored = Vec::new();
        for q in std::mem::take(&mut self.backend.queue) {
            self.close(q.id, RESTORED);
            restored.push(Restored {
                prompt_id: q.prompt_id,
                text: q.text,
            });
        }
        self.to_client
            .push(ToClient::Stop(ticket, Some(StopAnswer { idle, restored })));
    }

    fn withdraw(&mut self, ticket: Ticket, prompt_id: &str, lost: bool) {
        let answer = if lost {
            if let Some(text) = self.backend.texts.get(prompt_id) {
                self.blind.insert(text.clone());
            }
            WithdrawAnswer::Failed
        } else if let Some(at) = self
            .backend
            .queue
            .iter()
            .position(|q| q.prompt_id == prompt_id)
        {
            let q = self.backend.queue.remove(at);
            self.close(q.id, WITHDRAWN);
            WithdrawAnswer::Withdrawn
        } else {
            WithdrawAnswer::NotQueued
        };
        self.to_client.push(ToClient::Withdraw(ticket, answer));
    }

    // The client.

    /// Carries out effects. `queued`: they answer an event of this sent
    /// message's own stream (a stop among them is a late stop for it).
    fn apply(&mut self, effects: Vec<Effect>, queued: Option<MessageId>) {
        for effect in effects {
            match effect {
                Effect::Start { id, text } => {
                    self.sending(&text, None);
                    self.started.insert(plain(&text));
                    self.screen = Some(id);
                    let stream = self.streams.entry(id).or_default();
                    stream.on_screen = true;
                    stream.text = plain(&text);
                    self.to_server.push(ToServer::Chat(id, text));
                }
                Effect::Send {
                    id,
                    thread_id,
                    text,
                } => {
                    assert_eq!(thread_id, THREAD);
                    self.sending(&text, self.screen);
                    self.streams.entry(id).or_default().text = plain(&text);
                    self.to_server.push(ToServer::Chat(id, text));
                }
                Effect::Withdraw {
                    ticket,
                    thread_id,
                    prompt_id,
                } => {
                    assert_eq!(thread_id, THREAD);
                    self.to_server.push(ToServer::Withdraw(ticket, prompt_id));
                }
                Effect::Stop { ticket, thread_id } => {
                    assert_eq!(thread_id, THREAD);
                    match queued {
                        // A late stop, for the turn this message became.
                        Some(id) => {
                            self.stopping.insert(id);
                        }
                        None => {
                            self.stopping.extend(self.screen);
                            self.frozen
                                .extend(self.rows_before.iter().map(|t| plain(t)));
                        }
                    }
                    self.to_server.push(ToServer::Stop(ticket));
                }
                Effect::HandBack { texts } => {
                    for text in &texts {
                        let text = plain(text);
                        if self.returned.contains(&text) {
                            self.broken.push(format!("{text} came back twice"));
                        }
                        self.returned.push(text);
                    }
                }
                Effect::Notice { text, .. } => {
                    if text.contains(UNSURE) {
                        self.unsure_notices += 1;
                    }
                }
                Effect::Render {
                    id,
                    text,
                    events,
                    ended,
                } => {
                    self.shown.insert(text);
                    self.screen = Some(id);
                    let stream = self.streams.entry(id).or_default();
                    stream.on_screen = true;
                    let outcome = outcome(&stream.seen);
                    for parsed in events {
                        let effects = self.machine.turn_event(&parsed.event);
                        self.apply(effects, None);
                    }
                    if ended {
                        let effects = self.machine.turn_ended(outcome);
                        self.apply(effects, None);
                    }
                }
                Effect::LetGo { id } => {
                    self.broken.push(format!("let go of {id:?} with no switch"))
                }
            }
        }
    }

    fn sending(&mut self, text: &str, into: Option<MessageId>) {
        let text = plain(text);
        if !self.sent.insert(text.clone()) {
            self.broken.push(format!("{text} was sent twice"));
        }
        if self.returned.contains(&text) {
            self.broken
                .push(format!("{text} was sent after it came back"));
        }
        if self.frozen.contains(&text) {
            self.broken.push(format!(
                "{text} was queued when the stop went out, and sent"
            ));
        }
        if into.is_some_and(|screen| self.stopping.contains(&screen)) {
            self.broken
                .push(format!("{text} was sent into a turn being stopped"));
        }
    }

    /// Hands one input to the machine, with the rows it saw before.
    fn input(
        &mut self,
        queued: Option<MessageId>,
        call: impl FnOnce(&mut Steering) -> Vec<Effect>,
    ) {
        self.rows_before = self.rows();
        let effects = call(&mut self.machine);
        self.apply(effects, queued);
    }

    fn deliver(&mut self, id: MessageId) {
        let Some(stream) = self.streams.get_mut(&id) else {
            return;
        };
        let Some(item) = stream.items.pop_front() else {
            return;
        };
        let on_screen = stream.on_screen;
        match item {
            Item::End => {
                stream.closed = true;
                if on_screen {
                    let outcome = outcome(&stream.seen);
                    self.input(None, |machine| machine.turn_ended(outcome));
                } else {
                    self.input(Some(id), |machine| machine.queued_end(id));
                }
            }
            Item::Event(payload, texts) => {
                let parsed = parse(&payload, Some(THREAD)).expect("a payload");
                stream.seen.push(parsed.clone());
                if on_screen {
                    self.shown.extend(texts);
                    self.input(None, |machine| machine.turn_event(&parsed.event));
                } else {
                    self.input(Some(id), |machine| machine.queued_event(id, &parsed));
                }
            }
        }
    }

    fn options(&self) -> Vec<Act> {
        let mut options = vec![Act::Stop, Act::Recall, Act::Drop];
        if self.submitted.len() < MESSAGES {
            options.push(Act::Submit);
        }
        options.extend(
            self.streams
                .iter()
                .filter(|(_, stream)| !stream.items.is_empty())
                .map(|(id, _)| Act::Deliver(*id)),
        );
        options.extend((0..self.to_client.len()).map(Act::Answer));
        options.extend((0..self.to_server.len()).map(Act::Arrive));
        if self.backend.running.is_some() {
            options.extend([Act::Output, Act::Finish]);
            if !self.backend.queue.is_empty() {
                options.push(Act::Boundary);
            }
        }
        options
    }

    fn act(&mut self, act: Act, param: u32) {
        self.trace.push(format!("{act:?}/{param}"));
        match act {
            Act::Submit => {
                let n = self.submitted.len() + 1;
                let message = match param % 4 {
                    2 => Message {
                        text: format!("m{n}"),
                        typed: format!("m{n}{FILE}"),
                        attachments: true,
                    },
                    3 => Message::new(&format!("@h m{n}")),
                    _ => Message::new(&format!("m{n}")),
                };
                self.submitted.push(message.text.clone());
                self.input(None, |machine| machine.submit(message).1);
            }
            Act::Stop => self.input(None, Steering::stop_asked),
            Act::Recall => self.input(None, Steering::recall_asked),
            Act::Deliver(id) => self.deliver(id),
            Act::Answer(at) => match self.to_client.remove(at) {
                ToClient::Stop(ticket, answer) => {
                    self.input(None, |machine| machine.stop_answered(ticket, answer));
                }
                ToClient::Withdraw(ticket, answer) => {
                    self.input(None, |machine| machine.withdraw_answered(ticket, answer));
                }
            },
            Act::Arrive(at) => {
                let lost = param.is_multiple_of(5);
                match self.to_server.remove(at) {
                    ToServer::Chat(id, text) => self.arrive(id, text),
                    ToServer::Stop(ticket) => self.stop(ticket, lost),
                    ToServer::Withdraw(ticket, prompt_id) => {
                        self.withdraw(ticket, &prompt_id, lost)
                    }
                }
            }
            Act::Boundary => self.boundary(),
            Act::Output => self.output(),
            Act::Finish => self.finish(),
            Act::Drop => {
                let open: Vec<MessageId> = self
                    .streams
                    .iter()
                    .filter(|(id, stream)| {
                        !stream.on_screen && !stream.closed && !self.dropped.contains(id)
                    })
                    .map(|(id, _)| *id)
                    .collect();
                if !open.is_empty() {
                    let id = open[param as usize % open.len()];
                    self.dropped.insert(id);
                    let stream = self.streams.get_mut(&id).expect("an open stream");
                    self.blind.insert(stream.text.clone());
                    stream.items.clear();
                    stream.items.push_back(Item::End);
                }
            }
        }
    }

    /// Everything still on its way arrives; the backend finishes its turns.
    fn drain(&mut self) {
        for _ in 0..10_000 {
            if !self.to_server.is_empty() {
                self.act(Act::Arrive(0), 1);
            } else if !self.to_client.is_empty() {
                self.act(Act::Answer(0), 1);
            } else if let Some(id) = self
                .streams
                .iter()
                .find(|(_, stream)| !stream.items.is_empty())
                .map(|(id, _)| *id)
            {
                self.act(Act::Deliver(id), 1);
            } else if self.backend.running.is_some() {
                self.act(Act::Finish, 1);
            } else {
                return;
            }
        }
        self.broken.push("the world never settled".to_owned());
    }

    /// The rules that hold at the end, once everything has arrived.
    fn settled(&mut self) {
        if self.machine.busy() || self.machine.count() > 0 {
            self.broken.push(format!(
                "still busy ({}) or listed: {:?}",
                self.machine.busy(),
                self.rows()
            ));
        }
        let delivered = &self.backend.delivered;
        for text in &self.returned {
            if (delivered.contains(text) || self.shown.contains(text)) && !self.blind.contains(text)
            {
                self.broken
                    .push(format!("{text} came back although a turn picked it up"));
            }
        }
        if self
            .returned
            .iter()
            .any(|text| delivered.contains(text) && self.blind.contains(text))
            && self.unsure_notices == 0
        {
            self.broken
                .push("a text came back that a turn took, and no notice said to check".to_owned());
        }
        for text in &self.submitted {
            // A message started as the turn on screen is in the transcript,
            // even when it was stopped before it showed anything.
            let accounted = self.returned.contains(text)
                || delivered.contains(text)
                || self.shown.contains(text)
                || self.started.contains(text);
            if !accounted {
                self.broken.push(format!("{text} vanished"));
            }
        }
    }
}

proptest! {
    // Persisted failures would land in a directory beside the crate root,
    // outside this module; failing inputs worth keeping become unit tests.
    #![proptest_config(ProptestConfig {
        failure_persistence: None,
        ..ProptestConfig::default()
    })]

    #[test]
    fn queued_messages_come_back_at_most_once_and_never_once_delivered(
        choices in vec(any::<u32>(), 1..160),
    ) {
        let mut world = World::new();
        for choice in choices {
            let options = world.options();
            let pick = choice as usize % options.len();
            world.act(options[pick], choice / options.len() as u32);
        }
        world.drain();
        world.settled();
        prop_assert!(
            world.broken.is_empty(),
            "{:?}\ntrace: {}",
            world.broken,
            world.trace.join(" ")
        );
    }
}
