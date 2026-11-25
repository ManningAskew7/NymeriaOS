"""The CLI knows the running turn's sub-turn queue events.

A background job finishing mid-turn queues a completion prompt; the turn
absorbs it at the next tool boundary and its stream carries ``turn_halted``
then ``prompt_injected``. The CLI normalizer did not know those (nor the
other three queue transitions), so each surfaced as "Diagnostic: Unknown
stream event type" in the transcript. Now they are known: bookkeeping stays
silent, an absorbed non-user input gets a one-line marker, and a user message
the turn absorbed (typed mid-turn here or in another client) shows where it
landed, as a normal user message.
"""

from __future__ import annotations

import pytest
from cli_fixtures import CapturedRenderOutput, FakeTerminalCapabilities

from nymeria.triggers.cli.events import (
    PROMPT_QUEUE_EVENT_TYPES,
    DiagnosticEvent,
    PromptQueueEvent,
    normalize_stream_event,
)
from nymeria.triggers.cli.rendering.rich_repl import RichReplRenderer
from nymeria.triggers.cli.rendering.transcript import render_message_lines
from nymeria.triggers.cli.state import (
    AssistantMessage,
    SystemMessage,
    UserMessage,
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
        "prompt_ids": [p["prompt_id"] for p in prompts if p.get("prompt_id")],
        "prompts": list(prompts),
    }


def _shape(state):
    """The transcript as (role, text) pairs, for order assertions."""
    return [(message.role, message.content) for message in state.messages]


@pytest.mark.parametrize("event_type", sorted(PROMPT_QUEUE_EVENT_TYPES))
def test_queue_events_normalize_to_a_known_event(event_type):
    event = normalize_stream_event({"type": event_type, "count": 2})

    assert isinstance(event, PromptQueueEvent)
    assert not isinstance(event, DiagnosticEvent)
    assert event.kind == event_type
    assert event.count == 2


def test_queue_events_carry_the_ids_that_tie_a_request_to_its_batch():
    queued = normalize_stream_event({"type": "prompt_queued", "prompt_id": "p1"})
    injected = normalize_stream_event(
        _injected(
            {"prompt_id": "p1", "source": "user", "text": "one"},
            {"prompt_id": "p2", "source": "user", "text": "two"},
        )
    )

    assert isinstance(queued, PromptQueueEvent)
    assert queued.prompt_id == "p1"
    assert isinstance(injected, PromptQueueEvent)
    assert injected.prompt_ids == ("p1", "p2")


