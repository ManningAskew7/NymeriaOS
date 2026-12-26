//! What the status bar says of the turn on screen: the words after its
//! activity, and the error notice of a failed stream.

use super::watching::watching;
use super::*;

/// The activity's phase and the words after its time.
fn doing(chat: &Chat, now: Duration) -> (ActivityPhase, String) {
    match chat.activity(now) {
        Activity::Working { phase, detail, .. } => (phase, detail),
        other => panic!("{other:?}"),
    }
}

fn failed(content: &str, code: &str) -> TurnUpdate {
    wire(json!({"type": "error", "content": content, "code": code, "thread_id": THREAD}))
}

fn error(text: &str) -> StatusNotice {
    StatusNotice {
        text: text.to_owned(),
        level: NoticeLevel::Error,
    }
}

/// The poll due at `now`: what it is about, and its number.
fn due_poll(chat: &mut Chat, now: Duration) -> Option<(Option<String>, u64)> {
    match chat.tick(now).pop() {
        Some(Effect::Poll { thread_id, number }) => Some((thread_id, number)),
        None => None,
        other => panic!("{other:?}"),
    }
}

fn overview_counting(active: u64) -> Overview {
    serde_json::from_value(json!({"threads": {"active_count": active}})).expect("an overview")
}

fn latency(chat: &Chat) -> Option<u64> {
    match chat.connection() {
        LinkState::Ok { latency_ms } => latency_ms,
        other => panic!("{other:?}"),
    }
}

#[test]
fn an_idle_session_reads_the_bar_again_once_a_minute() {
    let mut chat = ready();
    assert_eq!(due_poll(&mut chat, at(59_999)), None);
    assert_eq!(chat.deadline(at(59_999)), Some(at(60_000)));
    let (thread, number) = due_poll(&mut chat, at(60_000)).expect("a poll");
    assert_eq!(thread.as_deref(), Some(THREAD));
    assert_eq!(due_poll(&mut chat, at(60_001)), None);
    assert_eq!(chat.deadline(at(60_001)), Some(at(120_000)));

    let read = Some(overview_counting(4));
    assert!(chat.polled(Some(THREAD), number, Some(80), read.clone()));
    assert_eq!(latency(&chat), Some(80));
    assert_eq!(chat.overview, Some(Ok(overview_counting(4))));
    // The same again is not worth a repaint.
    let (_, number) = due_poll(&mut chat, at(120_000)).expect("a poll");
    assert!(!chat.polled(Some(THREAD), number, Some(80), read));
    // What could not be read says nothing: the last word stands.
    let (_, number) = due_poll(&mut chat, at(180_000)).expect("a poll");
    chat.model_hint = Some("hinted".to_owned());
    assert!(!chat.polled(Some(THREAD), number, None, None));
    assert_eq!(latency(&chat), Some(80));
    assert_eq!(chat.overview, Some(Ok(overview_counting(4))));
    assert_eq!(chat.model_hint.as_deref(), Some("hinted"));
}

#[test]
fn an_answer_asked_for_before_the_last_change_is_dropped() {
    // Another thread, a later poll, or a turn that ended meanwhile.
    let mut chat = ready();
    let (_, number) = due_poll(&mut chat, at(60_000)).expect("a poll");
    let read = || Some(overview_counting(9));
    assert!(!chat.polled(Some("other"), number, Some(1), read()));
    assert!(!chat.polled(None, number, Some(1), read()));
    let (_, later) = due_poll(&mut chat, at(120_000)).expect("a poll");
    assert!(!chat.polled(Some(THREAD), number, Some(1), read()));
    submit(&mut chat, "one", at(121_000));
    chat.turn(done(), at(122_000));
    chat.turn(ended(Delivery::Answered), at(122_001));
    assert!(!chat.polled(Some(THREAD), later, Some(1), read()));
    assert_eq!(latency(&chat), Some(12), "as at the connection");
    // The turn's own end had it read again at once.
    let (_, last) = due_poll(&mut chat, at(122_001)).expect("a poll");
    assert!(chat.polled(Some(THREAD), last, Some(1), read()));
}

#[test]
fn a_turn_run_elsewhere_has_the_bar_read_again_when_it_ends() {
    // Its tools, or whoever started it, may have changed the thread.
    let (mut chat, ticket) = watching();
    chat.watched_update(ticket, reply("Watered."), at(30));
    assert_eq!(due_poll(&mut chat, at(30)), None);
    chat.watched_update(ticket, done(), at(40));
    chat.watched_update(ticket, ended(Delivery::Answered), at(40));
    assert!(due_poll(&mut chat, at(40)).is_some());
}

#[test]
fn nothing_is_asked_without_a_connection_and_at_once_when_it_is_back() {
    let mut chat = ready();
    chat.feed(FeedItem::Down(None), at(1_000));
    assert_eq!(chat.deadline(at(70_000)), None);
    assert_eq!(due_poll(&mut chat, at(70_000)), None);
    chat.feed(FeedItem::Up, at(80_000));
    assert_eq!(chat.deadline(at(80_000)), Some(at(80_000)));
    assert!(due_poll(&mut chat, at(80_000)).is_some());
    // A short loss is no different: the backend may have been restarted.
    chat.feed(FeedItem::Down(None), at(81_000));
    chat.feed(FeedItem::Up, at(82_000));
    assert!(due_poll(&mut chat, at(82_000)).is_some());
    // The feed saying again that it is up is no news.
    chat.feed(FeedItem::Up, at(83_000));
    assert_eq!(due_poll(&mut chat, at(83_000)), None);
}

