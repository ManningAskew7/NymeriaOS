//! The commit frontier in named scenarios, driven through the real reducer:
//! the registered EB19 exception (a running tool row committed early when
//! the live region runs out of room), a landed row waiting for the
//! artifacts the server sends after it, a call made again under its id, a
//! tool reload during a reply, a rewound exchange, a turn summary that
//! waits for its `done`, and a command run while a reply streams.

mod transcript_support;

use std::time::Duration;

use nym_core::history::session_from_history;
use nym_core::row::{Color, Row};
use nym_core::state::{CommandExchange, CommandLevel, Session};
use nym_core::turn::TurnStream;
use nym_render::{Frame, Theme, TranscriptOptions, TranscriptView, render_transcript};
use serde_json::{Value, json};
use transcript_support::{ASCII, UNICODE, texts, theme, transcript_ctx};

const THREAD: &str = "thread-1";

/// A session and the stream of its current turn.
struct Live {
    session: Session,
    stream: TurnStream,
    seq: u64,
    now: Duration,
}

impl Live {
    fn start(message: &str) -> Self {
        let mut live = Self {
            session: Session::new(Some(THREAD.to_owned())),
            stream: TurnStream::new(THREAD),
            seq: 0,
            now: Duration::ZERO,
        };
        let _ = live.session.start_turn(message, Vec::new(), live.now);
        live
    }

    fn next_turn(&mut self, message: &str) {
        let _ = self.session.start_turn(message, Vec::new(), self.now);
        self.stream = TurnStream::new(THREAD);
    }

    fn wait(&mut self, ms: u64) {
        self.now += Duration::from_millis(ms);
    }

    fn send(&mut self, payload: Value) {
        self.send_after(250, payload);
    }

    /// `ms` 0 sends `payload` in the same network read as the one before.
    fn send_after(&mut self, ms: u64, mut payload: Value) {
        self.seq += 1;
        self.now += Duration::from_millis(ms);
        payload["thread_id"] = Value::from(THREAD);
        payload["seq"] = Value::from(self.seq);
        if let Some(parsed) = self.stream.accept(&payload.to_string()) {
            let _ = self.session.apply(&parsed, self.now);
        }
    }

    fn frame(&self, view: &mut TranscriptView, budget: usize) -> Frame {
        let theme = theme();
        let options = TranscriptOptions::default();
        let ctx = transcript_ctx(80, &theme, UNICODE, &options, Some(self.now));
        view.frame_within(
            &self.session.transcript,
            self.session.settled_len(),
            &ctx,
            budget,
        )
    }

    fn rendered_from_data(&self) -> Vec<String> {
        let theme = theme();
        let options = TranscriptOptions::default();
        let ctx = transcript_ctx(80, &theme, UNICODE, &options, Some(self.now));
        texts(&render_transcript(
            &self.session.transcript,
            self.session.settled_len(),
            &ctx,
        ))
    }
}

fn call(id: &str, command: &str) -> Value {
    json!({"type": "tool_call", "id": id, "name": "bash", "args": {"command": command}})
}

fn result(id: &str, output: &str, ms: i64) -> Value {
    json!({"type": "tool_result", "id": id, "name": "bash", "result": output, "duration_ms": ms})
}

/// A workspace artifact as the server sends it after the call's result.
fn artifact(id: &str, path: &str) -> Value {
    let name = path.rsplit('/').next().unwrap_or(path);
    json!({
        "type": "workspace_artifact",
        "tool_call_id": id,
        "tool_name": "bash",
        "path": path,
        "name": name,
        "mime_type": "application/pdf",
        "size_bytes": 2048
    })
}

fn done() -> Value {
    json!({"type": "done", "context_stats": {"tokens_per_second": 42.0}})
}

