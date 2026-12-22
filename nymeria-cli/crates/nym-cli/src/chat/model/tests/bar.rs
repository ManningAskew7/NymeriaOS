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
