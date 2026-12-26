//! The command exchange entry: final when added, never changed, held behind a
//! reply that is still open (D66) so that what is printed live is what a
//! replay draws, cleaned on its way in, kept by a rewind when it was never
//! printed, and left out of the corpus projection (the property test in
//! `properties.rs` covers the projection over arbitrary streams).

use std::time::Duration;

use nym_core::event::parse;
use nym_core::projection::project;
use nym_core::state::{
    CommandExchange, CommandLevel, Entry, Session, Step, TranscriptChange, TurnStatus,
};
use serde_json::{Value, json};

fn feed(session: &mut Session, payload: Value) -> TranscriptChange {
    let parsed = parse(&payload.to_string(), Some("thread-1")).expect("a payload");
    session.apply(&parsed, Duration::ZERO)
}

fn exchange(line: &str, output: &str) -> CommandExchange {
    CommandExchange {
        line: line.to_owned(),
        output: output.to_owned(),
        level: CommandLevel::Info,
        notes: Vec::new(),
    }
}

fn kinds(session: &Session) -> Vec<&'static str> {
    session
        .transcript
        .iter()
        .map(|entry| match entry {
            Entry::User(_) => "user",
            Entry::Assistant(_) => "reply",
            Entry::Notice(_) => "notice",
            Entry::TurnSummary(_) => "summary",
            Entry::Command(_) => "command",
        })
        .collect()
}

fn reply_text(session: &Session, index: usize) -> String {
    match &session.transcript[index] {
        Entry::Assistant(message) => message.response_text(),
        other => panic!("not a reply: {other:?}"),
    }
}

/// A finished turn: user message, reply, summary.
fn finished_turn() -> Session {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "response", "content": "Hello."}),
    );
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    assert_eq!(kinds(&session), ["user", "reply", "summary"]);
    session
}

#[test]
fn a_command_with_no_reply_open_is_final_at_once() {
    let mut session = finished_turn();
    let change = session.command(exchange("/model show", "Model: x"));
    assert_eq!(
        change,
        TranscriptChange {
            first: Some(3),
            removed: 0,
            appended: 1,
        }
    );
    assert_eq!(kinds(&session), ["user", "reply", "summary", "command"]);
    assert_eq!(session.settled_len(), 4, "final the moment it is added");

    let mut fresh = Session::new(None);
    fresh.command(exchange("/help", "cards"));
    assert_eq!(fresh.settled_len(), 1, "before any turn too");
}

#[test]
fn a_command_run_during_a_turn_waits_behind_the_open_reply_which_keeps_its_output() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), Duration::ZERO);
    feed(&mut session, json!({"type": "response", "content": "Hel"}));
    session.command(exchange("/model show", "Model: x"));
    assert_eq!(kinds(&session), ["user", "reply", "command"]);
    assert_eq!(
        session.settled_len(),
        0,
        "held behind the reply that is still open"
    );

    // Output after the command goes on into the reply above it: no new
    // reply opens, so a replay draws the reply whole and then the command,
    // as the live view printed them.
    let change = feed(&mut session, json!({"type": "response", "content": "lo."}));
    assert_eq!(change.first, Some(1), "the reply changed, not the command");
    assert_eq!(kinds(&session), ["user", "reply", "command"]);
    assert_eq!(reply_text(&session, 1), "Hello.");
    assert_eq!(session.turn.status, TurnStatus::Streaming);

    let change = feed(&mut session, json!({"type": "done", "status": "complete"}));
    assert_eq!(
        kinds(&session),
        ["user", "reply", "summary", "command"],
        "the summary line stays under the reply it sums up"
    );
    assert_eq!(
        (change.removed, change.appended),
        (0, 1),
        "one entry more, none taken away"
    );
    assert!(change.first.is_some_and(|first| first <= 2));
    assert_eq!(session.settled_len(), 4);
    assert_eq!(
        session.transcript[3],
        Entry::Command(exchange("/model show", "Model: x")),
        "never changed"
    );
}