#[test]
fn running_rows_committed_for_room_are_followed_by_their_finished_rows() {
    // With no room for provisional rows, each running call is committed in
    // its running form; its finished row is committed once it lands, at the
    // next block boundary, in landing order. That is the one difference
    // from the render from data, which shows each finished row alone, in
    // call order (PLAN 4.3, "Commit frontier").
    let mut live = Live::start("Run both");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    for payload in [call("a", "echo alpha"), call("b", "echo beta")] {
        live.send(payload);
        let frame = live.frame(&mut view, 0);
        assert!(frame.live.is_empty(), "the budget leaves no live rows");
        printed.extend(frame.committed);
    }
    let mut last = Vec::new();
    for payload in [
        result("b", "beta", 90),
        result("a", "alpha", 110),
        json!({"type": "response", "content": "Both ran."}),
        done(),
    ] {
        live.send(payload);
        let frame = live.frame(&mut view, 0);
        printed.extend(frame.committed);
        last = frame.live;
    }
    assert!(last.is_empty(), "everything settled");
    let printed = texts(&printed);
    let data = live.rendered_from_data();
    let echo = 4; // rule, prompt, rule, blank
    assert_eq!(printed[..echo], data[..echo]);
    assert_eq!(
        printed[echo..echo + 2],
        [
            "  ✧ bash(command=\"echo alpha\") running",
            "  ✧ bash(command=\"echo beta\") running",
        ]
    );
    assert_eq!(
        data[echo..echo + 2],
        [
            "  ❖ bash(command=\"echo alpha\") 110ms -> alpha",
            "  ❖ bash(command=\"echo beta\") 90ms -> beta",
        ]
    );
    assert_eq!(
        printed[echo + 2..echo + 4],
        [data[echo + 1].clone(), data[echo].clone()],
        "finished rows follow in landing order"
    );
    assert_eq!(
        printed[echo + 4..],
        data[echo + 2..],
        "the rest is as from data"
    );
}

#[test]
fn a_running_row_stays_live_while_there_is_room() {
    let mut live = Live::start("Run it");
    let mut view = TranscriptView::new();
    live.send(call("a", "sleep 5"));
    live.wait(1_250);
    let frame = live.frame(&mut view, 10);
    assert_eq!(
        texts(&frame.live),
        ["  ✧ bash(command=\"sleep 5\") running 1.2s"],
        "live, with its elapsed time"
    );
    assert!(
        !texts(&frame.committed)
            .iter()
            .any(|row| row.contains("bash"))
    );
}

#[test]
fn a_rewound_exchange_stays_printed_and_the_view_goes_on_after_it() {
    let mut live = Live::start("First question");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "First answer."}));
    live.send(done());
    let mut printed = texts(&live.frame(&mut view, usize::MAX).committed);
    live.next_turn("Refused question");
    printed.extend(texts(&live.frame(&mut view, usize::MAX).committed));
    let before_rewind = live.session.transcript.len();
    live.send(json!({"type": "turn_rewound", "content": "Turn rewound: the model refused."}));
    assert!(
        live.session.transcript.len() < before_rewind + 1,
        "the reducer cut the refused exchange"
    );
    let frame = live.frame(&mut view, usize::MAX);
    assert!(frame.live.is_empty());
    let after = texts(&frame.committed);
    assert!(
        printed.iter().any(|row| row.contains("Refused question")),
        "the refused echo was printed before the rewind"
    );
    assert!(
        !live
            .rendered_from_data()
            .iter()
            .any(|row| row.contains("Refused question")),
        "the transcript no longer holds it"
    );
    assert!(
        after
            .first()
            .is_some_and(|row| row.starts_with("──── System")),
        "the notice follows the echo's own blank row: {after:?}"
    );
    assert!(
        after.iter().any(|row| row.contains("Turn rewound")),
        "the rewind notice is committed after what was printed: {after:?}"
    );
    // The next turn renders after it as usual.
    live.next_turn("Another question");
    let next = texts(&live.frame(&mut view, usize::MAX).committed);
    assert!(
        next.iter().any(|row| row.contains("Another question")),
        "{next:?}"
    );
}

#[test]
fn an_exchange_taken_out_while_its_reply_was_half_printed_leaves_no_place_behind() {
    // `/undo`: the reply's first paragraph was printed, the rest still
    // live, when the exchange went. The next reply prints from its start,
    // not from where the one taken out stood.
    let mut live = Live::start("First question");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "First paragraph.\n\nSecond para"}));
    let printed = texts(&live.frame(&mut view, 0).committed);
    assert!(
        printed.iter().any(|row| row.contains("First paragraph.")),
        "{printed:?}"
    );
    live.send(done());
    let range = live.session.remove_last_exchange().expect("an exchange");
    view.removed(range);
    live.next_turn("Another question");
    live.send(json!({"type": "response", "content": "Its first paragraph.\n\nIts second."}));
    live.send(done());
    let after = texts(&live.frame(&mut view, usize::MAX).committed);
    assert!(
        after.iter().any(|row| row.contains("Its first paragraph.")),
        "{after:?}"
    );
    assert!(
        after.iter().any(|row| row.contains("Its second.")),
        "{after:?}"
    );
}

