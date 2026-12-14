"""Stream events the CLI knows but shows at most as one line, and replays.

Before 2026-11-25 every one of these printed "Diagnostic: Unknown stream
event type: X" (``turn_resumed`` on every ``/continue``), and a full replay
(terminal resize, ``/redraw``) printed the session's whole error and
diagnostic lists below the latest answer.
"""

from __future__ import annotations

import pytest
from cli_fixtures import CapturedRenderOutput, FakeTerminalCapabilities

from nymeria.triggers.cli.events import (
    NOTICE_STREAM_EVENT_TYPES,
    SILENT_STREAM_EVENT_TYPES,
    StreamNoticeEvent,
    normalize_stream_event,
)
from nymeria.triggers.cli.rendering.rich_repl import RichReplRenderer
from nymeria.triggers.cli.state import (
    SystemMessage,
    create_initial_state,
    reduce_stream_event,
    start_turn,
)


def _running_state():
    state = create_initial_state(thread_id="thread-1", now=0.0)
    return start_turn(
        state,
        "hello",
        now=0.1,
        user_message_id="user-1",
        assistant_message_id="assistant-1",
    )


def _notices(state) -> list[str]:
    return [m.content for m in state.messages if isinstance(m, SystemMessage)]


def _rich_renderer(output: CapturedRenderOutput) -> RichReplRenderer:
    return RichReplRenderer(
        capabilities=FakeTerminalCapabilities(no_color=True),
        stdout=output.stdout,
        stderr=output.stderr,
        width=100,
    )


@pytest.mark.parametrize("event_type", sorted(SILENT_STREAM_EVENT_TYPES))
def test_a_known_bookkeeping_event_shows_nothing(event_type):
    state = _running_state()

    after = reduce_stream_event(state, {"type": event_type, "thread_id": "thread-1"})

    assert after.diagnostics == ()
    assert _notices(after) == []


@pytest.mark.parametrize("event_type", sorted(NOTICE_STREAM_EVENT_TYPES))
def test_a_notice_event_is_never_an_unknown_event_diagnostic(event_type):
    event = normalize_stream_event({"type": event_type, "thread_id": "thread-1"})

    assert isinstance(event, StreamNoticeEvent)
    assert reduce_stream_event(_running_state(), event).diagnostics == ()


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"type": "output_truncated", "produced_output": True, "output_tokens": 128000, "model": "m1"},
            'Reply cut off at the output limit (128000 tokens, m1). Say "continue" to pick it up.',
        ),
        (
            {"type": "output_truncated", "produced_output": False, "model": "m1"},
            "m1 used its whole output limit thinking and wrote no reply.",
        ),
        (
            {"type": "image_input_unsupported", "model": "m1"},
            "m1 cannot read images or PDFs: the attachment was dropped and the turn retried without it.",
        ),
        (
            # The backend words this one; the same sentence /think display shows.
            {"type": "thinking_display_unsupported", "model": "m1", "content": "The backend's own sentence about m1."},
            "The backend's own sentence about m1.",
        ),
        (
            # An older payload without the sentence still names the model.
            {"type": "thinking_display_unsupported", "model": "m2"},
            "Updates are not supported for m2, continuing in summarized reasoning mode.",
        ),
        (
            {"type": "hook_activity", "name": "guard", "tool_name": "bash_execute", "status": "ok", "detail": "denied rm"},
            "Hook guard (bash_execute): denied rm",
        ),
        (
            {"type": "hook_activity", "name": "guard", "status": "fault", "detail": "timed out"},
            "Hook guard: fault: timed out",
        ),
        (
            {
                "type": "auth_prompt",
                "prompt_id": "p1",
                "display_name": "GitHub",
                "request_code": "K7Q2",
                "command_line": "/auth set K7Q2 <token>",
            },
            "Credential needed: GitHub. Reply with: /auth set K7Q2 <token> (or /auth deny K7Q2 to decline)",
        ),
        (
            {"type": "auth_prompt_resolved", "prompt_id": "p1", "display_name": "GitHub", "status": "active", "via": "form"},
            "Credential saved: GitHub.",
        ),
        (
            {"type": "auth_prompt_cancelled", "prompt_id": "p1", "display_name": "GitHub", "reason": "expired"},
            "Credential request for GitHub expired.",
        ),
        (
            {"type": "auth_prompt_cancelled", "prompt_id": "p1", "display_name": "GitHub", "request_code": "K7Q2", "reason": "link_expired", "request_open": True},
            "Sign-in link for GitHub expired. Run /auth show K7Q2 for a new one.",
        ),
        (
            {"type": "workflow_approval", "record_id": "r1", "workflow_id": "deploy", "prompt": "Ship it?"},
            "Workflow deploy is waiting for your approval: Ship it?. Approve or decline it in the desktop app.",
        ),
        (
            {"type": "workflow_run_finished", "workflow_id": "deploy", "run_id": "run9", "status": "failed"},
            "Workflow deploy finished: failed (run run9).",
        ),
    ],
)
def test_a_notice_event_becomes_one_line(payload, expected):
    after = reduce_stream_event(_running_state(), {**payload, "thread_id": "thread-1"})

    assert _notices(after) == [expected]
    assert after.diagnostics == ()


