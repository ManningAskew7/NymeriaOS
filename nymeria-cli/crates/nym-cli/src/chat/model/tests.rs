//! The session's decisions, one behavior at a time. Everything here runs
//! without a terminal or a backend: keys and updates go in, effects and state
//! come out.

use nym_core::composer::KeyCode;
use nym_core::event;
use nym_core::state::{CommandExchange, Entry, Outcome};
use nym_core::watch::FeedEvent;
use nym_protocol::{Delivery, RestoredPrompt, StopOutcome, StopStatus};
use nym_render::status::{Activity, ActivityPhase, Connection as LinkState, NoticeLevel};
use serde_json::json;

use super::bar::{NOTICE_TTL, POLL_EVERY};
use super::*;
use crate::turn_io::{TurnEnd, TurnUpdate};

const THREAD: &str = "thread-1";

fn at(ms: u64) -> Duration {
    Duration::from_millis(ms)
}

fn fresh_id() -> String {
    "0000abcd".to_owned()
}

fn chat() -> Chat {
    chat_at("http://backend.test")
}

fn chat_at(api_url: &str) -> Chat {
    Chat::new(
        api_url,
        History::default(),
        crate::look::Appearance::default(),
        true,
        fresh_id,
    )
}

fn connection(opened: Option<Opened>) -> Connected {
    Connected {
        origin: Origin::default(),
        identity: Identity::default(),
        latency_ms: 12,
        warnings: Vec::new(),
        opened,
        account: None,
        backend_version: "1.0.0".to_owned(),
    }
}

fn said(text: &str) -> Note {
    Note::Said(text.to_owned())
}

impl Note {
    fn text(&self) -> &str {
        match self {
            Self::Said(text) | Self::Answer { output: text, .. } => text,
        }
    }
}

fn opened(title: &str) -> Opened {
    Opened {
        thread: ThreadRef {
            id: THREAD.to_owned(),
            title: title.to_owned(),
            updated_at: String::new(),
            created_at: String::new(),
        },
        history: json!([]),
        status: None,
        overview: Err("not asked".to_owned()),
    }
}

/// A session connected to an existing thread, with no catalog: the fetch
/// it asked for failed.
fn ready() -> Chat {
    let mut chat = chat();
    assert_eq!(
        chat.connected(connection(Some(opened("A title"))), at(0)),
        vec![
            Effect::FetchCatalog,
            Effect::Watch(WatchEffect::FetchPrompts)
        ]
    );
    assert_eq!(
        chat.catalog_fetched(Err("refused".to_owned()), at(0)),
        (vec![], false)
    );
    chat
}

/// Types `text` and presses Enter.
fn submit(chat: &mut Chat, text: &str, now: Duration) -> Vec<Effect> {
    let mut effects = Vec::new();
    for character in text.chars() {
        effects.extend(chat.key(Key::char(character), now));
    }
    effects.extend(chat.key(Key::plain(KeyCode::Enter), now));
    effects
}

/// The effects other than keeping the line in the history.
fn acts(effects: Vec<Effect>) -> Vec<Effect> {
    effects
        .into_iter()
        .filter(|effect| !matches!(effect, Effect::Remember(_)))
        .collect()
}

/// The lines kept in the history.
fn remembered(effects: &[Effect]) -> Vec<&str> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Remember(line) => Some(line.as_str()),
            _ => None,
        })
        .collect()
}

fn sends(effects: &[Effect]) -> Vec<&TurnRequest> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Send { request, .. } => Some(request),
            _ => None,
        })
        .collect()
}

fn stops(effects: &[Effect]) -> usize {
    effects
        .iter()
        .filter(|effect| matches!(effect, Effect::Stop { .. }))
        .count()
}

/// The threads the stops among `effects` ask for.
fn stop_threads(effects: &[Effect]) -> Vec<&str> {
    effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Stop { thread_id, .. } => Some(thread_id.as_str()),
            _ => None,
        })
        .collect()
}

/// The ticket of the one stop among `effects`.
fn stop_of(effects: &[Effect]) -> Ticket {
    let tickets: Vec<Ticket> = effects
        .iter()
        .filter_map(|effect| match effect {
            Effect::Stop { ticket, .. } => Some(*ticket),
            _ => None,
        })
        .collect();
    assert_eq!(tickets.len(), 1, "{effects:?}");
    tickets[0]
}

/// The answer to the user's stop that is out.
fn answer_stop(chat: &mut Chat, answer: Result<StopOutcome, String>, now: Duration) -> Vec<Effect> {
    let ticket = chat.steering.stop_out().expect("a stop is out");
    chat.stopped(ticket, answer, now)
}

/// The queued panel's rows.
fn queued(chat: &Chat) -> Vec<String> {
    chat.steering
        .rows()
        .iter()
        .map(|row| row.text.to_owned())
        .collect()
}

fn wire(payload: serde_json::Value) -> TurnUpdate {
    TurnUpdate::Event(event::parse(&payload.to_string(), Some(THREAD)).expect("an event"))
}

fn reply(text: &str) -> TurnUpdate {
    wire(json!({"type": "response", "content": text, "thread_id": THREAD, "seq": 2}))
}

fn done() -> TurnUpdate {
    wire(json!({"type": "done", "thread_id": THREAD, "model": "model-x", "seq": 9}))
}

fn cancelled() -> TurnUpdate {
    wire(json!({"type": "error", "content": "Stopped.", "code": "cancelled", "thread_id": THREAD}))
}

fn ended(delivery: Delivery) -> TurnUpdate {
    TurnUpdate::Ended(TurnEnd { delivery })
}

/// Runs a whole clean turn for the message in flight.
fn complete_turn(chat: &mut Chat, now: Duration) -> Vec<Effect> {
    assert_eq!(chat.turn(reply("ok"), now), vec![]);
    assert_eq!(chat.turn(done(), now), vec![]);
    chat.turn(ended(Delivery::Answered), now)
}

fn user_messages(chat: &Chat) -> Vec<String> {
    chat.session
        .transcript
        .iter()
        .filter_map(|entry| match entry {
            Entry::User(message) => Some(message.text.clone()),
            _ => None,
        })
        .collect()
}

/// The lines in the transcript that are no command's and no reply's: where
/// they came in a turn, or under the reply being written.
fn notices(chat: &Chat) -> Vec<String> {
    chat.session
        .transcript
        .iter()
        .filter_map(|entry| match entry {
            Entry::Notice(notice) => Some(notice.text.clone()),
            Entry::Command(exchange) if exchange.line.is_empty() && exchange.output.is_empty() => {
                Some(exchange.notes.join("\n"))
            }
            _ => None,
        })
        .collect()
}

fn notice_text(chat: &Chat, now: Duration) -> String {
    chat.notice(now)
        .map(|notice| notice.text)
        .unwrap_or_default()
}

// ----- sending ---------------------------------------------------------------

#[test]
fn enter_sends_the_message_and_echoes_it() {
    let mut chat = ready();
    let effects = submit(&mut chat, "  hello there ", at(10));
    let sent = sends(&effects);
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0].thread_id, THREAD);
    assert_eq!(sent[0].message, "hello there");
    assert!(!sent[0].claim_first, "the thread exists");
    assert_eq!(user_messages(&chat), ["hello there"]);
    assert!(chat.busy.is_some());
    assert_eq!(chat.composer.text(), "", "the composer is free again");
}