#[test]
fn a_reply_landing_where_a_half_printed_exchange_was_taken_out_prints_whole() {
    // A reply with no message of its own (a background turn's) lands at
    // the cut before the next frame: the place the reply taken out had
    // reached is not its place.
    let mut live = Live::start("First question");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "First paragraph.\n\nSecond para"}));
    let _ = live.frame(&mut view, 0);
    live.send(done());
    let range = live.session.remove_last_exchange().expect("an exchange");
    view.removed(range);
    live.stream = TurnStream::new(THREAD);
    live.send(json!({"type": "response", "content": "Its first paragraph.\n\nIts second."}));
    live.send(done());
    let after = texts(&live.frame(&mut view, usize::MAX).committed);
    assert!(
        after.iter().any(|row| row.contains("Its first paragraph.")),
        "{after:?}"
    );
}

#[test]
fn a_summary_recorded_at_an_error_waits_for_its_done() {
    let mut live = Live::start("Go");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "Partial."}));
    live.send(json!({"type": "error", "content": "Overloaded", "code": "agent_runtime_error"}));
    let frame = live.frame(&mut view, usize::MAX);
    let summary = |rows: &[Row]| {
        texts(rows)
            .into_iter()
            .filter(|row| row.starts_with('❋'))
            .count()
    };
    assert_eq!(
        summary(&frame.committed),
        0,
        "not committed before the done"
    );
    assert_eq!(summary(&frame.live), 1, "shown live meanwhile");
    live.send(done());
    let frame = live.frame(&mut view, usize::MAX);
    assert!(frame.live.is_empty());
    assert_eq!(summary(&frame.committed), 1);
}

#[test]
fn an_artifact_sent_after_its_tool_result_is_in_the_printed_row() {
    // The server sends a call's workspace artifacts right after its result
    // (`tool_result_extra_events`). The landed row waits in the live region
    // until something else happens in the reply, so the row printed into
    // scrollback carries the artifact, as the render from data does.
    let mut live = Live::start("Write the report");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    live.send(call("a", "make report"));
    printed.extend(live.frame(&mut view, usize::MAX).committed);
    live.send(result("a", "written", 120));
    let landed = live.frame(&mut view, usize::MAX);
    assert_eq!(
        texts(&landed.live),
        ["  ❖ bash(command=\"make report\") 120ms -> written"],
        "the landed row waits for its extras"
    );
    printed.extend(landed.committed);
    let mut last = Vec::new();
    for payload in [
        artifact("a", "out/r.pdf"),
        json!({"type": "response", "content": "The report is ready."}),
        done(),
    ] {
        live.send(payload);
        let frame = live.frame(&mut view, usize::MAX);
        printed.extend(frame.committed);
        last = frame.live;
    }
    assert!(last.is_empty());
    let printed = texts(&printed);
    assert!(
        printed.contains(
            &"  ❖ bash(command=\"make report\") 120ms -> written [artifact: r.pdf]".to_owned()
        ),
        "{printed:#?}"
    );
    assert_eq!(printed, live.rendered_from_data());
}

#[test]
fn a_landed_row_is_printed_once_the_next_call_is_made() {
    // The wait is short: the next thing the reply does (here the model
    // calling the next tool) releases the row, so at most the latest
    // landing waits.
    let mut live = Live::start("Two steps");
    let mut view = TranscriptView::new();
    for payload in [call("a", "step one"), result("a", "one", 80)] {
        live.send(payload);
        let _ = live.frame(&mut view, usize::MAX);
    }
    live.send(call("b", "step two"));
    let frame = live.frame(&mut view, usize::MAX);
    assert_eq!(
        texts(&frame.committed),
        ["  ❖ bash(command=\"step one\") 80ms -> one"]
    );
    assert_eq!(
        texts(&frame.live),
        ["  ✧ bash(command=\"step two\") running 0ms"]
    );
}

