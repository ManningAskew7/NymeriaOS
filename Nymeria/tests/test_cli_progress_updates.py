"""The terminal client shows a progress update as labelled text, not reasoning.

A progress update is a note the model wrote for the user between tool calls
that the API returned as a thinking block holding a summary
(``thinking.display: "updates"``). The backend marks those thinking events and
history steps ``update: true``; the client shows them as response text that
opens with the label saying it is a summary, live and on reload alike.
"""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
from pathlib import Path

from cli_fixtures import CapturedRenderOutput, FakeTerminalCapabilities

from nymeria.triggers.cli.commands.clipboard import _response_text
from nymeria.triggers.cli.events import ThinkingEvent, normalize_stream_event
from nymeria.triggers.cli.history import cli_state_from_history
from nymeria.triggers.cli.rendering.oneshot import OneshotRenderer
from nymeria.triggers.cli.rendering.plain import PlainRenderer
from nymeria.triggers.cli.rendering.rich_repl import RichReplRenderer
from nymeria.triggers.cli.state import (
    AssistantMessage,
    ResponseStep,
    ThinkingStep,
    create_initial_state,
    reduce_stream_event,
    select_activity_phase,
    select_display_content,
    select_last_assistant_message,
    select_response_content,
    start_turn,
)
from nymeria.triggers.update_notes import UPDATE_NOTE_LABEL


def _run(events):
    state = start_turn(create_initial_state(thread_id="thread-1", now=0.0), "go", now=0.1)
    for offset, event in enumerate(events):
        state = reduce_stream_event(state, {**event, "thread_id": "thread-1"}, now=1.0 + offset)
    return state


def _steps(state) -> list[tuple[str, str, bool]]:
    assistant = select_last_assistant_message(state)
    assert isinstance(assistant, AssistantMessage)
    return [
        (step.type, getattr(step, "content", ""), bool(getattr(step, "update", False)))
        for step in assistant.steps
        if step.type != "tool_call"
    ]


def _update(text: str) -> dict:
    return {"type": "thinking", "content": text, "update": True}


def test_the_update_flag_is_read_off_the_thinking_event():
    marked = normalize_stream_event({"type": "thinking", "content": "x", "update": True})
    plain = normalize_stream_event({"type": "thinking", "content": "x"})

    assert isinstance(marked, ThinkingEvent) and marked.update is True
    assert isinstance(plain, ThinkingEvent) and plain.update is False


def test_update_deltas_build_one_labelled_text_step_and_no_reasoning():
    state = _run([_update("Found the ticket, "), _update("looking up its region next.")])

    assert _steps(state) == [
        ("response", UPDATE_NOTE_LABEL + "Found the ticket, looking up its region next.", True),
    ]
    # A note for the user is being written, so the client is typing, not thinking.
    assert select_activity_phase(state, now=2.5) == "typing"


def test_the_models_own_words_after_an_update_are_a_separate_unlabelled_step():
    state = _run([
        _update("Region found."),
        {"type": "response", "content": "All four checks "},
        {"type": "response", "content": "passed."},
    ])

    assert _steps(state) == [
        ("response", UPDATE_NOTE_LABEL + "Region found.", True),
        ("response", "All four checks passed.", False),
    ]


def test_an_update_after_response_text_starts_its_own_labelled_step():
    state = _run([
        {"type": "response", "content": "Starting."},
        _update("Ticket in hand."),
    ])

    assert _steps(state) == [
        ("response", "Starting.", False),
        ("response", UPDATE_NOTE_LABEL + "Ticket in hand.", True),
    ]


def test_each_update_between_tool_calls_is_labelled_once():
    state = _run([
        _update("Got the ticket."),
        {"type": "tool_call", "id": "c1", "name": "lookup_region", "args": {}},
        {"type": "tool_result", "id": "c1", "name": "lookup_region", "result": "ok"},
        _update("Got the "),
        _update("region."),
    ])

    assert _steps(state) == [
        ("response", UPDATE_NOTE_LABEL + "Got the ticket.", True),
        ("response", UPDATE_NOTE_LABEL + "Got the region.", True),
    ]


def test_an_empty_update_delta_adds_nothing():
    state = _run([_update("")])

    assistant = select_last_assistant_message(state)
    assert assistant is None or assistant.steps == ()


def test_unmarked_thinking_is_still_reasoning():
    state = _run([
        {"type": "thinking", "content": "Let me think. "},
        {"type": "thinking", "content": "Done.", "update": False},
        {"type": "response", "content": "Answer."},
    ])

    assistant = select_last_assistant_message(state)
    assert isinstance(assistant, AssistantMessage)
    assert isinstance(assistant.steps[0], ThinkingStep)
    assert assistant.steps[0].content == "Let me think. Done."
    assert _steps(state)[1:] == [("response", "Answer.", False)]
    assert UPDATE_NOTE_LABEL not in assistant.content