#[test]
fn a_new_thread_is_claimed_under_a_fresh_id_and_named_once_claimed() {
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    let effects = submit(&mut chat, "first", at(10));
    let sent = sends(&effects);
    assert_eq!(sent[0].thread_id, "0000abcd");
    assert!(sent[0].claim_first);
    assert!(chat.thread.is_none(), "not a thread until the claim held");
    chat.turn(TurnUpdate::Claimed, at(20));
    assert_eq!(
        chat.thread.as_ref().map(|thread| thread.id.as_str()),
        Some("0000abcd")
    );

    // The next message goes to that thread, with no second claim.
    complete_turn(&mut chat, at(30));
    let effects = submit(&mut chat, "second", at(40));
    let sent = sends(&effects);
    assert_eq!(sent[0].thread_id, "0000abcd");
    assert!(!sent[0].claim_first);
}

#[test]
fn a_refused_claim_leaves_no_thread_and_hands_the_message_back() {
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    submit(&mut chat, "first", at(10));
    chat.turn(
        wire(json!({"type": "error", "content": "Cannot start a new thread", "code": "api_transport_error"})),
        at(20),
    );
    assert_eq!(chat.turn(ended(Delivery::NotSent), at(20)), vec![]);
    assert!(chat.thread.is_none());
    assert!(chat.busy.is_none());
    assert_eq!(chat.composer.text(), "first");
    // The next try claims again.
    let effects = chat.key(Key::plain(KeyCode::Enter), at(30));
    assert!(sends(&effects)[0].claim_first);
}

#[test]
fn messages_typed_before_the_connection_go_out_in_order_one_turn_at_a_time() {
    let mut chat = chat();
    assert_eq!(sends(&submit(&mut chat, "one", at(1))).len(), 0);
    chat.waiting("The backend is not there.", false);
    assert_eq!(sends(&submit(&mut chat, "two", at(2))).len(), 0);
    assert_eq!(chat.steering.count(), 2);
    assert_eq!(
        user_messages(&chat),
        Vec::<String>::new(),
        "not echoed until sent"
    );

    let effects = chat.connected(connection(Some(opened(""))), at(100));
    assert_eq!(
        sends(&effects)
            .iter()
            .map(|r| r.message.as_str())
            .collect::<Vec<_>>(),
        ["one"]
    );
    assert_eq!(chat.steering.count(), 1);

    let effects = complete_turn(&mut chat, at(200));
    assert_eq!(
        sends(&effects)
            .iter()
            .map(|r| r.message.as_str())
            .collect::<Vec<_>>(),
        ["two"]
    );
    assert_eq!(user_messages(&chat), ["one", "two"]);
    assert_eq!(sends(&complete_turn(&mut chat, at(300))).len(), 0);
    assert!(chat.steering.count() == 0);
}

#[test]
fn a_message_submitted_during_a_turn_waits_and_follows_it() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    assert_eq!(sends(&submit(&mut chat, "two", at(20))).len(), 0);
    // A third keeps its place behind the second.
    assert_eq!(sends(&submit(&mut chat, "three", at(25))).len(), 0);
    assert_eq!(queued(&chat), ["two", "three"]);
    let effects = complete_turn(&mut chat, at(30));
    assert_eq!(sends(&effects)[0].message, "two");
    assert_eq!(queued(&chat), ["three"]);
}

#[test]
fn a_message_never_jumps_ahead_of_ones_already_waiting() {
    let mut chat = chat();
    submit(&mut chat, "one", at(1));
    // Connected, but nothing has been sent yet when this arrives: what
    // waited goes first, and this one waits behind it.
    chat.phase = Phase::Ready;
    let effects = submit(&mut chat, "two", at(2));
    let sent: Vec<&str> = sends(&effects).iter().map(|r| r.message.as_str()).collect();
    assert_eq!(sent, ["one"]);
    assert_eq!(queued(&chat), ["two"]);
}

// ----- stopping --------------------------------------------------------------

#[test]
fn ctrl_c_during_a_turn_asks_to_stop_once() {
    let mut chat = ready();
    submit(&mut chat, "long task", at(10));
    chat.turn(reply("working"), at(20));
    let effects = chat.key(Key::ctrl('c'), at(30));
    assert_eq!(stop_threads(&effects), [THREAD]);
    assert_eq!(effects.len(), 1, "{effects:?}");
    assert_eq!(notice_text(&chat, at(31)), "Stopping...");
    // While that request is in flight, more presses send nothing.
    assert_eq!(chat.key(Key::ctrl('c'), at(40)), vec![]);
    assert_eq!(chat.key(Key::ctrl('c'), at(50)), vec![]);
    // Still showing after the usual notice time: the answer has not come.
    assert_eq!(notice_text(&chat, at(30_000)), "Stopping...");

    answer_stop(
        &mut chat,
        Ok(StopOutcome {
            status: StopStatus::Stopping,
            ..StopOutcome::default()
        }),
        at(60),
    );
    assert_eq!(notice_text(&chat, at(61)), "Stop requested.");
    // The turn still runs: a new press asks again.
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(70))), 1);
}

#[test]
fn escape_stops_a_turn_after_its_wait_and_a_split_arrow_key_stops_nothing() {
    let mut chat = ready();
    submit(&mut chat, "long task", at(10));
    assert_eq!(chat.key(Key::plain(KeyCode::Escape), at(100)), vec![]);
    assert_eq!(chat.deadline(at(100)), Some(at(150)).min(Some(at(200))));
    assert_eq!(chat.tick(at(149)), vec![]);
    assert_eq!(stops(&chat.tick(at(150))), 1);

    // Up, arriving as Escape and then the rest.
    let mut chat = ready();
    submit(&mut chat, "long task", at(10));
    assert_eq!(chat.key(Key::plain(KeyCode::Escape), at(100)), vec![]);
    assert_eq!(chat.key(Key::char('['), at(110)), vec![]);
    assert_eq!(chat.key(Key::char('A'), at(111)), vec![]);
    assert_eq!(chat.tick(at(500)), vec![]);
    assert_eq!(chat.composer.text(), "", "and nothing was typed");
}

#[test]
fn alt_enter_that_arrives_in_two_pieces_is_a_new_line_not_a_submit() {
    let mut chat = ready();
    for character in "first line".chars() {
        chat.key(Key::char(character), at(0));
    }
    assert_eq!(chat.key(Key::plain(KeyCode::Escape), at(100)), vec![]);
    assert_eq!(chat.key(Key::plain(KeyCode::Enter), at(110)), vec![]);
    assert_eq!(chat.composer.text(), "first line\n");
    assert!(chat.busy.is_none(), "nothing was sent");
}

#[test]
fn escape_and_ctrl_c_stop_nothing_when_no_turn_runs() {
    let mut chat = ready();
    chat.key(Key::plain(KeyCode::Escape), at(0));
    assert_eq!(chat.tick(at(100)), vec![]);
    for character in "draft".chars() {
        chat.key(Key::char(character), at(200));
    }
    assert_eq!(chat.key(Key::ctrl('c'), at(210)), vec![]);
    assert_eq!(chat.composer.text(), "", "Ctrl+C cleared the draft");
    assert_eq!(
        chat.key(Key::ctrl('c'), at(220)),
        vec![],
        "and never leaves"
    );
}