#[test]
fn with_no_room_a_landed_row_is_printed_before_its_artifacts() {
    // Room wins over the wait: a landed row the live region has no room
    // for is committed as it stands, so an artifact arriving after it is
    // missing from the printed row (part of the registered exception), and
    // the next call's running row is live again once there is room.
    let mut live = Live::start("Write the report");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    live.send(call("a", "make report"));
    printed.extend(live.frame(&mut view, usize::MAX).committed);
    live.send(result("a", "written", 120));
    let squeezed = live.frame(&mut view, 0);
    assert!(squeezed.live.is_empty());
    printed.extend(squeezed.committed);
    live.send(artifact("a", "out/r.pdf"));
    printed.extend(live.frame(&mut view, usize::MAX).committed);
    live.send(call("b", "send it"));
    let next = live.frame(&mut view, usize::MAX);
    printed.extend(next.committed);
    assert_eq!(
        texts(&next.live),
        ["  ✧ bash(command=\"send it\") running 0ms"],
        "the forced commit does not carry over to the next call"
    );
    let printed = texts(&printed);
    assert!(
        printed.contains(&"  ❖ bash(command=\"make report\") 120ms -> written".to_owned()),
        "{printed:#?}"
    );
    assert!(live.rendered_from_data().contains(
        &"  ❖ bash(command=\"make report\") 120ms -> written [artifact: r.pdf]".to_owned()
    ));
}

#[test]
fn a_finished_row_owed_for_a_forced_running_row_carries_its_artifacts() {
    // A running row committed for room owes its finished row; that row too
    // waits for the artifacts sent after the result.
    let mut live = Live::start("Write the report");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    live.send(call("a", "make report"));
    printed.extend(live.frame(&mut view, 0).committed);
    for payload in [
        result("a", "written", 120),
        artifact("a", "out/r.pdf"),
        call("b", "send it"),
    ] {
        live.send(payload);
        printed.extend(live.frame(&mut view, 0).committed);
    }
    let printed = texts(&printed);
    assert!(
        printed.contains(
            &"  ❖ bash(command=\"make report\") 120ms -> written [artifact: r.pdf]".to_owned()
        ),
        "{printed:#?}"
    );
}

#[test]
fn a_call_made_again_under_its_id_leaves_its_row_and_prints_every_step() {
    // The reducer removes the earlier call and appends the new one, so the
    // steps after it move up. The earlier call's row was printed and stays;
    // every other step is printed once, in place.
    let mut live = Live::start("Run it twice");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    for payload in [
        call("a", "first"),
        result("a", "one", 10),
        call("b", "second"),
        json!({"type": "response", "content": "middle text"}),
        call("a", "first again"),
        result("b", "two", 20),
        result("a", "one again", 30),
        json!({"type": "response", "content": "end text"}),
        done(),
    ] {
        live.send(payload);
        printed.extend(live.frame(&mut view, usize::MAX).committed);
    }
    let printed = texts(&printed);
    let data = live.rendered_from_data();
    let echo = 4; // rule, prompt, rule, blank
    assert_eq!(printed[..echo], data[..echo]);
    assert_eq!(
        printed[echo], "  ❖ bash(command=first) 10ms -> one",
        "the replaced call's row stays printed"
    );
    assert_eq!(
        data[echo], "  ❖ bash(command=second) 20ms -> two",
        "the transcript no longer holds it"
    );
    assert_eq!(printed[echo + 1..], data[echo..], "{printed:#?}");
}

#[test]
fn a_call_made_again_in_the_place_of_its_printed_row_is_printed_too() {
    // The earlier call's row was printed (the next model call proved its
    // extras came), then the call is made again: the new call is the
    // reply's only step, where the earlier one stood, under the same id. It
    // is a new step all the same and gets its own row.
    let mut live = Live::start("Try again");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    for payload in [
        call("a", "first"),
        result("a", "flaky", 10),
        json!({"type": "llm_call_started"}),
        call("a", "first"),
        result("a", "ok", 20),
        done(),
    ] {
        live.send(payload);
        printed.extend(live.frame(&mut view, usize::MAX).committed);
    }
    let printed = texts(&printed);
    let data = live.rendered_from_data();
    let echo = 4;
    assert_eq!(
        printed[echo..echo + 2],
        [
            "  ❖ bash(command=first) 10ms -> flaky",
            "  ❖ bash(command=first) 20ms -> ok",
        ]
    );
    assert_eq!(printed[echo + 1..], data[echo..]);
}

