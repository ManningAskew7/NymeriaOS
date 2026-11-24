"""The CLI knows the running turn's sub-turn queue events.

A background job finishing mid-turn queues a completion prompt; the turn
absorbs it at the next tool boundary and its stream carries ``turn_halted``
then ``prompt_injected``. The CLI normalizer did not know those (nor the
other three queue transitions), so each surfaced as "Diagnostic: Unknown
stream event type" in the transcript. Now they are known: bookkeeping stays
silent, and an absorbed non-user input gets a one-line marker.
"""

from __future__ import annotations

import pytest

from nymeria.triggers.cli.events import (
    PROMPT_QUEUE_EVENT_TYPES,
    DiagnosticEvent,
    PromptQueueEvent,
    normalize_stream_event,
)
from nymeria.triggers.cli.rendering.transcript import render_message_lines
from nymeria.triggers.cli.state import (
    SystemMessage,
    create_initial_state,
    reduce_stream_event,
    start_turn,
)

_BG_TEXT = (
    "[Background bash job e60d0c0e finished; exit_code=1]\n"
    "command: python tree_probe.py\ncwd: C:\\workspace"
)


def _running_state():
    state = create_initial_state(thread_id="thread-1", now=0.0)
    return start_turn(
        state,
        "check the jobs",
        now=0.1,
        user_message_id="user-1",
        assistant_message_id="assistant-1",
    )


def _injected(*prompts):
    return {
        "type": "prompt_injected",
        "thread_id": "thread-1",
        "batch_id": "b1",
        "count": len(prompts),
        "prompts": list(prompts),
    }


@pytest.mark.parametrize("event_type", sorted(PROMPT_QUEUE_EVENT_TYPES))
def test_queue_events_normalize_to_a_known_event(event_type):
    event = normalize_stream_event({"type": event_type, "count": 2})

    assert isinstance(event, PromptQueueEvent)
    assert not isinstance(event, DiagnosticEvent)
    assert event.kind == event_type
    assert event.count == 2


@pytest.mark.parametrize(
    "event_type", sorted(PROMPT_QUEUE_EVENT_TYPES - {"prompt_injected"})
)
def test_queue_bookkeeping_changes_nothing_visible(event_type):
    state = _running_state()

    after = reduce_stream_event(
        state, {"type": event_type, "thread_id": "thread-1", "count": 1}, now=1.0
    )

    assert after.diagnostics == state.diagnostics
    assert after.messages == state.messages


def test_an_absorbed_background_job_gets_one_marker_line():
    state = _running_state()

    after = reduce_stream_event(
        state,
        _injected(
            {"source": "background_bash", "source_label": "python tree_probe.py",
             "text": _BG_TEXT}
        ),
        now=1.0,
    )

    notices = [m for m in after.messages if isinstance(m, SystemMessage)]
    assert len(notices) == 1
    assert notices[0].kind == "queued_input"
    assert notices[0].content == (
        "Picked up mid-turn: Background bash job e60d0c0e finished; exit_code=1"
    )
    assert after.diagnostics == ()

    lines = render_message_lines(notices[0], width=100)
    assert len(lines) == 1
    assert "Picked up mid-turn: Background bash job e60d0c0e" in lines[0].text


def test_the_users_own_mid_turn_message_is_not_repeated():
    state = _running_state()

    after = reduce_stream_event(
        state,
        _injected(
            {"source": "user", "text": "also check the logs"},
            {"source": "thread_reply", "source_label": "helper", "text": ""},
        ),
        now=1.0,
    )

    notices = [m for m in after.messages if isinstance(m, SystemMessage)]
    # The user's message is skipped; an input with no text falls back to its
    # source label.
    assert [n.content for n in notices] == ["Picked up mid-turn: helper"]


def test_a_long_first_line_is_cut():
    state = _running_state()

    after = reduce_stream_event(
        state, _injected({"source": "trigger", "text": "x" * 500}), now=1.0
    )

    notice = [m for m in after.messages if isinstance(m, SystemMessage)][0]
    assert len(notice.content) <= 160
    assert notice.content.endswith("...")