#[test]
fn the_summary_goes_above_every_held_command_and_below_the_turns_own_notices() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "response", "content": "Hello."}),
    );
    session.command(exchange("/a", "one"));
    feed(
        &mut session,
        json!({"type": "provider_retry", "content": "Retrying."}),
    );
    session.command(exchange("/b", "two"));
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    assert_eq!(
        kinds(&session),
        ["user", "reply", "notice", "summary", "command", "command"]
    );
    assert_eq!(
        session.transcript[4..],
        [
            Entry::Command(exchange("/a", "one")),
            Entry::Command(exchange("/b", "two")),
        ],
        "in the order they were run"
    );
    assert_eq!(session.settled_len(), 6);
}

#[test]
fn output_after_a_notice_mid_reply_goes_below_it_with_the_commands_run_before_above() {
    // D66: the reply goes on in a second part below the notice, so the
    // transcript reads in the order things happened; the commands run
    // before the notice are final with the part above it.
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), Duration::ZERO);
    feed(&mut session, json!({"type": "response", "content": "Hel"}));
    session.command(exchange("/a", "one"));
    feed(
        &mut session,
        json!({"type": "provider_retry", "content": "Retrying."}),
    );
    session.command(exchange("/b", "two"));
    feed(&mut session, json!({"type": "response", "content": "lo."}));
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    assert_eq!(
        kinds(&session),
        [
            "user", "reply", "command", "notice", "command", "reply", "summary"
        ]
    );
    assert_eq!(
        (reply_text(&session, 1), reply_text(&session, 5)),
        ("Hel".to_owned(), "lo.".to_owned())
    );
    let parts: Vec<bool> = [1, 5]
        .iter()
        .map(|index| match &session.transcript[*index] {
            Entry::Assistant(part) => part.continues,
            other => panic!("not a reply: {other:?}"),
        })
        .collect();
    assert_eq!(parts, [false, true], "the second part continues the first");
    assert_eq!(session.settled_len(), 7);
}

#[test]
fn command_text_is_cleaned_on_its_way_in() {
    let mut session = Session::new(None);
    session.command(CommandExchange {
        line: "/x \u{1b}[2Jarg\u{202e}".to_owned(),
        output: "**Done.** ok\r\n\u{1b}]0;title\u{7}line".to_owned(),
        level: CommandLevel::Success,
        notes: vec!["Model \u{9b}31m- dismissed".to_owned()],
    });
    assert_eq!(
        session.transcript[0],
        Entry::Command(CommandExchange {
            line: "/x arg".to_owned(),
            output: "**Done.** ok\nline".to_owned(),
            level: CommandLevel::Success,
            notes: vec!["Model - dismissed".to_owned()],
        })
    );
}

#[test]
fn a_rewind_keeps_a_command_the_refused_turn_held_back() {
    let mut session = finished_turn();
    session.start_turn("again", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "response", "content": "partial"}),
    );
    session.command(exchange("/think high", "**Done.** Effort high."));
    assert_eq!(
        kinds(&session),
        ["user", "reply", "summary", "user", "reply", "command"]
    );

    let change = feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Refused.", "autonomous": false}),
    );
    assert_eq!(
        kinds(&session),
        ["user", "reply", "summary", "command", "notice"],
        "the refused exchange goes, the command it held stays"
    );
    assert_eq!(
        change,
        TranscriptChange {
            first: Some(3),
            removed: 3,
            appended: 2,
        }
    );
    assert_eq!(
        session.transcript[3],
        Entry::Command(exchange("/think high", "**Done.** Effort high."))
    );
    assert_eq!(session.settled_len(), 5, "nothing is left open");
}

#[test]
fn a_rewind_drops_a_command_that_was_already_printed_rather_than_print_it_twice() {
    let mut session = finished_turn();
    session.command(exchange("/model show", "Model: x"));
    assert_eq!(session.settled_len(), 4, "printed");
    feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Refused.", "autonomous": false}),
    );
    assert_eq!(
        kinds(&session),
        ["notice"],
        "the cut took it with the exchange it followed"
    );
}