#[test]
fn a_call_made_again_in_the_same_read_owes_one_finished_row() {
    // With no room, the first call's running row is committed and owes its
    // finished row. Made again in the same read (the same clock reading),
    // the new call is the one that lands: its finished row is printed once,
    // not also for the replaced call's debt.
    let mut live = Live::start("Try again");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    live.send(call("a", "first"));
    printed.extend(live.frame(&mut view, 0).committed);
    live.send_after(0, json!({"type": "response", "content": "Retrying."}));
    printed.extend(live.frame(&mut view, 0).committed);
    live.send_after(0, call("a", "first"));
    printed.extend(live.frame(&mut view, 0).committed);
    for payload in [result("a", "ok", 20), done()] {
        live.send(payload);
        printed.extend(live.frame(&mut view, 0).committed);
    }
    let printed = texts(&printed);
    let finished = "  ❖ bash(command=first) 20ms -> ok";
    assert_eq!(
        printed.iter().filter(|row| *row == finished).count(),
        1,
        "{printed:#?}"
    );
    assert!(live.rendered_from_data().contains(&finished.to_owned()));
}

#[test]
fn a_pending_result_keeps_its_row_live_until_the_final_one() {
    let mut live = Live::start("Wait for it");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    for payload in [
        call("a", "first"),
        json!({"type": "tool_result", "id": "a", "name": "bash", "result": "wait", "status": "pending"}),
        call("b", "second"),
        result("a", "done", 10),
        result("b", "two", 20),
        done(),
    ] {
        live.send(payload);
        printed.extend(live.frame(&mut view, usize::MAX).committed);
    }
    let printed = texts(&printed);
    assert!(
        !printed.iter().any(|row| row.contains("pending")),
        "{printed:#?}"
    );
    assert_eq!(printed, live.rendered_from_data());
}

#[test]
fn the_answer_after_the_last_call_is_printed_as_it_settles() {
    // Output at a later clock reading than the result proves the result's
    // extras came: the landed row is printed, and the answer's settled rows
    // follow it into scrollback instead of waiting for the turn's end.
    let mut live = Live::start("Look it up");
    let mut view = TranscriptView::new();
    for payload in [call("a", "look"), result("a", "found", 10)] {
        live.send(payload);
        let _ = live.frame(&mut view, usize::MAX);
    }
    live.send(
        json!({"type": "response", "content": "First paragraph.\n\nSecond paragraph.\n\nThird"}),
    );
    let frame = live.frame(&mut view, usize::MAX);
    assert_eq!(
        texts(&frame.committed),
        [
            "  ❖ bash(command=look) 10ms -> found",
            "",
            "  First paragraph.",
            "",
            "  Second paragraph.",
        ]
    );
    assert_eq!(texts(&frame.live), ["", "  Third"]);
}

#[test]
fn tools_reloaded_during_a_reply_show_under_it_live_and_resumed() {
    // A skill activating: its call lands, the tools reload, the next model
    // call starts (so the call's row is printed) and the answer streams.
    // The reload line is drawn as the Python client's replay draws it, right
    // under the reply; output can still come before it while the reply is
    // open, so it waits in the live region until the turn settles.
    let mut live = Live::start("Use the research skill");
    let mut view = TranscriptView::new();
    let mut printed: Vec<Row> = Vec::new();
    let reload = "  Tools reloaded: web_search, fetch";
    for payload in [
        call("a", "activate research"),
        result("a", "activated", 15),
        json!({"type": "tool_reload", "tools": ["web_search", "fetch"], "source": "skill"}),
        json!({"type": "llm_call_started"}),
    ] {
        live.send(payload);
        printed.extend(live.frame(&mut view, usize::MAX).committed);
    }
    let frame = live.frame(&mut view, usize::MAX);
    assert_eq!(
        texts(&printed)[4..],
        ["  ❖ bash(command=\"activate research\") 15ms -> activated"],
        "the call's row is printed"
    );
    assert_eq!(texts(&frame.live), [reload], "the reload line waits");
    live.send(json!({"type": "response", "content": "Searching now."}));
    let frame = live.frame(&mut view, usize::MAX);
    assert!(frame.committed.is_empty());
    assert_eq!(texts(&frame.live), ["", "  Searching now.", reload]);
    live.send(done());
    let frame = live.frame(&mut view, usize::MAX);
    assert!(frame.live.is_empty());
    printed.extend(frame.committed);
    let printed = texts(&printed);
    assert_eq!(printed, live.rendered_from_data());
    // A resumed thread draws it the same way.
    let history = json!({"thread_id": THREAD, "messages": [
        {"role": "user", "content": "Use the research skill"},
        {"role": "assistant", "content": "Searching now.",
         "steps": [
            {"type": "tool_call", "id": "a", "name": "bash",
             "arguments": {"command": "activate research"}, "result": "activated",
             "duration_ms": 15, "status": "success"},
            {"type": "response", "content": "Searching now."},
         ],
         "tool_reload_info": {"tools": ["web_search", "fetch"], "source": "skill"}},
    ]});
    let session = session_from_history(&history, Some(THREAD));
    let theme = theme();
    let options = TranscriptOptions::default();
    let ctx = transcript_ctx(80, &theme, UNICODE, &options, None);
    let resumed = texts(&render_transcript(
        &session.transcript,
        session.settled_len(),
        &ctx,
    ));
    assert_eq!(resumed, printed[..printed.len() - 2], "all but the summary");
}