#[test]
fn a_stop_hands_waiting_messages_back_and_sends_none() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    submit(&mut chat, "two", at(20));
    submit(&mut chat, "three", at(21));
    for character in "draft".chars() {
        chat.key(Key::char(character), at(22));
    }
    chat.key(Key::ctrl('c'), at(30));
    let answer = StopOutcome {
        status: StopStatus::Stopping,
        restored_prompts: vec![RestoredPrompt {
            text: "from the server".to_owned(),
            ..RestoredPrompt::default()
        }],
        ..StopOutcome::default()
    };
    assert_eq!(answer_stop(&mut chat, Ok(answer), at(40)), vec![]);
    assert!(chat.steering.count() == 0);
    assert_eq!(
        chat.composer.text(),
        "draft\n---\nfrom the server\n---\ntwo\n---\nthree"
    );
    assert_eq!(
        notice_text(&chat, at(41)),
        "Stop requested; 3 queued messages returned to the composer."
    );
    // The turn ends as stopped: nothing goes out by itself.
    chat.turn(cancelled(), at(50));
    chat.turn(done(), at(51));
    assert_eq!(chat.turn(ended(Delivery::Answered), at(52)), vec![]);
    assert_eq!(user_messages(&chat), ["one"]);
}

#[test]
fn a_turn_that_completes_while_the_stop_is_in_flight_sends_nothing_after_it() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    submit(&mut chat, "two", at(20));
    chat.key(Key::ctrl('c'), at(30));
    // The turn finished by itself before the stop took effect.
    assert_eq!(complete_turn(&mut chat, at(40)), vec![]);
    let idle = StopOutcome {
        status: StopStatus::Idle,
        ..StopOutcome::default()
    };
    assert_eq!(answer_stop(&mut chat, Ok(idle), at(50)), vec![]);
    assert_eq!(chat.composer.text(), "two");
    assert_eq!(
        notice_text(&chat, at(51)),
        "Nothing is running on this thread; 1 queued message returned to the composer."
    );
}

#[test]
fn a_message_submitted_while_a_stop_is_still_being_asked_waits_for_its_answer() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(20))), 1);
    // The turn ends by itself before the stop's answer comes.
    complete_turn(&mut chat, at(30));
    let effects = submit(&mut chat, "two", at(40));
    assert_eq!(sends(&effects).len(), 0, "the stop on its way could hit it");
    assert_eq!(queued(&chat), ["two"]);
    // The answer hands it back, as it does every waiting message.
    let idle = StopOutcome {
        status: StopStatus::Idle,
        ..StopOutcome::default()
    };
    assert_eq!(answer_stop(&mut chat, Ok(idle), at(50)), vec![]);
    assert_eq!(chat.composer.text(), "two");
    assert!(chat.steering.count() == 0);
}

#[test]
fn a_stop_that_could_not_be_asked_says_so() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    chat.key(Key::ctrl('c'), at(20));
    answer_stop(&mut chat, Err("connection refused".to_owned()), at(30));
    let notice = chat.notice(at(31)).expect("a notice");
    assert_eq!(notice.text, "Could not reach the backend to stop the turn.");
    assert_eq!(notice.level, NoticeLevel::Warning);
    // Pressing again tries again.
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(40))), 1);
}

// ----- how turns end ---------------------------------------------------------

#[test]
fn a_failed_turn_hands_waiting_messages_back() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    submit(&mut chat, "two", at(20));
    chat.turn(
        wire(json!({"type": "error", "content": "provider down", "code": "llm_error"})),
        at(30),
    );
    assert_eq!(chat.turn(ended(Delivery::Answered), at(31)), vec![]);
    assert_eq!(chat.composer.text(), "two");
    assert!(notice_text(&chat, at(32)).contains("1 queued message returned"));
    assert!(chat.busy.is_none());
}

#[test]
fn a_message_the_backend_never_took_returns_to_the_composer_ahead_of_what_waited() {
    let mut chat = ready();
    submit(&mut chat, "unsent", at(10));
    chat.turn(
        wire(json!({"type": "error", "content": "refused", "code": "api_auth_error"})),
        at(20),
    );
    chat.turn(ended(Delivery::NotSent), at(21));
    assert_eq!(chat.composer.text(), "unsent");

    // With a draft in the way and a message waiting behind it, nothing is
    // dropped and the order is kept: the draft, the unsent one, the queue.
    let mut chat = ready();
    submit(&mut chat, "unsent", at(10));
    submit(&mut chat, "queued", at(12));
    for character in "typing".chars() {
        chat.key(Key::char(character), at(15));
    }
    chat.turn(
        wire(json!({"type": "error", "content": "refused", "code": "api_auth_error"})),
        at(20),
    );
    chat.turn(ended(Delivery::NotSent), at(21));
    assert_eq!(chat.composer.text(), "typing\n---\nunsent\n---\nqueued");
    assert_eq!(chat.steering.count(), 0);

    // Taken by the backend and then failed: not handed back.
    let mut chat = ready();
    submit(&mut chat, "taken", at(10));
    chat.turn(
        wire(json!({"type": "error", "content": "lost", "code": "turn_lost"})),
        at(20),
    );
    chat.turn(ended(Delivery::Answered), at(21));
    assert_eq!(chat.composer.text(), "");
}

#[test]
fn a_message_the_backend_may_have_taken_is_not_handed_back() {
    // No answer began, so the server may be running it: Enter must not be
    // one key away from sending it twice.
    let mut chat = ready();
    submit(&mut chat, "maybe sent", at(10));
    chat.turn(
        wire(
            json!({"type": "error", "content": "connection reset", "code": "api_transport_error"}),
        ),
        at(20),
    );
    assert_eq!(chat.turn(ended(Delivery::Unanswered), at(21)), vec![]);
    assert_eq!(chat.composer.text(), "");
    assert!(chat.busy.is_none());
}

#[test]
fn a_turn_stopped_from_elsewhere_hands_waiting_messages_back() {
    // Another client stopped it: this one asked for no stop, so nothing
    // handed the queue back before the turn ended.
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    submit(&mut chat, "two", at(20));
    chat.turn(cancelled(), at(30));
    chat.turn(done(), at(31));
    let effects = chat.turn(ended(Delivery::Answered), at(32));
    assert_eq!(sends(&effects).len(), 0);
    assert_eq!(chat.composer.text(), "two");
    assert_eq!(
        notice_text(&chat, at(33)),
        "1 queued message returned to the composer."
    );
    assert_eq!(user_messages(&chat), ["one"]);
}

#[test]
fn a_turn_the_wire_never_ended_is_ended_here() {
    // An error with no `done` after it: the reply must not stay open, or
    // everything after it would wait behind it on screen.
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    chat.turn(
        wire(json!({"type": "error", "content": "lost", "code": "turn_lost"})),
        at(20),
    );
    assert!(
        chat.session.settled_len() < chat.session.transcript.len(),
        "open until the end"
    );
    chat.turn(ended(Delivery::Answered), at(21));
    assert_eq!(chat.session.settled_len(), chat.session.transcript.len());
    assert_eq!(chat.session.turn.outcome, Outcome::Error);
    assert_eq!(chat.activity(at(22)), Activity::Ready);

    // A stream that was only an acknowledgement.
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    chat.turn(reply("Noted."), at(20));
    chat.turn(ended(Delivery::Answered), at(21));
    assert_eq!(chat.session.settled_len(), chat.session.transcript.len());
    assert_eq!(chat.session.turn.outcome, Outcome::Complete);
}