#[test]
fn a_rewind_drops_a_command_above_a_notice_that_split_the_refused_reply() {
    // The part of the reply above the notice was final, so the command
    // under it was printed; the one after the notice waited.
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("again", Vec::new(), Duration::ZERO);
    let said = |text: &str| json!({"type": "response", "content": text});
    feed(&mut session, said("one"));
    session.command(exchange("/printed", "x"));
    feed(
        &mut session,
        json!({"type": "provider_retry", "model": "m", "attempt": 1, "max_retries": 3,
            "reason": "busy"}),
    );
    feed(&mut session, said("two"));
    session.command(exchange("/held", "y"));
    assert_eq!(
        kinds(&session),
        ["user", "reply", "command", "notice", "reply", "command"]
    );
    feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Refused.", "autonomous": false}),
    );
    assert_eq!(kinds(&session), ["command", "notice"]);
    assert_eq!(
        session.transcript[0],
        Entry::Command(exchange("/held", "y"))
    );
}

#[test]
fn a_command_between_two_refused_messages_does_not_part_them() {
    // Found by the property test: the first message stayed when a command
    // had run after it, and went when none had.
    let run = |command: bool| {
        let mut session = Session::new(Some("thread-1".to_owned()));
        took_in(
            &mut session,
            json!([{"prompt_id": "a", "text": "first", "source": "user"}]),
        );
        if command {
            session.command(exchange("/model show", "Model: x"));
        }
        session.start_turn("second", Vec::new(), Duration::ZERO);
        let refused = refused(&mut session, false);
        (kinds(&session), project(&session), refused)
    };
    let (kinds, projection, refused) = run(true);
    assert_eq!(kinds, ["notice"]);
    assert_eq!(refused, ["first", "second"]);
    assert_eq!((kinds, projection, refused), run(false));
}

#[test]
fn a_command_changes_nothing_the_projection_shows() {
    let mut with = finished_turn();
    let without = finished_turn();
    with.command(exchange("/model show", "Model: x"));
    assert_eq!(project(&with), project(&without));
}

#[test]
fn the_level_is_read_from_the_wire_case_folded() {
    for (wire, level) in [
        ("success", CommandLevel::Success),
        ("SUCCESS", CommandLevel::Success),
        ("Warning", CommandLevel::Warning),
        ("error", CommandLevel::Error),
        ("info", CommandLevel::Info),
        ("warn", CommandLevel::Info),
        ("", CommandLevel::Info),
    ] {
        assert_eq!(CommandLevel::from_wire(wire), level, "{wire:?}");
    }
}

#[test]
fn a_reply_step_is_never_split_by_a_command() {
    // The model a renderer relies on: the reply's steps are those of the
    // stream, whatever commands ran meanwhile.
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), Duration::ZERO);
    feed(&mut session, json!({"type": "thinking", "content": "plan"}));
    session.command(exchange("/a", "one"));
    feed(
        &mut session,
        json!({"type": "thinking", "content": " more"}),
    );
    session.command(exchange("/b", "two"));
    feed(&mut session, json!({"type": "response", "content": "done"}));
    let Entry::Assistant(reply) = &session.transcript[1] else {
        panic!("a reply");
    };
    assert_eq!(
        reply.steps,
        [
            Step::Thinking("plan more".to_owned()),
            Step::Text("done".to_owned())
        ]
    );
    assert_eq!(kinds(&session), ["user", "reply", "command", "command"]);
}