@pytest.mark.parametrize(
    "payload",
    [
        # The /auth set reply already said it.
        {"type": "auth_prompt_resolved", "prompt_id": "p1", "status": "active", "via": "command"},
        # The user dismissed it here.
        {"type": "auth_prompt_cancelled", "prompt_id": "p1", "reason": "cancelled"},
        # An unattended run that went fine.
        {"type": "workflow_run_finished", "workflow_id": "deploy", "run_id": "r", "status": "ok"},
    ],
)
def test_a_notice_event_with_nothing_new_to_say_shows_nothing(payload):
    after = reduce_stream_event(_running_state(), {**payload, "thread_id": "thread-1"})

    assert _notices(after) == []


def test_an_announcement_that_arrives_twice_is_shown_once():
    # The turn's own stream and the autonomous bus both carry auth_prompt.
    announcement = {
        "type": "auth_prompt",
        "thread_id": "thread-1",
        "prompt_id": "p1",
        "announce_id": "a1",
        "display_name": "GitHub",
        "command_line": "/auth set K7Q2 <token>",
    }
    state = reduce_stream_event(_running_state(), announcement)
    state = reduce_stream_event(state, dict(announcement))

    assert len(_notices(state)) == 1

    # A re-announcement (new announce_id) is a new line.
    state = reduce_stream_event(state, {**announcement, "announce_id": "a2"})
    assert len(_notices(state)) == 2


def test_a_replay_shows_an_error_where_it_happened_and_no_diagnostics():
    """A resize or /redraw replays the stored state.

    The error from the first turn stays with that turn; nothing from the
    session's error or diagnostic lists lands below the latest answer.
    """

    output = CapturedRenderOutput()
    renderer = _rich_renderer(output)
    renderer.start_turn("first question", thread_id="thread-1", now=0.0)
    renderer.render_events(
        [
            {"type": "response", "content": "Partial answer."},
            {"type": "error", "code": "provider_error", "content": "Upstream failed."},
            {"type": "brand_new_event"},
            {"type": "done", "tool_call_count": 0},
        ],
        now=1.0,
    )
    renderer.start_turn("second question", thread_id="thread-1", now=2.0)
    renderer.render_events(
        [{"type": "response", "content": "Latest answer."}, {"type": "done"}],
        now=3.0,
    )
    assert renderer.state.diagnostics  # the unknown event was recorded live

    replay_output = CapturedRenderOutput()
    replay = _rich_renderer(replay_output)
    replay.reset_state(renderer.state)
    replay.render_state()
    replayed = replay_output.stdout_text + replay_output.stderr_text

    assert replayed.count("Upstream failed.") == 1
    assert (
        replayed.index("first question")
        < replayed.index("Upstream failed.")
        < replayed.index("second question")
        < replayed.index("Latest answer.")
    )
    assert "Diagnostic:" not in replayed


STOPPED_TURN = [
    {"type": "response", "content": "Partial answer."},
    {"type": "tool_call", "id": "t1", "name": "bash_execute", "args": {}},
    {"type": "error", "code": "cancelled", "content": "Operation was cancelled."},
    {"type": "done", "tool_call_count": 1},
]


def test_a_stopped_turn_says_so_once_and_is_not_an_error():
    """A stop is the user's own request.

    It used to print the backend's "Operation was cancelled." three ways at
    once: inside the reply under a rule, again as an ``Error:`` line, and as
    the status bar's error notice.
    """

    output = CapturedRenderOutput()
    renderer = _rich_renderer(output)
    renderer.start_turn("first question", thread_id="thread-1", now=0.0)
    renderer.render_events(STOPPED_TURN, now=1.0)
    live = output.stdout_text + output.stderr_text

    assert live.count("Stopped.") == 1
    assert "Operation was cancelled" not in live
    assert "Error" not in live
    assert output.stderr_text == ""
    # One marker line under the reply, not a headed "System" block.
    assert "System" not in live
    (marker_line,) = [line for line in live.splitlines() if "Stopped." in line]
    assert marker_line.split()[1:] == ["Stopped."]
    assert live.index("Partial answer.") < live.index("cancelled") < live.index("Stopped.")
    # Nothing for the status bar to show as a failure either.
    assert renderer.state.errors == ()
    assert renderer.state.last_turn_outcome == "cancelled"

    replay_output = CapturedRenderOutput()
    replay = _rich_renderer(replay_output)
    replay.reset_state(renderer.state)
    replay.render_state()
    replayed = replay_output.stdout_text + replay_output.stderr_text

    assert replayed.count("Stopped.") == 1
    assert "Operation was cancelled" not in replayed
    assert "Error" not in replayed
    assert "System" not in replayed


def test_a_turn_stopped_before_it_said_anything_still_shows_the_stop():
    output = CapturedRenderOutput()
    renderer = _rich_renderer(output)
    renderer.start_turn("first question", thread_id="thread-1", now=0.0)
    renderer.render_events(STOPPED_TURN[2:], now=1.0)
    live = output.stdout_text + output.stderr_text

    assert live.count("Stopped.") == 1
    assert "Error" not in live


def test_a_failed_turn_still_reports_its_error():
    output = CapturedRenderOutput()
    renderer = _rich_renderer(output)
    renderer.start_turn("first question", thread_id="thread-1", now=0.0)
    renderer.render_events(
        [
            {"type": "response", "content": "Partial answer."},
            {"type": "error", "code": "provider_error", "content": "Upstream failed."},
            {"type": "done", "tool_call_count": 0},
        ],
        now=1.0,
    )

    assert "Error: Upstream failed." in output.stderr_text
    assert "Stopped." not in output.stdout_text + output.stderr_text
    assert [error.code for error in renderer.state.errors] == ["provider_error"]
    assert renderer.state.last_turn_outcome == "error"