#[test]
fn a_wire_done_is_not_doubled() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    complete_turn(&mut chat, at(20));
    let summaries = chat
        .session
        .transcript
        .iter()
        .filter(|entry| matches!(entry, Entry::TurnSummary(_)))
        .count();
    assert_eq!(summaries, 1);
    assert_eq!(chat.session.model, "model-x", "the wire's figures stand");
}

#[test]
fn a_turn_the_wire_ended_is_not_ended_again_when_its_driver_finishes() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    // Its turn took the thread, as the wire says first.
    let started = json!({"type": "turn_started", "turn_id": "turn-1", "thread_id": THREAD});
    let started = event::parse(&started.to_string(), Some(THREAD)).expect("an event");
    chat.turn(TurnUpdate::Started(started), at(15));
    chat.turn(reply("ok"), at(20));
    chat.turn(
        wire(
            json!({"type": "done", "thread_id": THREAD, "model": "model-x",
                    "tool_call_count": 3, "seq": 9}),
        ),
        at(30),
    );
    let after_done = chat.session.clone();
    assert_eq!(after_done.turn.tool_call_count, Some(3));
    chat.turn(ended(Delivery::Answered), at(40));
    assert_eq!(
        chat.session, after_done,
        "the wire's ending stands as it was"
    );
}

#[test]
fn a_message_left_queued_behind_another_turn_says_where_its_reply_will_be() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    chat.turn(
        wire(json!({"type": "queued", "message": "busy", "holder": "scheduler"})),
        at(20),
    );
    assert_eq!(
        chat.activity(at(1020)),
        Activity::Working {
            phase: ActivityPhase::Waiting,
            elapsed: at(1010),
            detail: "for scheduler".to_owned(),
        }
    );
    chat.turn(ended(Delivery::Answered), at(30));
    assert!(
        notices(&chat)
            .iter()
            .any(|text| text.contains("queued behind a turn")),
        "{:?}",
        notices(&chat)
    );
    assert!(chat.busy.is_none());
}

#[test]
fn the_first_title_a_turn_reports_names_an_untitled_thread() {
    let mut chat = chat();
    chat.connected(connection(Some(opened(""))), at(0));
    assert_eq!(chat.title, None);
    submit(&mut chat, "one", at(10));
    chat.turn(
        wire(json!({"type": "done", "title": " Planning the trip ", "thread_id": THREAD})),
        at(20),
    );
    assert_eq!(chat.title.as_deref(), Some("Planning the trip"));
    // A thread that has a title keeps it.
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    chat.turn(
        wire(json!({"type": "done", "title": "Another", "thread_id": THREAD})),
        at(20),
    );
    assert_eq!(chat.title, None, "what the server said at opening stands");
    // A turn sent on to another thread reports that thread's title.
    let mut chat = self::chat();
    chat.connected(connection(Some(opened(""))), at(0));
    submit(&mut chat, "one", at(10));
    chat.turn(
        wire(
            json!({"type": "done", "title": "The other thread", "thread_id": THREAD,
                    "dispatched_to": {"thread_id": "other", "title": "The other thread"}}),
        ),
        at(20),
    );
    assert_eq!(chat.title, None);
}

#[test]
fn a_title_this_session_heard_is_not_replaced_by_a_turns_title() {
    let mut chat = chat();
    chat.connected(connection(Some(opened(""))), at(0));
    let renamed = json!({"type": "thread_updated", "thread_id": THREAD, "title": "Renamed"});
    assert_eq!(feed(&mut chat, feed_event(renamed)), Some(vec![]));
    submit(&mut chat, "one", at(10));
    chat.turn(
        wire(json!({"type": "done", "title": "From the turn", "thread_id": THREAD})),
        at(20),
    );
    assert_eq!(chat.title.as_deref(), Some("Renamed"));
}

#[test]
fn a_lost_stream_shows_until_it_is_rejoined() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    chat.turn(
        TurnUpdate::Rejoining {
            cause: "reset".to_owned(),
        },
        at(20),
    );
    assert_eq!(
        notice_text(&chat, at(60_000)),
        "Connection lost, rejoining the turn..."
    );
    chat.turn(TurnUpdate::Rejoined, at(60_001));
    assert_eq!(notice_text(&chat, at(60_002)), "Rejoined the turn.");
    assert_eq!(notice_text(&chat, at(60_001) + NOTICE_TTL), "");

    // Given up on: the sticky notice goes with the turn.
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    chat.turn(
        TurnUpdate::Rejoining {
            cause: "reset".to_owned(),
        },
        at(20),
    );
    chat.turn(ended(Delivery::Answered), at(30));
    assert_eq!(notice_text(&chat, at(31)), "");
}

// ----- the composer's other keys ---------------------------------------------

#[test]
fn leaving_words_and_keys() {
    for word in ["exit", "quit", "q", "EXIT", "/exit", "/quit"] {
        let mut chat = ready();
        assert_eq!(
            acts(submit(&mut chat, word, at(1))),
            vec![Effect::Quit],
            "{word}"
        );
    }
    let mut chat = ready();
    assert_eq!(chat.key(Key::ctrl('d'), at(1)), vec![Effect::Quit]);
    // With a draft, Ctrl+D edits instead.
    let mut chat = ready();
    chat.key(Key::char('x'), at(1));
    assert_eq!(chat.key(Key::ctrl('d'), at(2)), vec![]);
    // A message that merely starts with such a word is a message.
    let mut chat = ready();
    assert_eq!(
        sends(&submit(&mut chat, "quit smoking tips", at(1))).len(),
        1
    );
}

#[test]
fn clear_and_redraw() {
    let mut chat = ready();
    assert_eq!(acts(submit(&mut chat, "clear", at(1))), vec![Effect::Clear]);
    assert_eq!(
        acts(submit(&mut chat, "/redraw", at(2))),
        vec![Effect::Replay]
    );
    assert_eq!(acts(submit(&mut chat, "/cls", at(3))), vec![Effect::Clear]);
    assert_eq!(chat.key(Key::ctrl('l'), at(3)), vec![Effect::Replay]);
    assert_eq!(chat.composer.text(), "");
}

#[test]
fn a_pasted_text_with_line_breaks_is_one_draft_and_nothing_is_sent() {
    let mut chat = ready();
    let effects = chat.key(Key::Paste("line one\nline two\n".to_owned()), at(1));
    assert_eq!(effects, vec![]);
    assert_eq!(chat.composer.text(), "line one\nline two\n");
    assert!(chat.busy.is_none());
}