#[test]
fn removing_the_last_exchange_takes_the_message_its_reply_and_summary_and_keeps_later_commands() {
    // R3: `/undo` and `/retry` drop the exchange from the state; the
    // printed command after it stays, so a view need not print it again.
    let mut session = finished_turn();
    session.start_turn("second", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "response", "content": "Again."}),
    );
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    session.command(exchange("/model show", "Model: x"));
    assert_eq!(
        kinds(&session),
        [
            "user", "reply", "summary", "user", "reply", "summary", "command"
        ]
    );
    assert_eq!(session.settled_len(), 7);

    assert_eq!(session.remove_last_exchange(), Some(3..6));
    assert_eq!(kinds(&session), ["user", "reply", "summary", "command"]);
    assert_eq!(reply_text(&session, 1), "Hello.");
    assert_eq!(session.settled_len(), 4, "still all final");

    assert_eq!(session.remove_last_exchange(), Some(0..3));
    assert_eq!(kinds(&session), ["command"]);
    assert_eq!(session.remove_last_exchange(), None, "no exchange left");
    assert_eq!(kinds(&session), ["command"]);
}

#[test]
fn removing_the_last_exchange_after_a_mid_turn_message_takes_only_the_last_user_message() {
    // As the server's one step and the Python client's cut: the message the
    // turn picked up mid-way goes with the reply after it.
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("first", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "response", "content": "Working"}),
    );
    feed(
        &mut session,
        json!({"type": "prompt_injected", "prompts": [{"source": "user", "text": "also this"}]}),
    );
    feed(&mut session, json!({"type": "response", "content": "Both"}));
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    assert_eq!(
        kinds(&session),
        ["user", "reply", "user", "reply", "summary"]
    );
    assert_eq!(session.remove_last_exchange(), Some(2..5));
    assert_eq!(kinds(&session), ["user", "reply"]);
}

#[test]
fn removing_the_last_exchange_keeps_the_notes_that_came_after_its_turn() {
    // The turn's own notices go with it; a note after its summary (a
    // background turn, a connection note) was no part of it, and neither is
    // a session note under a turn that has no summary.
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "response", "content": "Hello."}),
    );
    feed(
        &mut session,
        json!({"type": "provider_retry", "model": "m", "attempt": 1, "max_retries": 3,
            "reason": "busy"}),
    );
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    session.note("A background turn started on this thread.");
    assert_eq!(
        kinds(&session),
        ["user", "reply", "notice", "summary", "notice"]
    );
    assert_eq!(session.remove_last_exchange(), Some(0..4));
    assert_eq!(kinds(&session), ["notice"]);
    assert_eq!(session.settled_len(), 1);

    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("hi", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "error", "content": "Stopped.", "code": "cancelled"}),
    );
    feed(&mut session, json!({"type": "done", "status": "cancelled"}));
    session.note("Connection lost; the feed is back.");
    assert_eq!(kinds(&session), ["user", "reply", "notice", "notice"]);
    assert_eq!(
        session.remove_last_exchange(),
        Some(0..3),
        "the stop's marker is the turn's"
    );
    assert_eq!(kinds(&session), ["notice"]);
}

#[test]
fn a_message_sent_from_here_says_whether_the_server_holds_it() {
    use nym_core::state::{OnServer, UserMessage};
    let on_server = |session: &Session| -> Vec<OnServer> {
        session
            .transcript
            .iter()
            .filter_map(|entry| match entry {
                Entry::User(UserMessage { on_server, .. }) => Some(*on_server),
                _ => None,
            })
            .collect()
    };
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("one", Vec::new(), Duration::ZERO);
    assert_eq!(on_server(&session), [OnServer::Sending]);
    session.sent(OnServer::Yes);
    feed(&mut session, json!({"type": "done", "status": "complete"}));
    session.start_turn("two", Vec::new(), Duration::ZERO);
    session.sent(OnServer::No);
    session.sent(OnServer::Unsure);
    assert_eq!(
        on_server(&session),
        [OnServer::Yes, OnServer::No],
        "only a message still on its way is settled, once"
    );
    // A message a turn picked up, or read from the history, is held.
    feed(
        &mut session,
        json!({"type": "prompt_injected", "prompts": [{"source": "user", "text": "three"}]}),
    );
    assert_eq!(on_server(&session)[2], OnServer::Yes);
}