#[test]
fn a_command_run_during_a_reply_prints_after_the_reply_and_once() {
    // Plan m3 behavior 7: a command sent while a turn runs shows at once,
    // without disturbing the reply's rows. Its exchange waits under the
    // open reply (live), the reply keeps streaming into its own rows above
    // it, and once the reply settles the exchange is printed after it and
    // after the turn's summary line, which stays under the reply (D89).
    let mut live = Live::start("Explain");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "First part.\n\n"}));
    let mut printed = texts(&live.frame(&mut view, usize::MAX).committed);
    let _ = live.session.command(CommandExchange {
        line: "/model".to_owned(),
        output: "Model:    claude-opus-5".to_owned(),
        level: CommandLevel::Info,
        notes: Vec::new(),
    });
    let frame = live.frame(&mut view, usize::MAX);
    printed.extend(texts(&frame.committed));
    let shown = texts(&frame.live);
    let echo = shown
        .iter()
        .position(|row| row == "› /model")
        .expect("the exchange shows at once, in the live rows");
    assert_eq!(shown[echo + 1], "  Model:    claude-opus-5");
    assert!(
        !printed.iter().any(|row| row.contains("/model")),
        "not printed while the reply above it is open"
    );

    live.send(json!({"type": "response", "content": "Second part."}));
    let frame = live.frame(&mut view, usize::MAX);
    printed.extend(texts(&frame.committed));
    let shown = texts(&frame.live);
    let second = shown.iter().position(|row| row.contains("Second part."));
    let command = shown.iter().position(|row| row == "› /model");
    assert!(
        matches!((second, command), (Some(second), Some(command)) if second < command),
        "the reply goes on above the exchange: {shown:?}"
    );

    live.send(done());
    let frame = live.frame(&mut view, usize::MAX);
    assert!(frame.live.is_empty(), "everything settled");
    printed.extend(texts(&frame.committed));
    assert_eq!(
        printed,
        live.rendered_from_data(),
        "printed once, as from data"
    );
    let at = |needle: &str| printed.iter().position(|row| row.contains(needle));
    assert_eq!(
        printed
            .iter()
            .filter(|row| row.as_str() == "› /model")
            .count(),
        1
    );
    assert!(at("Second part.") < at("/model"), "{printed:?}");
    assert!(
        at("Second part.") < at("42 t/s") && at("42 t/s") < at("/model"),
        "the summary line is under the reply, above the exchange: {printed:?}"
    );
    let summary = at("42 t/s").expect("a summary line");
    assert_eq!(
        printed[summary + 1..summary + 3],
        ["", "› /model"],
        "one blank row between the summary and the exchange"
    );
}