#[test]
fn the_clients_own_commands() {
    // With no thread there is nothing to ask the backend about.
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    assert_eq!(acts(submit(&mut chat, "/stop", at(1))), vec![]);
    assert_eq!(notice_text(&chat, at(2)), "Nothing is running.");

    let mut chat = ready();
    submit(&mut chat, "work", at(10));
    assert_eq!(stops(&submit(&mut chat, "/stop", at(20))), 1);
    // `/stop` is never forwarded, whatever follows the word.
    let mut chat = ready();
    submit(&mut chat, "work", at(10));
    assert_eq!(stops(&submit(&mut chat, "/STOP now please", at(20))), 1);

    let mut chat = ready();
    assert!(!chat.options.verbose);
    // Bare, it says how things stand and changes nothing. The answer is in
    // the transcript, under the command, as its tag `shows` says.
    let said = |chat: &Chat| match chat.session.transcript.last() {
        Some(Entry::Command(exchange)) => (exchange.line.clone(), exchange.output.clone()),
        other => panic!("no answer: {other:?}"),
    };
    let answered = |line: &str, output: &str| (line.to_owned(), output.to_owned());
    const ON: &str = "Verbose is on: thinking is shown in full.";
    const OFF: &str = "Verbose is off: thinking is shown as a preview line.";
    submit(&mut chat, "/verbose", at(1));
    assert!(!chat.options.verbose);
    assert_eq!(said(&chat), answered("/verbose", OFF));
    assert_eq!(notice_text(&chat, at(1)), "", "said once");
    submit(&mut chat, "/verbose on", at(2));
    assert!(chat.options.verbose);
    assert_eq!(said(&chat), answered("/verbose on", ON));
    submit(&mut chat, "/verbose status", at(3));
    assert!(chat.options.verbose);
    assert_eq!(said(&chat), answered("/verbose status", ON));
    submit(&mut chat, "/verbose off", at(4));
    assert!(!chat.options.verbose);
    submit(&mut chat, "/verbose on", at(5));
    submit(&mut chat, "/verbose loud", at(6));
    assert!(chat.options.verbose, "unchanged");
    assert_eq!(notice_text(&chat, at(7)), "Usage: /verbose [on|off|status]");
    assert_eq!(chat.composer.text(), "/verbose loud", "kept for correcting");

    // The bare word is the keys; `/help` is the server's (its own tests).
    let mut chat = ready();
    submit(&mut chat, "help", at(2));
    let (line, keys) = said(&chat);
    assert_eq!(line, "help");
    for row in [
        "| Enter | Sends the message |",
        "| @path | Attaches a file, after your text; Tab completes the path |",
        "| Down | At the end of the draft, takes queued messages back |",
        "| Ctrl+D | Leaves, on an empty draft |",
    ] {
        assert!(keys.contains(row), "{row} in {keys}");
    }
    assert_eq!(acts(submit(&mut chat, "/q", at(4))), vec![Effect::Quit]);
}

#[test]
fn stop_at_rest_asks_the_backend_about_the_open_thread() {
    // A scheduled task or another device's turn may hold the thread: this
    // build does not draw it, but it can be stopped.
    let mut chat = ready();
    let effects = acts(submit(&mut chat, "/stop", at(1)));
    assert_eq!(stop_threads(&effects), [THREAD]);
    assert_eq!(effects.len(), 1, "{effects:?}");
    assert_eq!(notice_text(&chat, at(2)), "Stopping...");
    // Asked once while the answer is out.
    assert_eq!(acts(submit(&mut chat, "/stop", at(3))), vec![]);
    let stopping = StopOutcome {
        status: StopStatus::Stopping,
        ..StopOutcome::default()
    };
    assert_eq!(answer_stop(&mut chat, Ok(stopping), at(10)), vec![]);
    assert_eq!(notice_text(&chat, at(11)), "Stop requested.");

    assert_eq!(stops(&submit(&mut chat, "/stop", at(20))), 1);
    let idle = StopOutcome {
        status: StopStatus::Idle,
        ..StopOutcome::default()
    };
    answer_stop(&mut chat, Ok(idle), at(30));
    assert_eq!(
        notice_text(&chat, at(31)),
        "Nothing is running on this thread."
    );
    // The keys still only clear the draft at rest.
    assert_eq!(chat.key(Key::ctrl('c'), at(40)), vec![]);
    assert_eq!(chat.steering.stop_out(), None);
}

#[test]
fn a_message_queued_during_a_turn_is_listed_until_it_goes() {
    // Nothing on screen holds the thread yet (no `turn_started`): what is
    // typed waits here, in the panel, and Down can take it back.
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    submit(&mut chat, "two", at(20));
    submit(&mut chat, "three", at(30));
    assert_eq!(queued(&chat), ["two", "three"]);
    complete_turn(&mut chat, at(40));
    assert_eq!(queued(&chat), ["three"]);
    complete_turn(&mut chat, at(50));
    assert_eq!(queued(&chat), Vec::<String>::new());
}

#[test]
fn an_error_on_the_feed_about_no_thread_is_said_once() {
    let mut chat = ready();
    let error = json!({"type": "error", "content": "Feed overloaded\nmore detail"});
    assert_eq!(feed(&mut chat, feed_event(error.clone())), Some(vec![]));
    assert_eq!(notices(&chat), ["Live updates: Feed overloaded"]);
    // The same line again changes nothing.
    assert_eq!(feed(&mut chat, feed_event(error)), None);
    assert_eq!(notices(&chat).len(), 1);
    // Another thread's error is that thread's.
    let other = json!({"type": "error", "content": "elsewhere", "thread_id": "other"});
    assert_eq!(feed(&mut chat, feed_event(other)), None);
}

#[test]
fn messages_and_commands_are_remembered_unless_they_may_carry_a_secret() {
    let mut chat = ready();
    let effects = submit(&mut chat, "remember me", at(1));
    assert!(
        effects.contains(&Effect::Remember("remember me".to_owned())),
        "{effects:?}"
    );
    complete_turn(&mut chat, at(2));
    // The same message again is not written twice in a row.
    let effects = submit(&mut chat, "remember me", at(3));
    assert!(
        !effects
            .iter()
            .any(|effect| matches!(effect, Effect::Remember(_)))
    );
    complete_turn(&mut chat, at(4));

    for line in ["/verbose", "/exit", "clear", "/stop", "/model"] {
        let mut chat = ready();
        let effects = submit(&mut chat, line, at(1));
        assert!(
            effects.contains(&Effect::Remember(line.to_owned())),
            "{line}: {effects:?}"
        );
        chat.key(Key::plain(KeyCode::Up), at(2));
        assert_eq!(chat.composer.text(), line, "Up recalls it");
    }
    // With no catalog, any command word with words after it may be one
    // that takes a secret.
    for line in [
        "/auth set KEY TYPED-SECRET-VALUE",
        "/nosuch TYPED-SECRET-VALUE",
    ] {
        let mut chat = ready();
        let effects = submit(&mut chat, line, at(1));
        assert!(
            !effects
                .iter()
                .any(|effect| matches!(effect, Effect::Remember(_))),
            "{line}: {effects:?}"
        );
        chat.key(Key::plain(KeyCode::Up), at(2));
        assert_eq!(chat.composer.text(), "", "{line}: Up has nothing to recall");
    }
}