@pytest.mark.parametrize(
    "event_type", sorted(PROMPT_QUEUE_EVENT_TYPES - {"prompt_injected"})
)
def test_queue_bookkeeping_changes_nothing_visible(event_type):
    state = _running_state()

    after = reduce_stream_event(
        state,
        {"type": event_type, "thread_id": "thread-1", "count": 1, "prompt_id": "p1"},
        now=1.0,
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


def test_a_user_message_absorbed_mid_turn_lands_as_a_user_message():
    state = _running_state()
    state = reduce_stream_event(
        state, {"type": "response", "content": "Checking."}, now=0.5
    )

    state = reduce_stream_event(
        state,
        _injected(
            {"prompt_id": "p1", "source": "user", "text": "also check the logs"}
        ),
        now=1.0,
    )
    state = reduce_stream_event(
        state, {"type": "response", "content": "Logs too."}, now=1.5
    )

    # The reply after the message is a new assistant message, so a replay of
    # this state shows the same order the live stream did.
    assert _shape(state) == [
        ("user", "check the jobs"),
        ("assistant", "Checking."),
        ("user", "also check the logs"),
        ("assistant", "Logs too."),
    ]
    interrupted, resumed = (
        m for m in state.messages if isinstance(m, AssistantMessage)
    )
    assert interrupted.status == "complete"
    assert resumed.status == "streaming"
    assert state.current_assistant_id == resumed.id
    assert not [m for m in state.messages if isinstance(m, SystemMessage)]


def test_a_queued_request_already_on_screen_is_not_echoed_twice():
    # This turn's own request was queued behind another client's running turn:
    # start_turn already showed "check the jobs", so its injection must not
    # show it again. The other client's message in the same batch still lands.
    state = _running_state()
    state = reduce_stream_event(
        state, {"type": "prompt_queued", "prompt_id": "mine"}, now=0.5
    )

    state = reduce_stream_event(
        state,
        _injected(
            {"prompt_id": "mine", "source": "user", "text": "check the jobs"},
            {"prompt_id": "theirs", "source": "user", "text": "from the desktop"},
        ),
        now=1.0,
    )

    users = [m.content for m in state.messages if isinstance(m, UserMessage)]
    assert users == ["check the jobs", "from the desktop"]


def test_a_mixed_batch_keeps_its_order():
    state = _running_state()

    after = reduce_stream_event(
        state,
        _injected(
            {"prompt_id": "p1", "source": "user", "text": "also check the logs"},
            # An input with no text falls back to its source label.
            {"prompt_id": "p2", "source": "thread_reply", "source_label": "helper",
             "text": ""},
        ),
        now=1.0,
    )

    assert _shape(after)[-2:] == [
        ("user", "also check the logs"),
        ("system", "Picked up mid-turn: helper"),
    ]


def test_a_turn_that_ends_right_after_absorbing_a_message_adds_no_empty_reply():
    state = _running_state()
    state = reduce_stream_event(
        state, {"type": "response", "content": "Checking."}, now=0.5
    )
    state = reduce_stream_event(
        state,
        _injected({"prompt_id": "p1", "source": "user", "text": "never mind"}),
        now=1.0,
    )

    state = reduce_stream_event(state, {"type": "done"}, now=2.0)

    assert _shape(state) == [
        ("user", "check the jobs"),
        ("assistant", "Checking."),
        ("user", "never mind"),
    ]
    assert state.turn_status == "complete"
    assert state.messages[1].status == "complete"


def test_a_long_first_line_is_cut():
    state = _running_state()

    after = reduce_stream_event(
        state, _injected({"source": "trigger", "text": "x" * 500}), now=1.0
    )

    notice = [m for m in after.messages if isinstance(m, SystemMessage)][0]
    assert len(notice.content) <= 160
    assert notice.content.endswith("...")


def _rich_renderer(output: CapturedRenderOutput) -> RichReplRenderer:
    return RichReplRenderer(
        capabilities=FakeTerminalCapabilities(no_color=True),
        stdout=output.stdout,
        stderr=output.stderr,
        width=100,
    )


def test_the_rich_transcript_echoes_an_absorbed_message_where_it_landed():
    output = CapturedRenderOutput()
    renderer = _rich_renderer(output)
    renderer.start_turn("check the jobs", thread_id="thread-1", now=0.0)

    renderer.render_events(
        [
            {"type": "response", "content": "Checking the jobs.\n\n"},
            {"type": "turn_halted", "reason": "pending_prompts", "count": 1},
            _injected(
                {"prompt_id": "p1", "source": "user", "text": "also check the logs"}
            ),
            {"type": "response", "content": "Logs are clean."},
            {"type": "done", "tool_call_count": 0},
        ],
        now=1.0,
    )

    text = output.stdout_text
    # Composer-echo style, exactly once, between what came before and after.
    assert text.count("› also check the logs") == 1
    assert (
        text.index("› check the jobs")
        < text.index("Checking the jobs.")
        < text.index("› also check the logs")
        < text.index("Logs are clean.")
    )
    assert "Picked up mid-turn" not in text

    # A replay of the stored state (resize, /verbose) shows the same order.
    replay_output = CapturedRenderOutput()
    replay = _rich_renderer(replay_output)
    replay.reset_state(renderer.state)
    replay.render_state()
    replayed = replay_output.stdout_text
    assert replayed.count("› also check the logs") == 1
    assert (
        replayed.index("Checking the jobs.")
        < replayed.index("› also check the logs")
        < replayed.index("Logs are clean.")
    )


def test_the_rich_transcript_keeps_a_mixed_batch_in_order():
    output = CapturedRenderOutput()
    renderer = _rich_renderer(output)
    renderer.start_turn("check the jobs", thread_id="thread-1", now=0.0)

    renderer.render_event(
        _injected(
            {"prompt_id": "p1", "source": "background_bash", "text": _BG_TEXT},
            {"prompt_id": "p2", "source": "user", "text": "also check the logs"},
            {"prompt_id": "p3", "source": "thread_reply", "source_label": "helper",
             "text": ""},
        ),
        now=1.0,
    )

    text = output.stdout_text
    assert (
        text.index("Picked up mid-turn: Background bash job")
        < text.index("› also check the logs")
        < text.index("Picked up mid-turn: helper")
    )