/// A message drawn from the history, with the server's note on its file.
fn unanswered_with_a_note(session: &mut Session) {
    let note = "The user attached 1 file in your sandbox under /w/t/attachments. Use file_read.\n\
                - notes.md (1 KB) at /w/t/attachments/notes.md\n\nread it";
    session
        .transcript
        .push(Entry::User(nym_core::state::UserMessage {
            text: note.to_owned(),
            ..Default::default()
        }));
}

fn took_in(session: &mut Session, prompts: Value) {
    feed(
        session,
        json!({"type": "prompt_injected", "prompts": prompts}),
    );
}

fn refused(session: &mut Session, autonomous: bool) -> Vec<String> {
    feed(
        session,
        json!({"type": "turn_rewound", "content": "Refused.", "autonomous": autonomous}),
    );
    session
        .take_refused()
        .iter()
        .map(|user| user.to_edit().to_owned())
        .collect()
}

#[test]
fn a_refusal_reports_the_last_run_of_messages_once_each_as_it_was_typed() {
    // One stored with the server's note on its file, one sent from here
    // with a file: each without what it was not typed with.
    let mut session = Session::new(Some("thread-1".to_owned()));
    unanswered_with_a_note(&mut session);
    session.start_turn("see", Vec::new(), Duration::ZERO);
    session.typed("see @plan.pdf");
    assert_eq!(refused(&mut session, false), ["read it", "see @plan.pdf"]);
    assert_eq!(kinds(&session), ["notice"], "both went");
    assert!(session.take_refused().is_empty(), "taken once");
    assert_eq!(refused(&mut session, false), [""; 0], "told again");

    // Those a running turn took in, not the one it started with, whose
    // tool ran.
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("first", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash", "args": {}}),
    );
    let two = json!([{"source": "user", "text": "one", "prompt_id": "p1"},
        {"source": "user", "text": "two", "prompt_id": "p2"}]);
    took_in(&mut session, two);
    assert_eq!(refused(&mut session, false), ["one", "two"]);
    assert_eq!(kinds(&session), ["user", "reply", "notice"]);
}

#[test]
fn a_scheduled_turns_refusal_reports_what_it_took_in_and_cuts_nothing() {
    let mut session = finished_turn();
    feed(
        &mut session,
        json!({"type": "task_started", "task_id": "t", "prompt": "Water the plants"}),
    );
    feed(
        &mut session,
        json!({"type": "response", "content": "Working"}),
    );
    let before = kinds(&session).len();
    took_in(
        &mut session,
        json!([{"source": "user", "text": "mine", "prompt_id": "p1"}]),
    );
    assert_eq!(refused(&mut session, true), ["mine"]);
    assert!(kinds(&session).len() > before, "all stays, a notice more");

    // With nothing taken in, the message of the turn before is not its.
    let mut session = finished_turn();
    session.start_turn("refused", Vec::new(), Duration::ZERO);
    // Reported, and nobody asked for it.
    feed(
        &mut session,
        json!({"type": "turn_rewound", "content": "Refused.", "autonomous": false}),
    );
    feed(
        &mut session,
        json!({"type": "task_started", "task_id": "t", "prompt": "Water the plants"}),
    );
    assert_eq!(refused(&mut session, true), [""; 0]);
}

#[test]
fn a_refused_input_that_is_no_message_reports_none_whose_tool_ran() {
    let mut session = Session::new(Some("thread-1".to_owned()));
    session.start_turn("ingest", Vec::new(), Duration::ZERO);
    feed(
        &mut session,
        json!({"type": "tool_call", "id": "t1", "name": "bash", "args": {}}),
    );
    took_in(
        &mut session,
        json!([{"source": "background_task", "text": "ingest finished"}]),
    );
    assert_eq!(refused(&mut session, false), [""; 0]);
}