#[test]
fn down_on_an_empty_draft_takes_waiting_messages_back_without_stopping() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    submit(&mut chat, "two", at(20));
    submit(&mut chat, "three", at(21));
    let effects = chat.key(Key::plain(KeyCode::Down), at(30));
    assert_eq!(effects, vec![]);
    assert_eq!(chat.composer.text(), "two\n---\nthree");
    assert!(chat.steering.count() == 0);
    assert!(chat.busy.is_some(), "the turn goes on");
    // Nothing follows the turn now.
    assert_eq!(complete_turn(&mut chat, at(40)), vec![]);
}

#[test]
fn the_editor_key_asks_for_the_editor_and_its_text_becomes_the_draft() {
    let mut chat = ready();
    for character in "draft".chars() {
        chat.key(Key::char(character), at(1));
    }
    assert_eq!(chat.key(Key::ctrl('x'), at(2)), vec![]);
    assert_eq!(
        chat.key(Key::ctrl('e'), at(3)),
        vec![Effect::OpenEditor("draft".to_owned())]
    );
    chat.edited(Ok("a longer draft\nwith two lines\n".to_owned()), at(4));
    assert_eq!(chat.composer.text(), "a longer draft\nwith two lines");
    // A failed editor leaves the draft and says why.
    chat.edited(
        Err("Draft unchanged: `vi` ended with exit status 1.".to_owned()),
        at(5),
    );
    assert_eq!(chat.composer.text(), "a longer draft\nwith two lines");
    assert_eq!(
        notice_text(&chat, at(6)),
        "Draft unchanged: `vi` ended with exit status 1."
    );
}

#[test]
fn an_editor_that_ends_its_file_with_crlf_leaves_no_carriage_return() {
    let mut chat = ready();
    chat.edited(Ok("draft from notepad\r\n".to_owned()), at(1));
    assert_eq!(chat.composer.text(), "draft from notepad");
}

#[test]
fn a_key_that_comes_after_a_held_escapes_wait_releases_the_escape_first() {
    // Nothing woke the loop at the end of the wait: the next key is the
    // first news, and the Escape before it still counts, alone.
    let mut chat = ready();
    submit(&mut chat, "long task", at(10));
    assert_eq!(chat.key(Key::plain(KeyCode::Escape), at(100)), vec![]);
    let effects = chat.key(Key::char('x'), at(200));
    assert_eq!(stops(&effects), 1, "the Escape stopped the turn");
    assert_eq!(chat.composer.text(), "x", "and the key was typed as itself");
}

#[test]
fn a_verbose_choice_with_more_words_after_it_is_a_usage_error() {
    let mut chat = ready();
    submit(&mut chat, "/verbose on please", at(1));
    assert!(!chat.options.verbose, "unchanged");
    assert_eq!(notice_text(&chat, at(2)), "Usage: /verbose [on|off|status]");
    assert_eq!(
        chat.composer.text(),
        "/verbose on please",
        "kept for correcting"
    );
}

#[test]
fn a_leaving_command_with_words_after_it_does_not_leave() {
    for line in ["/exit now", "/quit please", "/q x"] {
        let mut chat = ready();
        let effects = submit(&mut chat, line, at(1));
        assert!(!effects.contains(&Effect::Quit), "{line}: {effects:?}");
        assert_eq!(chat.composer.text(), line, "kept in the composer");
    }
}

// ----- the feed --------------------------------------------------------------

fn feed_event(payload: serde_json::Value) -> FeedItem {
    FeedItem::Event(FeedEvent::read(&payload.to_string()).expect("an event"))
}

/// The feed's `item`, at the session's start.
fn feed(chat: &mut Chat, item: FeedItem) -> Option<Vec<Effect>> {
    chat.feed(item, at(0))
}

#[test]
fn a_new_title_for_the_open_thread_is_shown_and_other_threads_are_ignored() {
    let mut chat = ready();
    let renamed = json!({"type": "thread_updated", "thread_id": THREAD, "title": "Renamed"});
    assert_eq!(feed(&mut chat, feed_event(renamed.clone())), Some(vec![]));
    assert_eq!(chat.title.as_deref(), Some("Renamed"));
    // The same again changes nothing.
    assert_eq!(feed(&mut chat, feed_event(renamed)), None);
    let elsewhere = json!({"type": "thread_updated", "thread_id": "other", "title": "Not mine"});
    assert_eq!(feed(&mut chat, feed_event(elsewhere)), None);
    assert_eq!(chat.title.as_deref(), Some("Renamed"));
    let untitled = json!({"type": "thread_updated", "thread_id": THREAD, "title": ""});
    assert_eq!(feed(&mut chat, feed_event(untitled)), None);
}

#[test]
fn copies_made_for_queued_prompts_change_nothing() {
    let mut chat = ready();
    let before = chat.session.clone();
    let copy = json!({"type": "thread_updated", "thread_id": THREAD, "title": "X", "fanout": true});
    assert_eq!(feed(&mut chat, feed_event(copy)), None);
    assert_eq!(chat.title, None);
    let output = json!({"type": "response", "content": "its words", "thread_id": THREAD,
        "task_id": "task-1", "fanout": true});
    assert_eq!(feed(&mut chat, feed_event(output)), None);
    assert_eq!(chat.session, before);
}

#[test]
fn an_agents_status_bar_command_is_handed_to_the_loop_whatever_thread_is_open() {
    let mut chat = self::chat();
    chat.connected(connection(None), at(0));
    let set = json!({
        "type": "cli_config", "command_id": "cmd-1", "command_type": "statusbar_set",
        "args": {"bar": "top", "segments": ["model", "thread"]},
    });
    let effects = feed(&mut chat, feed_event(set)).expect("something to do");
    let [
        Effect::CliConfig {
            command_id,
            command_type,
            args,
        },
    ] = &effects[..]
    else {
        panic!("not a command: {effects:?}");
    };
    assert_eq!(
        (command_id.as_str(), command_type.as_str()),
        ("cmd-1", "statusbar_set")
    );
    assert_eq!(args["bar"], json!("top"));
    assert_eq!(
        chat.layout,
        StatusBarLayout::default(),
        "nothing applied before it is saved"
    );

    // Without an id there is nothing to answer.
    let nameless = json!({"type": "cli_config", "command_type": "statusbar_get"});
    assert_eq!(feed(&mut chat, feed_event(nameless)), None);
}

#[test]
fn a_status_bar_command_without_a_type_is_still_answered() {
    // The agent's tool waits for an answer: one it cannot use is better
    // than none.
    let mut chat = ready();
    let untyped = json!({"type": "cli_config", "command_id": "cmd-9"});
    let effects = feed(&mut chat, feed_event(untyped)).expect("something to do");
    let [
        Effect::CliConfig {
            command_id,
            command_type,
            args,
        },
    ] = &effects[..]
    else {
        panic!("not a command: {effects:?}");
    };
    assert_eq!(command_id, "cmd-9");
    let (body, change) = nym_render::status::cli_config_command(command_type, args, &chat.layout);
    assert_eq!(body["ok"], json!(false), "{body}");
    assert!(body.to_string().contains("(missing)"), "{body}");
    assert!(change.is_none());
}

#[test]
fn with_no_thread_open_feed_events_about_no_thread_are_not_this_sessions() {
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    let renamed = json!({"type": "thread_updated", "title": "Not mine"});
    assert_eq!(feed(&mut chat, feed_event(renamed)), None);
    assert_eq!(chat.title, None);
    let asked = json!({"type": "hook_approval", "record_id": "rec-1", "tool_name": "t"});
    assert_eq!(feed(&mut chat, feed_event(asked)), None);
    assert_eq!(notices(&chat), Vec::<String>::new());
}