#[test]
fn a_notice_that_comes_mid_reply_is_printed_where_it_came_once_the_reply_goes_on() {
    // D66, live finding L5: shown under the open reply while nothing
    // follows it, then printed between the part above and what streams
    // after it, before the turn ends.
    let mut live = Live::start("Explain");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "First part.\n\n"}));
    let mut printed = texts(&live.frame(&mut view, usize::MAX).committed);
    live.send(json!({"type": "provider_retry", "model": "m", "attempt": 1, "max_retries": 3, "reason": "overloaded"}));
    let frame = live.frame(&mut view, usize::MAX);
    printed.extend(texts(&frame.committed));
    assert!(
        texts(&frame.live)
            .iter()
            .any(|row| row.contains("Retrying")),
        "shown at once: {:?}",
        texts(&frame.live)
    );
    assert!(!printed.iter().any(|row| row.contains("Retrying")));

    live.send(json!({"type": "response", "content": "Second part."}));
    let frame = live.frame(&mut view, usize::MAX);
    printed.extend(texts(&frame.committed));
    let at = |rows: &[String], needle: &str| rows.iter().position(|row| row.contains(needle));
    assert!(
        matches!(
            (at(&printed, "First part."), at(&printed, "Retrying")),
            (Some(first), Some(notice)) if first < notice
        ),
        "printed while the turn runs: {printed:?}"
    );
    assert_eq!(at(&printed, "Second part."), None);
    assert!(at(&texts(&frame.live), "Second part.").is_some());

    live.send(done());
    let frame = live.frame(&mut view, usize::MAX);
    assert!(frame.live.is_empty(), "everything settled");
    printed.extend(texts(&frame.committed));
    assert_eq!(
        printed,
        live.rendered_from_data(),
        "printed once, as from data"
    );
    assert!(
        at(&printed, "Retrying") < at(&printed, "Second part.")
            && at(&printed, "Second part.") < at(&printed, "42 t/s"),
        "{printed:?}"
    );
}

/// A command exchange whose output is `count` lines, `name 0` up.
fn long_exchange(name: &str, count: usize) -> CommandExchange {
    CommandExchange {
        line: format!("/{name}"),
        output: (0..count)
            .map(|index| format!("{name} {index}"))
            .collect::<Vec<_>>()
            .join("\n"),
        level: CommandLevel::Info,
        notes: Vec::new(),
    }
}

#[test]
fn rows_held_behind_an_open_reply_never_force_a_running_tool_row() {
    // Only the reply's own rows can be relieved by committing one of its
    // tool rows; a result held after the reply cannot, so it never makes a
    // running row print in its running form.
    let mut live = Live::start("Run it");
    let mut view = TranscriptView::new();
    let mut printed: Vec<String> = Vec::new();
    live.send(call("a", "sleep 5"));
    printed.extend(texts(&live.frame(&mut view, 6).committed));
    let _ = live.session.command(long_exchange("status", 40));
    for _ in 0..3 {
        live.wait(100);
        printed.extend(texts(&live.frame(&mut view, 6).committed));
    }
    live.send(result("a", "done", 5000));
    live.send(json!({"type": "response", "content": "All done."}));
    live.send(done());
    printed.extend(texts(&live.frame(&mut view, 6).committed));
    let rows: Vec<&String> = printed.iter().filter(|row| row.contains("bash(")).collect();
    assert_eq!(rows.len(), 1, "{printed:#?}");
    assert_eq!(printed, live.rendered_from_data(), "printed as from data");
}

#[test]
fn a_reply_that_overflows_by_itself_still_commits_its_running_row() {
    // The rule above takes nothing from the registered exception: a reply
    // whose own rows do not fit still prints its running row early.
    let mut live = Live::start("Run it");
    let mut view = TranscriptView::new();
    live.send(call("a", "sleep 5"));
    let frame = live.frame(&mut view, 0);
    assert!(
        texts(&frame.committed)
            .iter()
            .any(|row| row.contains("bash(")),
        "{:?}",
        texts(&frame.committed)
    );
}