def test_a_reloaded_thread_reads_exactly_as_it_streamed():
    live = _run([
        {"type": "thinking", "content": "Plan the lookup."},
        _update("Got the ticket."),
        {"type": "tool_call", "id": "c1", "name": "lookup_region", "args": {}},
        {"type": "tool_result", "id": "c1", "name": "lookup_region", "result": "ok"},
        _update("Got the region."),
        {"type": "response", "content": "Done."},
    ])
    # The history endpoint's projection of the same turn.
    reloaded = cli_state_from_history(
        [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": "Done.",
                "steps": [
                    {"type": "thinking", "content": "Plan the lookup."},
                    {"type": "thinking", "content": "Got the ticket.", "update": True},
                    {"type": "tool_call", "id": "c1", "name": "lookup_region", "status": "success"},
                    {"type": "thinking", "content": "Got the region.", "update": True},
                    {"type": "response", "content": "Done."},
                ],
            },
        ],
        thread_id="thread-1",
    )

    assert _steps(reloaded) == _steps(live)
    assert _steps(live) == [
        ("thinking", "Plan the lookup.", False),
        ("response", UPDATE_NOTE_LABEL + "Got the ticket.", True),
        ("response", UPDATE_NOTE_LABEL + "Got the region.", True),
        ("response", "Done.", False),
    ]


def test_a_history_step_marked_update_false_or_empty_is_not_an_update():
    reloaded = cli_state_from_history(
        [
            {
                "role": "assistant",
                "content": "",
                "steps": [
                    {"type": "thinking", "content": "Reasoning.", "update": False},
                    {"type": "thinking", "content": "", "update": True},
                ],
            },
        ],
        thread_id="thread-1",
    )

    assistant = select_last_assistant_message(reloaded)
    assert isinstance(assistant, AssistantMessage)
    assert [type(step) for step in assistant.steps] == [ThinkingStep]
    assert not any(isinstance(step, ResponseStep) for step in assistant.steps)


def _renderer(output: CapturedRenderOutput) -> RichReplRenderer:
    return RichReplRenderer(
        capabilities=FakeTerminalCapabilities(no_color=True),
        stdout=output.stdout,
        stderr=output.stderr,
        width=100,
    )


def test_the_terminal_prints_the_update_as_labelled_text_live_and_on_replay():
    output = CapturedRenderOutput()
    renderer = _renderer(output)
    renderer.start_turn("go", thread_id="thread-1", now=0.0)
    renderer.render_events(
        [
            _update("Got the ticket, checking the region."),
            {"type": "tool_call", "id": "c1", "name": "lookup_region", "args": {}},
            {"type": "tool_result", "id": "c1", "name": "lookup_region", "result": "ok"},
            {"type": "response", "content": "All checks passed."},
            {"type": "done", "tool_call_count": 1},
        ],
        now=1.0,
    )
    live = output.stdout_text

    replay_output = CapturedRenderOutput()
    replay = _renderer(replay_output)
    replay.reset_state(renderer.state)
    replay.render_state()

    for shown in (live, replay_output.stdout_text):
        assert shown.count("Update (summary):") == 1
        assert (
            shown.index("Update (summary):")
            < shown.index("Got the ticket, checking the region.")
            < shown.index("All checks passed.")
        )
        # The label's italic markers are markdown, never printed raw.
        assert "_Update" not in shown


# --- an update next to reply text, with no tool call between them -----------------

ADJACENT = [
    {"type": "response", "content": "Starting."},
    _update("Region "),
    _update("found."),
    {"type": "response", "content": "All four checks passed."},
    {"type": "done", "tool_call_count": 0},
]


def test_the_reply_is_the_models_own_words_and_leaves_updates_out():
    state = _run(ADJACENT[:-1])
    assistant = select_last_assistant_message(state)
    assert isinstance(assistant, AssistantMessage)

    # What history, /copy and "has the model answered" mean by the reply.
    assert select_response_content(assistant) == "Starting.All four checks passed."
    assert assistant.content == "Starting.All four checks passed."
    assert _response_text(assistant) == "Starting.All four checks passed."
    # What a live renderer streams: the update as its own paragraph.
    assert select_display_content(assistant) == (
        "Starting.\n\n" + UPDATE_NOTE_LABEL + "Region found.\n\nAll four checks passed."
    )


def test_streamed_display_text_only_ever_grows_at_its_end():
    # A live renderer prints the difference between two reads.
    state = start_turn(create_initial_state(thread_id="thread-1", now=0.0), "go", now=0.1)
    seen = ""
    for offset, event in enumerate(ADJACENT[:-1]):
        state = reduce_stream_event(state, {**event, "thread_id": "thread-1"}, now=1.0 + offset)
        assistant = select_last_assistant_message(state)
        assert isinstance(assistant, AssistantMessage)
        now_shown = select_display_content(assistant)
        assert now_shown.startswith(seen)
        seen = now_shown