#[test]
fn an_approval_answered_elsewhere_says_how_it_ended() {
    for (outcome, line) in [
        ("denied", "Denied bash_execute (desktop)."),
        ("timeout", "Approval timed out; bash_execute was denied."),
        ("aborted", "Turn cancelled; bash_execute was denied."),
    ] {
        let mut chat = ready();
        let answered = json!({
            "type": "hook_approval_resolved", "thread_id": THREAD, "record_id": "rec-7",
            "tool_name": "bash_execute", "outcome": outcome, "resolved_by": "desktop",
        });
        assert_eq!(
            feed(&mut chat, feed_event(answered)),
            Some(vec![]),
            "{outcome}"
        );
        assert_eq!(notices(&chat), [line], "{outcome}");
    }
}

#[test]
fn a_saved_layout_change_is_applied_and_announced() {
    let mut chat = ready();
    let args = json!({"bar": "turn", "segments": ["turn_time"]});
    let (body, change) = nym_render::status::cli_config_command(
        "statusbar_set",
        args.as_object().expect("an object"),
        &chat.layout,
    );
    assert_eq!(body["ok"], json!(true), "{body}");
    let change = change.expect("a change");
    chat.layout_changed(change.clone(), at(5));
    assert_eq!(chat.layout, change.layout);
    assert_eq!(
        chat.options.turn_layout, change.layout.turn,
        "the turn line follows"
    );
    assert!(chat.options.turn_layout.is_some());
    assert_eq!(notice_text(&chat, at(6)), change.notice);
}

#[test]
fn the_feeds_state_is_the_connection_shown() {
    let mut chat = ready();
    assert_eq!(
        chat.connection(),
        LinkState::Ok {
            latency_ms: Some(12)
        }
    );
    // Its first connection: the thread's status was read before it
    // listened, so one lookup, and the prompts.
    let first = feed(&mut chat, FeedItem::Up).expect("a lookup");
    let [
        Effect::Watch(WatchEffect::Look { ticket, after, .. }),
        Effect::Watch(WatchEffect::FetchPrompts),
    ] = &first[..]
    else {
        panic!("{first:?}");
    };
    assert!(after.is_zero());
    let ticket = *ticket;
    chat.heard(
        Heard::Looked {
            ticket,
            status: Some(nym_core::watch::Status::default()),
        },
        at(1),
    );
    assert_eq!(feed(&mut chat, FeedItem::Up), None, "already up");
    assert_eq!(feed(&mut chat, FeedItem::Down(None)), Some(vec![]));
    assert_eq!(chat.connection(), LinkState::Disconnected);
    assert_eq!(feed(&mut chat, FeedItem::Down(None)), None);
    // Back with nothing on screen: one lookup (W13), and the prompts.
    let back = feed(&mut chat, FeedItem::Up).expect("a change");
    assert!(
        matches!(
            &back[..],
            [
                Effect::Watch(WatchEffect::Look { after, .. }),
                Effect::Watch(WatchEffect::FetchPrompts)
            ] if after.is_zero()
        ),
        "{back:?}"
    );
    assert_eq!(
        chat.connection(),
        LinkState::Ok {
            latency_ms: Some(12)
        }
    );
}

// ----- the bar and time ------------------------------------------------------

#[test]
fn the_launch_says_where_it_stands() {
    let mut chat = chat();
    assert_eq!(
        notice_text(&chat, at(0)),
        "Connecting to http://backend.test..."
    );
    assert_eq!(chat.connection(), LinkState::Unknown);
    // Typed while the backend is awaited: it waits for the connection.
    submit(&mut chat, "early", at(0));
    assert_eq!(chat.steering.count(), 1);
    assert!(chat.waiting("Nothing answers at http://backend.test.", false));
    // The loader repeats itself at every retry: that is not news.
    assert!(!chat.waiting("Nothing answers at http://backend.test.", false));
    assert_eq!(notice_text(&chat, at(1)), "Waiting for the backend");
    assert_eq!(chat.connection(), LinkState::Disconnected);
    assert_eq!(
        chat.take_notes(),
        [said(
            "Nothing answers at http://backend.test. Trying again; you can type meanwhile."
        )],
        "said once"
    );
    assert_eq!(chat.take_notes(), []);
    assert!(chat.stuck("The token was refused.", false, at(0)).is_some());
    assert!(!chat.stuck("The token was refused.", false, at(0)).is_some());
    assert_eq!(chat.take_notes(), [said("The token was refused.")]);
    assert_eq!(chat.notes().len(), 2, "a replay prints them all again");
    // Nothing can be sent in this session: what waited is handed back, and
    // a message submitted now stays in the composer and is promised nothing.
    assert_eq!(chat.composer.text(), "early");
    assert_eq!(chat.steering.count(), 0);
    assert_eq!(submit(&mut chat, "", at(2)), vec![]);
    assert_eq!(chat.composer.text(), "early");
    assert_eq!(chat.steering.count(), 0);
    assert_eq!(
        notice_text(&chat, at(3)),
        "Not connected. Run /login or /reconnect."
    );
}

#[test]
fn help_before_the_connection_is_a_launch_note_and_leaves_the_transcript_alone() {
    // The transcript is replaced by the thread's history at the connection;
    // an entry printed from it before then would hide one of the history's.
    let mut chat = chat();
    submit(&mut chat, "help", at(0));
    assert!(chat.session.transcript.is_empty());
    let notes = chat.take_notes();
    assert_eq!(notes.len(), 1);
    assert!(notes[0].text().contains("Ctrl+D"), "{notes:?}");
    // Once connected it is a line of the transcript like any other.
    let mut chat = ready();
    submit(&mut chat, "help", at(0));
    assert_eq!(chat.session.transcript.len(), 1);
    assert_eq!(chat.take_notes(), []);
}

#[test]
fn notes_forgotten_by_clear_are_not_printed_again_and_later_ones_are() {
    let mut chat = chat();
    assert!(chat.stuck("The token was refused.", false, at(0)).is_some());
    assert_eq!(chat.take_notes(), [said("The token was refused.")]);
    chat.forget_notes();
    assert!(chat.notes().is_empty(), "a replay prints none of them");
    assert_eq!(chat.take_notes(), []);
    assert!(chat.stuck("The backend went away.", false, at(0)).is_some());
    assert_eq!(chat.take_notes(), [said("The backend went away.")]);
}

#[test]
fn a_turn_waiting_for_a_lock_nobody_is_named_for_says_only_that_it_waits() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    chat.turn(
        wire(json!({"type": "queued", "message": "busy", "holder": ""})),
        at(20),
    );
    assert_eq!(
        chat.activity(at(1010)),
        Activity::Working {
            phase: ActivityPhase::Waiting,
            elapsed: at(1000),
            detail: "for another turn".to_owned(),
        }
    );
}