#[test]
fn a_long_result_held_behind_an_open_reply_is_drawn_collapsed_until_it_prints_whole() {
    let mut live = Live::start("Explain");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "First part.\n\n"}));
    let mut printed = texts(&live.frame(&mut view, usize::MAX).committed);
    let _ = live.session.command(long_exchange("status", 40));
    let frame = live.frame(&mut view, usize::MAX);
    printed.extend(texts(&frame.committed));
    let shown = texts(&frame.live);
    let echo = shown
        .iter()
        .position(|row| row == "› /status")
        .expect("its echo");
    assert_eq!(shown[echo + 1], "  status 0");
    assert!(
        shown.iter().all(|row| !row.contains("status 39")),
        "{shown:#?}"
    );
    let more = shown.last().expect("a last row");
    assert!(
        more.contains("more rows print when the reply ends"),
        "{shown:#?}"
    );
    let count: usize = more
        .split_whitespace()
        .find_map(|word| word.parse().ok())
        .expect("a count");
    let drawn = shown.len() - echo - 2;
    assert_eq!(count + drawn, 40, "{shown:#?}");
    assert!(shown.len() - echo < 10, "a few rows only: {shown:#?}");

    live.send(json!({"type": "response", "content": "Second part."}));
    live.send(done());
    let frame = live.frame(&mut view, usize::MAX);
    assert!(frame.live.is_empty());
    printed.extend(texts(&frame.committed));
    assert_eq!(printed, live.rendered_from_data(), "printed once, whole");
    assert_eq!(
        printed
            .iter()
            .filter(|row| row.contains("status 39"))
            .count(),
        1
    );
    assert!(
        printed
            .iter()
            .all(|row| !row.contains("more rows print when")),
        "{printed:#?}"
    );
}

#[test]
fn a_held_result_draws_again_in_a_new_look() {
    // `/theme set` while a reply streams: the collapsed result held under
    // the reply takes the new colors in the next frame, as the rest of the
    // live region does.
    let mut live = Live::start("Explain");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "Still writing"}));
    let _ = live.session.command(CommandExchange {
        line: "/oops".to_owned(),
        output: "It failed.".to_owned(),
        level: CommandLevel::Error,
        notes: Vec::new(),
    });
    let options = TranscriptOptions::default();
    let glyph = |look: &Theme, view: &mut TranscriptView| {
        let ctx = transcript_ctx(80, look, UNICODE, &options, Some(live.now));
        let frame = view.frame(&live.session.transcript, live.session.settled_len(), &ctx);
        frame
            .live
            .iter()
            .flat_map(|row| &row.spans)
            .find(|span| span.text.starts_with('✗'))
            .map(|span| span.style.fg)
            .expect("the error glyph, held under the reply")
    };
    let before = theme();
    assert_eq!(glyph(&before, &mut view), before.error);
    let after = Theme {
        error: Color::Rgb(255, 0, 0),
        ..theme()
    };
    assert_eq!(glyph(&after, &mut view), Color::Rgb(255, 0, 0));
}

#[test]
fn the_last_frame_of_a_session_draws_a_held_result_whole() {
    let mut live = Live::start("Explain");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "Still writing"}));
    let _ = live.session.command(long_exchange("status", 40));
    let _ = live.frame(&mut view, usize::MAX);
    let theme = theme();
    let options = TranscriptOptions::default();
    let ctx = transcript_ctx(80, &theme, UNICODE, &options, Some(live.now));
    let last = view.last_frame(&live.session.transcript, live.session.settled_len(), &ctx);
    let rows = texts(&last.live);
    assert!(
        rows.iter().any(|row| row.contains("status 39")),
        "{rows:#?}"
    );
    assert!(
        rows.iter().all(|row| !row.contains("more rows print when")),
        "{rows:#?}"
    );
}

#[test]
fn a_held_result_draws_again_with_other_capabilities() {
    // The held rows were drawn for one set of capabilities: a view asked
    // to draw with others (ASCII glyphs) does not hand back the old rows.
    let mut live = Live::start("Explain");
    let mut view = TranscriptView::new();
    live.send(json!({"type": "response", "content": "Still writing"}));
    let _ = live.session.command(CommandExchange {
        line: "/oops".to_owned(),
        output: "It failed.".to_owned(),
        level: CommandLevel::Error,
        notes: Vec::new(),
    });
    let options = TranscriptOptions::default();
    let look = theme();
    let held = |caps, view: &mut TranscriptView| {
        let ctx = transcript_ctx(80, &look, caps, &options, Some(live.now));
        let frame = view.frame(&live.session.transcript, live.session.settled_len(), &ctx);
        texts(&frame.live)
            .into_iter()
            .find(|row| row.contains("/oops"))
            .expect("the result, held under the reply")
    };
    let unicode = held(UNICODE, &mut view);
    let ascii = held(ASCII, &mut view);
    assert_ne!(unicode, ascii, "drawn again: {unicode:?} {ascii:?}");
    assert!(ascii.is_ascii(), "{ascii:?}");
}