def test_an_update_and_the_reply_beside_it_print_as_separate_paragraphs_live_and_on_replay():
    output = CapturedRenderOutput()
    renderer = _renderer(output)
    renderer.start_turn("go", thread_id="thread-1", now=0.0)
    renderer.render_events(ADJACENT, now=1.0)

    replay_output = CapturedRenderOutput()
    replay = _renderer(replay_output)
    replay.reset_state(renderer.state)
    replay.render_state()

    for shown in (output.stdout_text, replay_output.stdout_text):
        lines = [line.strip() for line in shown.splitlines()]
        assert any(line.endswith("Starting.") for line in lines)
        assert any(line == "Update (summary): Region found." for line in lines)
        assert any(line.endswith("All four checks passed.") and "found" not in line for line in lines)


def test_the_plain_renderer_keeps_the_update_in_its_own_paragraph():
    stdout, stderr = io.StringIO(), io.StringIO()
    renderer = PlainRenderer(stdout=stdout, stderr=stderr)
    renderer.start_turn("go", thread_id="thread-1", now=0.0)
    renderer.render_events(ADJACENT, now=1.0)

    assert (
        "Starting.\n\n" + UPDATE_NOTE_LABEL + "Region found.\n\nAll four checks passed."
    ) in stdout.getvalue()


def test_a_final_answer_that_only_the_completion_event_carries_still_shows_after_an_update():
    # The autonomous feed: the update deltas arrived, the reply's did not.
    state = create_initial_state(thread_id="thread-1", user_id="alice", now=0.0)
    for offset, event in enumerate([
        {"type": "task_started", "task_id": "todo-1"},
        _update("Checking."),
        {"type": "task_completed", "task_id": "todo-1", "content": "Final answer."},
    ]):
        state = reduce_stream_event(state, {**event, "thread_id": "thread-1"}, now=1.0 + offset)

    assert _steps(state) == [
        ("response", UPDATE_NOTE_LABEL + "Checking.", True),
        ("response", "Final answer.", False),
    ]


def test_reducing_an_update_keeps_the_agent_harness_out_of_the_thin_client():
    # A subprocess, because another test in this session has already imported
    # the heavy modules. The label used to live in sse_consumer, whose import
    # costs httpx and langchain on the render path of every update.
    code = (
        "import sys\n"
        "from nymeria.triggers.cli.state import create_initial_state, reduce_stream_event, start_turn\n"
        "from nymeria.triggers.cli.history import cli_state_from_history\n"
        "state = start_turn(create_initial_state(thread_id='t', now=0.0), 'go', now=0.1)\n"
        "state = reduce_stream_event(state, {'type': 'thinking', 'content': 'x', 'update': True, 'thread_id': 't'}, now=1.0)\n"
        "cli_state_from_history([{'role': 'assistant', 'content': '', 'steps': [{'type': 'thinking', 'content': 'x', 'update': True}]}], thread_id='t')\n"
        "heavy = [m for m in ('nymeria.triggers.sse_consumer', 'langchain_core', 'httpx') if m in sys.modules]\n"
        "print('HEAVY=' + ','.join(heavy))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert "HEAVY=\n" in result.stdout.replace("\r\n", "\n"), result.stdout


def test_the_chat_apps_and_the_terminal_share_one_label():
    from nymeria.triggers import sse_consumer

    assert sse_consumer.UPDATE_NOTE_LABEL is UPDATE_NOTE_LABEL


# --- one-shot output (`nymeria -p`) -----------------------------------------------


def _oneshot(events, **kwargs) -> tuple[str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    renderer = OneshotRenderer(stdout=stdout, stderr=stderr, **kwargs)

    async def feed():
        for event in events:
            yield normalize_stream_event({**event, "thread_id": "thread-1"})

    assert asyncio.run(renderer.consume(feed())) is True
    return stdout.getvalue(), stderr.getvalue()


ONESHOT_TURN = [
    {"type": "thinking", "content": "Private reasoning."},
    _update("Got the "),
    _update("ticket."),
    {"type": "tool_call", "id": "c1", "name": "lookup_region", "args": {}},
    {"type": "tool_result", "id": "c1", "name": "lookup_region", "result": "ok"},
    _update("Got the region."),
    {"type": "response", "content": "All checks passed."},
    {"type": "done", "tool_call_count": 1},
]


def test_one_shot_output_prints_each_update_as_a_labelled_paragraph():
    stdout, stderr = _oneshot(ONESHOT_TURN)

    assert stdout == (
        UPDATE_NOTE_LABEL + "Got the ticket.\n\n"
        + UPDATE_NOTE_LABEL + "Got the region.\n\n"
        "All checks passed.\n"
    )
    assert stderr == ""


def test_one_shot_json_keeps_the_update_flag_and_leaves_reasoning_unflagged():
    stdout, _stderr = _oneshot(ONESHOT_TURN, output_format="json")
    thinking = [
        obj for obj in map(json.loads, stdout.splitlines()) if obj["type"] == "thinking"
    ]

    assert thinking == [
        {"type": "thinking", "content": "Private reasoning."},
        {"type": "thinking", "content": "Got the ", "update": True},
        {"type": "thinking", "content": "ticket.", "update": True},
        {"type": "thinking", "content": "Got the region.", "update": True},
    ]