#[test]
fn a_compaction_shows_as_compacting_until_it_is_over() {
    let mut chat = ready();
    submit(&mut chat, "one", at(0));
    let phase = |chat: &Chat, now: u64| match chat.activity(at(now)) {
        Activity::Working { phase, .. } => phase,
        other => panic!("not working: {other:?}"),
    };
    chat.turn(
        wire(json!({"type": "compacting", "message": "Compacting the context"})),
        at(100),
    );
    assert_eq!(phase(&chat, 200), ActivityPhase::Compacting);
    chat.turn(
        wire(
            json!({"type": "compacted", "summary": "shorter", "messages_removed": 4,
                    "auto_resumed": true}),
        ),
        at(300),
    );
    assert_ne!(phase(&chat, 400), ActivityPhase::Compacting);
}

#[test]
fn the_activity_changes_phase_the_moment_a_quiet_time_is_up() {
    let mut chat = ready();
    submit(&mut chat, "one", at(1000));
    let phase = |chat: &Chat, now: u64| match chat.activity(at(now)) {
        Activity::Working { phase, .. } => phase,
        other => panic!("not working: {other:?}"),
    };
    // Waiting for output on a call that does not reason.
    assert_eq!(phase(&chat, 1999), ActivityPhase::Processing);
    assert_eq!(phase(&chat, 2000), ActivityPhase::Formulating);
    // Text that has stopped coming.
    chat.turn(reply("text"), at(3000));
    assert_eq!(phase(&chat, 4499), ActivityPhase::Typing);
    assert_eq!(phase(&chat, 4500), ActivityPhase::Finalizing);
}

#[test]
fn a_turn_whose_reply_is_over_reads_as_busy_until_it_ends() {
    let mut chat = ready();
    submit(&mut chat, "one", at(0));
    chat.turn(reply("all said"), at(10));
    chat.turn(done(), at(20));
    // Its driver has not reported the end yet: no typing, no finishing up.
    assert_eq!(chat.activity(at(5000)), Activity::Busy);
    chat.turn(ended(Delivery::Answered), at(5001));
    assert_eq!(chat.activity(at(5002)), Activity::Ready);
}

#[test]
fn the_activity_follows_the_reply() {
    let mut chat = ready();
    assert_eq!(chat.activity(at(0)), Activity::Ready);
    submit(&mut chat, "one", at(1000));
    let phase = |chat: &Chat, now: u64| match chat.activity(at(now)) {
        Activity::Working { phase, elapsed, .. } => (phase, elapsed),
        other => panic!("not working: {other:?}"),
    };
    assert_eq!(phase(&chat, 1500), (ActivityPhase::Processing, at(500)));
    // Quiet for a second on a call that does not reason: composing a tool call.
    assert_eq!(phase(&chat, 2100).0, ActivityPhase::Formulating);
    chat.turn(wire(json!({"type": "thinking", "content": "hm"})), at(2200));
    assert_eq!(phase(&chat, 2300), (ActivityPhase::Thinking, at(1300)));
    chat.turn(reply("text"), at(3000));
    assert_eq!(phase(&chat, 3100).0, ActivityPhase::Typing);
    assert_eq!(phase(&chat, 4600).0, ActivityPhase::Finalizing);
    chat.turn(done(), at(5000));
    chat.turn(ended(Delivery::Answered), at(5001));
    assert_eq!(chat.activity(at(5002)), Activity::Ready);
}

#[test]
fn a_reasoning_call_that_is_quiet_is_still_processing() {
    let mut chat = ready();
    submit(&mut chat, "one", at(0));
    chat.turn(
        wire(json!({"type": "llm_call_started", "reasoning": true, "model": "m"})),
        at(10),
    );
    assert!(matches!(
        chat.activity(at(5000)),
        Activity::Working {
            phase: ActivityPhase::Processing,
            ..
        }
    ));
}

#[test]
fn thinking_with_no_text_yet_reads_thinking_until_something_arrives() {
    let mut chat = ready();
    submit(&mut chat, "one", at(0));
    let phase = |chat: &Chat, now: u64| match chat.activity(at(now)) {
        Activity::Working { phase, .. } => phase,
        other => panic!("not working: {other:?}"),
    };
    chat.turn(
        wire(json!({"type": "llm_call_started", "reasoning": true, "model": "m"})),
        at(10),
    );
    chat.turn(wire(json!({"type": "thinking", "content": ""})), at(1000));
    assert_eq!(phase(&chat, 1001), ActivityPhase::Thinking);
    assert_eq!(phase(&chat, 61_000), ActivityPhase::Thinking);
    chat.turn(wire(json!({"type": "tool_call_delta"})), at(61_001));
    assert_eq!(phase(&chat, 61_002), ActivityPhase::Formulating);
}

#[test]
fn a_session_at_rest_wakes_only_to_read_the_bar_again() {
    let mut chat = ready();
    let poll = Some(at(0) + POLL_EVERY);
    assert_eq!(chat.deadline(at(0)), poll);
    assert!(!chat.animates());
    // A notice counts down, then nothing again.
    submit(&mut chat, "/verbose loud", at(100));
    assert_eq!(chat.deadline(at(100)), Some(at(100) + NOTICE_TTL));
    assert_eq!(chat.deadline(at(100) + NOTICE_TTL), poll);
    assert_eq!(chat.tick(at(100) + NOTICE_TTL), vec![]);
    assert_eq!(chat.notice(at(100) + NOTICE_TTL), None);
    chat.composer.load("");

    // A running turn animates; with animation off it ticks once a second.
    submit(&mut chat, "work", at(10_000));
    assert_eq!(chat.deadline(at(10_000)), Some(at(10_100)));
    assert!(chat.animates());
    let mut still = Chat::new(
        "",
        History::default(),
        crate::look::Appearance::default(),
        false,
        fresh_id,
    );
    still.connected(connection(Some(opened(""))), at(0));
    submit(&mut still, "work", at(10_000));
    assert_eq!(still.deadline(at(10_000)), Some(at(11_000)));
    assert!(!still.animates());
}

#[test]
fn an_oversized_event_is_reported() {
    let mut chat = ready();
    submit(&mut chat, "one", at(0));
    chat.turn(TurnUpdate::Oversized, at(1));
    assert!(notice_text(&chat, at(2)).contains("too large to read"));
}

#[test]
fn a_stop_answered_stopping_ends_the_wait_for_the_turn_to_show_itself() {
    let mut chat = ready();
    submit(&mut chat, "one", at(10));
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(20))), 1);
    // The first stop found nothing: the turn had not begun.
    let idle = StopOutcome {
        status: StopStatus::Idle,
        ..StopOutcome::default()
    };
    answer_stop(&mut chat, Ok(idle), at(30));
    // A second press reaches the turn.
    assert_eq!(stops(&chat.key(Key::ctrl('c'), at(35))), 1);
    let stopping = StopOutcome {
        status: StopStatus::Stopping,
        ..StopOutcome::default()
    };
    answer_stop(&mut chat, Ok(stopping), at(38));
    assert_eq!(
        stops(&chat.turn(reply("started"), at(40))),
        0,
        "the backend is stopping it already"
    );
}

mod attach;
mod bar;
mod commands;
mod crossings;
mod forms;
mod link_and_files;
mod look_and_inspect;
mod notices;
mod offline;
mod panel;
mod pastes;
mod prompts;
mod refused;
mod rewind;
mod steering;
mod watching;