/// At rest the server's word on the context replaces the last turn's: the
/// model, the trigger or the context itself may have changed since. The
/// turn's rate and price are its own, and a running turn's figures newer.
#[test]
fn the_context_follows_the_server_at_rest_and_the_turn_while_one_runs() {
    let mut chat = ready();
    submit(&mut chat, "one", at(1));
    let stats = json!({"total_tokens": 35_000, "context_limit": 1_000_000,
                       "compact_trigger_tokens": 200_000, "context_cycles": 2,
                       "sliding_window_cycles": 5, "tokens_per_second": 18.0});
    chat.turn(
        wire(json!({"type": "done", "thread_id": THREAD, "context_stats": stats})),
        at(2),
    );
    chat.turn(ended(Delivery::Answered), at(2));
    let context = |used: u64, errors: serde_json::Value| -> Option<Overview> {
        let read = json!({"section_errors": errors, "context": {
            "total_tokens": used, "context_limit": 200_000,
            "compact_trigger_tokens": 160_000, "compact_threshold_mode": "percentage"}});
        Some(serde_json::from_value(read).expect("an overview"))
    };
    let shown = |chat: &Chat| serde_json::Value::Object(chat.session.context_stats.clone());

    // A section the server could not build says nothing.
    let (_, number) = due_poll(&mut chat, at(2)).expect("a poll");
    chat.polled(
        Some(THREAD),
        number,
        None,
        context(1, json!({"context": "no"})),
    );
    assert_eq!(shown(&chat), stats);

    let (_, number) = due_poll(&mut chat, at(60_002)).expect("a poll");
    assert!(chat.polled(Some(THREAD), number, None, context(35_000, json!({}))));
    let read = json!({"total_tokens": 35_000, "context_limit": 200_000,
                      "compact_trigger_tokens": 160_000, "compact_threshold_mode": "percentage",
                      "tokens_per_second": 18.0});
    assert_eq!(shown(&chat), read);

    let (_, number) = due_poll(&mut chat, at(120_002)).expect("a poll");
    submit(&mut chat, "two", at(120_003));
    chat.polled(Some(THREAD), number, None, context(9, json!({})));
    assert_eq!(shown(&chat), read);
}

#[test]
fn with_no_thread_open_the_accounts_word_is_read_again() {
    let mut chat = chat();
    chat.connected(connection(None), at(0));
    let (thread, number) = due_poll(&mut chat, at(60_000)).expect("a poll");
    assert_eq!(thread, None);
    assert!(chat.polled(None, number, None, Some(overview_counting(1))));
    assert_eq!(chat.account, Some(Ok(overview_counting(1))));
    assert_eq!(chat.overview, None);
}

#[test]
fn a_compactions_own_message_shows_and_the_stock_one_does_not_repeat_the_label() {
    for (message, said) in [
        (
            "Summarising \u{1b}[31m120 messages",
            "Summarising 120 messages",
        ),
        ("Compacting thread context...", ""),
        ("", ""),
    ] {
        let mut chat = ready();
        submit(&mut chat, "one", at(10));
        chat.turn(
            wire(json!({"type": "compacting", "message": message, "thread_id": THREAD})),
            at(20),
        );
        assert_eq!(
            doing(&chat, at(30)),
            (ActivityPhase::Compacting, said.to_owned()),
            "{message:?}"
        );
    }
}

#[test]
fn a_stream_error_is_also_a_notice_for_as_long_as_one_shows() {
    let mut chat = ready();
    submit(&mut chat, "hello", at(10));
    chat.turn(failed("Rate \u{1b}[31mlimited\u{7}", "http_429"), at(100));
    assert_eq!(chat.notice(at(101)), Some(error("Rate limited")));
    let last = at(100) + NOTICE_TTL;
    assert_eq!(
        chat.notice(last - at(1)),
        Some(error("Rate limited")),
        "to the end of a notice's time"
    );
    assert_eq!(chat.notice(last), None);
    // The transcript keeps it.
    let kept = chat.session.transcript.iter().any(|entry| {
        matches!(entry, Entry::Assistant(reply) if format!("{reply:?}").contains("Rate limited"))
    });
    assert!(kept, "{:?}", chat.session.transcript);

    // With no words, its code; with neither, what the transcript says.
    chat.turn(failed("", "http_500"), at(20_000));
    assert_eq!(chat.notice(at(20_001)), Some(error("http_500")));
    chat.turn(failed("", ""), at(20_002));
    assert_eq!(chat.notice(at(20_003)), Some(error("Unknown error")));
}

#[test]
fn a_stop_is_no_error_notice() {
    let mut chat = ready();
    submit(&mut chat, "hello", at(10));
    chat.turn(cancelled(), at(20));
    assert_eq!(chat.notice(at(21)), None);
}

#[test]
fn an_error_of_a_turn_started_elsewhere_is_a_notice_too() {
    let (mut chat, stream) = watching();
    chat.watched_update(
        stream,
        failed("The model is overloaded", "http_529"),
        at(50),
    );
    assert_eq!(chat.notice(at(51)), Some(error("The model is overloaded")));
}
