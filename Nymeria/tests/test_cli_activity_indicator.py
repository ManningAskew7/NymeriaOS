from __future__ import annotations

from cli_fixtures import FakeTerminalCapabilities

from nymeria.triggers.cli.rendering.indicator import (
    ASCII_FRAMES,
    LABEL_SEGMENT_WIDTH,
    NO_ANIMATION_FRAMES,
    PHASE_LABELS,
    UNICODE_FRAMES,
    ActivityIndicator,
    ActivityState,
    activity_state_from_ui_state,
    spinner_frames,
)
from nymeria.triggers.cli.state import (
    create_initial_state,
    reduce_stream_event,
    start_turn,
)


def test_phase_labels_match_desktop_text_with_ellipses() -> None:
    # "finalizing" is CLI-only (the desktop hides its indicator during
    # typing, so it has no post-stream label to show).
    assert PHASE_LABELS == {
        "processing": "Processing...",
        "thinking": "Thinking...",
        "typing": "Streaming...",
        "formulating": "Formulating...",
        "finalizing": "Finalizing...",
        "compacting": "Compacting...",
        "processing_results": "Processing results...",
        "waiting": "Waiting...",
    }


def test_quiet_processing_becomes_formulating_but_thinking_sticks() -> None:
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)

    assert activity_state_from_ui_state(state, now=1.9).phase == "processing"
    assert activity_state_from_ui_state(state, now=2.01).phase == "formulating"

    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "private chain of thought"},
        now=3.0,
    )

    # Thinking is sticky: the label must hold through delta gaps (summarizer
    # pauses, provider hiccups) instead of flapping back to Formulating.
    assert activity_state_from_ui_state(state, now=3.9).phase == "thinking"
    assert activity_state_from_ui_state(state, now=4.01).phase == "thinking"
    assert activity_state_from_ui_state(state, now=30.0).phase == "thinking"


def test_quiet_typing_becomes_finalizing() -> None:
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "response", "content": "answer text"},
        now=2.0,
    )

    # Streaming stays honest through ordinary token gaps (boundary is 1.5s
    # of quiet)...
    assert activity_state_from_ui_state(state, now=3.4).phase == "typing"
    # ...but a longer quiet window (post-stream server work before the done
    # event) is labeled as finalizing instead of a stale "Streaming".
    assert activity_state_from_ui_state(state, now=3.6).phase == "finalizing"

    # A late chunk (mid-stream stall) flips straight back to typing.
    state = reduce_stream_event(
        state,
        {"type": "response", "content": "more"},
        now=4.0,
    )
    assert activity_state_from_ui_state(state, now=4.1).phase == "typing"

    # The done event finalizes the assistant: no indicator at all.
    state = reduce_stream_event(state, {"type": "done"}, now=5.0)
    assert activity_state_from_ui_state(state, now=5.01) is None


def test_finalizing_renders_on_indicator_but_not_in_plain_mode() -> None:
    from nymeria.triggers.cli.rendering.plain import activity_status_text

    caps = FakeTerminalCapabilities()
    indicator = ActivityIndicator()
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "response", "content": "answer"},
        now=2.0,
    )

    rendered = indicator.render_from_state(state, capabilities=caps, now=4.0)
    assert rendered is not None
    assert rendered.label == "Finalizing..."

    # Plain output suppresses typing AND its quiet finalizing variant: the
    # response text already streams to stdout.
    activity = activity_state_from_ui_state(state, now=4.0)
    assert activity_status_text(activity) == ""


def test_compacting_state_renders_compacting_label() -> None:
    caps = FakeTerminalCapabilities()
    indicator = ActivityIndicator()
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "compacting", "message": "Compacting context..."},
        now=1.1,
    )

    activity = activity_state_from_ui_state(state, now=1.2)
    rendered = indicator.render_from_state(state, capabilities=caps, now=1.2)

    assert activity is not None
    assert activity.phase == "compacting"
    assert rendered is not None
    assert rendered.phase == "compacting"
    assert rendered.label == "Compacting..."
    # The stock message only restates the label, so it is not shown twice.
    assert "Compacting context..." not in rendered.text
    assert rendered.text.count("Compacting") == 1


def _autonomous_run_compacting(now: float = 1.0):
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = reduce_stream_event(
        state,
        {"type": "task_started", "task_id": "todo-1", "todo_id": "todo-1"},
        now=now,
    )
    state = reduce_stream_event(
        state,
        {"type": "compacting", "message": "Compacting thread context..."},
        now=now + 0.1,
    )
    assert activity_state_from_ui_state(state, now=now + 0.2).phase == "compacting"
    return state


def test_failed_autonomous_run_after_compacting_leaves_no_compacting_status() -> None:
    # Dev report 2026-12-07: an autonomous TODO run compacted, then failed on a
    # provider error; the run ends on task_completed (no done, and a failed
    # compaction sends no compacted), and the status bar sat on
    # "Compacting... 15m53s" with the backend idle.
    state = _autonomous_run_compacting()
    state = reduce_stream_event(
        state,
        {
            "type": "task_completed",
            "task_id": "todo-1",
            "error": True,
            "error_message": "Error code: 403 - permission_error",
        },
        now=2.0,
    )

    assert state.is_compacting is False
    assert activity_state_from_ui_state(state, now=900.0) is None


def test_successful_autonomous_run_after_compacting_leaves_no_compacting_status() -> None:
    state = _autonomous_run_compacting()
    state = reduce_stream_event(
        state,
        {"type": "task_completed", "task_id": "todo-1", "content": "Done."},
        now=2.0,
    )

    assert activity_state_from_ui_state(state, now=900.0) is None


def test_stream_error_after_compacting_ends_compacting_status() -> None:
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state, {"type": "compacting", "message": "Compacting..."}, now=1.1
    )
    state = reduce_stream_event(
        state,
        {"type": "error", "content": "An error occurred: 503", "code": "agent_runtime_error"},
        now=2.0,
    )

    assert activity_state_from_ui_state(state, now=900.0) is None
    assert state.compacting_message == ""


def test_next_autonomous_run_starts_without_stale_compacting_status() -> None:
    state = _autonomous_run_compacting()
    state = reduce_stream_event(
        state,
        {"type": "task_started", "task_id": "todo-2", "todo_id": "todo-2"},
        now=5.0,
    )

    activity = activity_state_from_ui_state(state, now=5.1)
    assert activity is not None
    assert activity.phase == "processing"


def test_model_output_after_failed_compaction_shows_streaming_not_compacting() -> None:
    # A compaction that fails at a turn's start sends no compacted event and
    # the turn carries on: its first response chunk proves compaction ended.
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state, {"type": "compacting", "message": "Compacting..."}, now=1.1
    )
    state = reduce_stream_event(
        state, {"type": "response", "content": "Here is"}, now=2.0
    )
    assert activity_state_from_ui_state(state, now=2.1).phase == "typing"

    state = start_turn(state, "again", now=3.0)
    state = reduce_stream_event(
        state, {"type": "compacting", "message": "Compacting..."}, now=3.1
    )
    state = reduce_stream_event(
        state,
        {"type": "tool_call", "tool_call_id": "c1", "name": "bash_execute", "arguments": {}},
        now=4.0,
    )
    activity = activity_state_from_ui_state(state, now=4.1)
    assert activity is not None
    assert activity.phase != "compacting"


def test_thinking_after_failed_compaction_shows_thinking_not_compacting() -> None:
    # A long reasoning phase after a failed pre-turn compaction must read as
    # thinking, not as a compaction that is still running.
    state = _autonomous_run_compacting()
    state = reduce_stream_event(
        state, {"type": "thinking", "content": "..."}, now=1.5
    )

    assert activity_state_from_ui_state(state, now=60.0).phase == "thinking"


def test_new_turn_starts_without_stale_compacting_status() -> None:
    # A stale flag (its ending event lost, e.g. in a firehose reconnect gap)
    # must not label the user's next turn "Compacting...".
    state = _autonomous_run_compacting()
    state = start_turn(state, "hello", now=5.0)

    assert activity_state_from_ui_state(state, now=5.1).phase == "processing"


def test_compacting_status_holds_until_compaction_ends() -> None:
    state = _autonomous_run_compacting()

    assert activity_state_from_ui_state(state, now=300.0).phase == "compacting"


def test_typing_phase_renders_animated_streaming_indicator() -> None:
    caps = FakeTerminalCapabilities()
    indicator = ActivityIndicator()
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "response", "content": "Hello"},
        now=1.1,
    )

    activity = activity_state_from_ui_state(state, now=1.2)
    rendered = indicator.render_from_state(state, capabilities=caps, now=1.2)

    assert activity is not None
    assert activity.phase == "typing"
    assert rendered is not None
    assert rendered.phase == "typing"
    assert rendered.label == "Streaming..."
    assert rendered.frame in UNICODE_FRAMES


def test_queued_state_renders_waiting_without_thinking_content() -> None:
    caps = FakeTerminalCapabilities()
    indicator = ActivityIndicator()
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "do not show this"},
        now=1.1,
    )
    state = reduce_stream_event(
        state,
        {"type": "queued", "holder": "worker-1"},
        now=1.2,
    )

    rendered = indicator.render_from_state(state, capabilities=caps, now=1.3)

    assert rendered is not None
    assert rendered.phase == "waiting"
    assert rendered.label == "Waiting..."
    assert "thread lock: worker-1" in rendered.text
    assert "do not show this" not in rendered.text


def test_running_tool_detail_shows_args_preview_and_elapsed() -> None:
    # The footer mirrors the transcript tool row (which prints the same args
    # on completion): name(args preview) plus a whole-second live clock.
    caps = FakeTerminalCapabilities(supports_unicode=False)
    indicator = ActivityIndicator()
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "use a tool", now=1.0)
    state = reduce_stream_event(
        state,
        {
            "type": "tool_call",
            "id": "call-1",
            "name": "search_memory",
            "args": {"query": "project status"},
        },
        now=1.1,
    )

    rendered = indicator.render_from_state(state, capabilities=caps, now=3.2)

    assert rendered is not None
    assert rendered.phase == "waiting"
    assert rendered.detail == 'search_memory(query="project status") 2s'
    assert rendered.frame in ASCII_FRAMES


def test_spinner_frames_follow_unicode_ascii_and_off_capabilities() -> None:
    unicode_caps = FakeTerminalCapabilities()
    ascii_caps = FakeTerminalCapabilities(supports_unicode=False)
    off_caps = FakeTerminalCapabilities(supports_animation=False)

    assert spinner_frames(unicode_caps) == UNICODE_FRAMES
    assert spinner_frames(ascii_caps) == ASCII_FRAMES
    assert spinner_frames(off_caps) == NO_ANIMATION_FRAMES


def test_spinner_ticks_independently_from_activity_changes() -> None:
    caps = FakeTerminalCapabilities(supports_unicode=False)
    indicator = ActivityIndicator(frame_interval_seconds=0.1)
    activity = ActivityState(phase="thinking", updated_at=0.0, active=True)

    first = indicator.render(activity, capabilities=caps, now=0.0)
    same_frame = indicator.render(activity, capabilities=caps, now=0.05)
    next_frame = indicator.render(activity, capabilities=caps, now=0.11)

    assert first is not None
    assert same_frame is not None
    assert next_frame is not None
    assert first.frame == "|"
    assert same_frame.frame == "|"
    assert next_frame.frame == "/"


def test_disabled_animation_keeps_label_without_spinner_noise() -> None:
    caps = FakeTerminalCapabilities(supports_animation=False)
    indicator = ActivityIndicator()
    activity = ActivityState(phase="processing", updated_at=0.0, active=True)

    rendered = indicator.render(activity, capabilities=caps, now=0.0)

    assert rendered is not None
    assert rendered.frame == ""
    assert rendered.text.startswith("Processing...")
    assert "|" not in rendered.text
    assert "/" not in rendered.text


def test_label_segment_is_stable_and_long_detail_truncates_to_width() -> None:
    caps = FakeTerminalCapabilities(supports_unicode=False, width=40)
    indicator = ActivityIndicator()
    thinking = ActivityState(phase="thinking", detail="x" * 100, active=True)
    results = ActivityState(phase="processing_results", detail="x" * 100, active=True)

    thinking_render = indicator.render(thinking, capabilities=caps, width=40, now=0.0)
    results_render = indicator.render(results, capabilities=caps, width=40, now=0.0)

    assert thinking_render is not None
    assert results_render is not None
    assert len(thinking_render.label_segment) == LABEL_SEGMENT_WIDTH
    assert len(results_render.label_segment) == LABEL_SEGMENT_WIDTH
    assert len(thinking_render.text) == 40
    assert len(results_render.text) == 40
    assert thinking_render.text.endswith("...")
    assert results_render.text.endswith("...")


def test_llm_call_started_reasoning_suppresses_the_formulating_guess() -> None:
    """The Formulating guess exists for output the client cannot see
    (invisible tool-call argument streaming). A reasoning-enabled call's
    thinking streams VISIBLY when it starts, so its quiet TTFT window is
    genuine waiting: honest "Processing..." holds however long it takes,
    and "Thinking..." appears only on real thinking deltas."""
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "llm_call_started", "reasoning": True, "model": "claude-test"},
        now=1.5,
    )

    assert activity_state_from_ui_state(state, now=1.9).phase == "processing"
    assert activity_state_from_ui_state(state, now=2.5).phase == "processing"
    assert activity_state_from_ui_state(state, now=30.0).phase == "processing"

    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "real reasoning tokens"},
        now=31.0,
    )
    assert activity_state_from_ui_state(state, now=31.1).phase == "thinking"

    # A non-reasoning call keeps the original Formulating guess: its first
    # output could be invisible tool-call arguments.
    state2 = create_initial_state(thread_id="thread-1", now=0.0)
    state2 = start_turn(state2, "hello", now=1.0)
    state2 = reduce_stream_event(
        state2,
        {"type": "llm_call_started", "reasoning": False, "model": "gpt-test"},
        now=1.5,
    )
    assert activity_state_from_ui_state(state2, now=1.9).phase == "processing"
    assert activity_state_from_ui_state(state2, now=3.0).phase == "formulating"


def test_silent_thinking_reads_thinking_until_something_arrives() -> None:
    """A model that sends its reasoning summary in one piece (Claude 5.6)
    opens with a ``thinking`` event that has no text. The label holds through
    the silence, the transcript gets no empty step, and evidence ends it."""
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "llm_call_started", "reasoning": True, "model": "claude-opus-5-6"},
        now=1.5,
    )
    assert activity_state_from_ui_state(state, now=2.0).phase == "processing"

    state = reduce_stream_event(state, {"type": "thinking", "content": ""}, now=2.5)
    assert activity_state_from_ui_state(state, now=2.6).phase == "thinking"
    assert activity_state_from_ui_state(state, now=62.5).phase == "thinking"
    assert state.messages[-1].steps == ()
    assert state.turn_status == "streaming"

    state = reduce_stream_event(
        state, {"type": "thinking", "content": "Ann sits second."}, now=63.0
    )
    assert [step.content for step in state.messages[-1].steps] == ["Ann sits second."]
    state = reduce_stream_event(state, {"type": "tool_call_delta"}, now=63.1)
    assert activity_state_from_ui_state(state, now=63.2).phase == "formulating"


def test_silent_thinking_after_reply_text_reads_thinking_again() -> None:
    """A second thinking block can follow a paragraph of the reply, which
    stays one step of the transcript."""
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(state, {"type": "response", "content": "First."}, now=2.0)
    state = reduce_stream_event(state, {"type": "thinking", "content": ""}, now=2.5)
    assert activity_state_from_ui_state(state, now=9.0).phase == "thinking"
    state = reduce_stream_event(state, {"type": "response", "content": " Second."}, now=10.0)
    assert [step.content for step in state.messages[-1].steps] == ["First. Second."]


def test_tool_call_delta_flips_thinking_to_formulating() -> None:
    """A reasoning turn that goes straight from thinking to writing a tool
    call (no visible response text) must read Thinking -> Formulating on
    the tool_call_delta evidence, immediately and without a Streaming
    phase in between; the tool_call event then takes over (waiting)."""
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "planning the tool call"},
        now=2.0,
    )
    assert activity_state_from_ui_state(state, now=2.5).phase == "thinking"

    state = reduce_stream_event(state, {"type": "tool_call_delta"}, now=3.0)
    # Immediate: evidence, not a quiet-time guess.
    assert activity_state_from_ui_state(state, now=3.1).phase == "formulating"
    # Long tool arguments (a big file write) stay honestly Formulating.
    assert activity_state_from_ui_state(state, now=20.0).phase == "formulating"

    state = reduce_stream_event(
        state,
        {"type": "tool_call", "id": "call-1", "name": "file_write", "args": {}},
        now=21.0,
    )
    assert activity_state_from_ui_state(state, now=21.1).phase == "waiting"


def test_tool_call_delta_beats_the_quiet_guess_from_processing() -> None:
    """On a non-reasoning call the tool_call_delta evidence flips
    Processing to Formulating at once, without waiting out the 1s quiet
    window."""
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(state, {"type": "tool_call_delta"}, now=1.3)
    assert activity_state_from_ui_state(state, now=1.4).phase == "formulating"


def test_llm_call_started_opens_a_fresh_processing_window_per_sub_turn() -> None:
    """Each sub-turn dispatch (context + tool results heading back to the
    provider) reopens honest "Processing...": the brief post-tool
    "Processing results..." yields at dispatch, the quiet clock restarts,
    and the agentic loop reads Processing -> Thinking -> Formulating ->
    tool -> Processing -> ... with real deltas driving each flip."""
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "tool please", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "tool_call", "id": "call-1", "name": "lookup", "args": {}},
        now=2.0,
    )
    state = reduce_stream_event(
        state,
        {"type": "tool_result", "id": "call-1", "name": "lookup", "result": "ok"},
        now=3.0,
    )
    # Between the tool result and the next dispatch: results in hand.
    assert activity_state_from_ui_state(state, now=3.2).phase == "processing_results"

    # Sub-turn call dispatches: fresh TTFT, honest Processing throughout
    # (reasoning call, so no Formulating guess however long it takes).
    state = reduce_stream_event(
        state,
        {"type": "llm_call_started", "reasoning": True, "model": "claude-test"},
        now=3.5,
    )
    assert activity_state_from_ui_state(state, now=4.0).phase == "processing"
    assert activity_state_from_ui_state(state, now=9.0).phase == "processing"

    state = reduce_stream_event(
        state,
        {"type": "thinking", "content": "reading the results"},
        now=9.5,
    )
    assert activity_state_from_ui_state(state, now=9.6).phase == "thinking"


def test_llm_call_started_restarts_the_quiet_clock_at_dispatch() -> None:
    """Slow backend prep before dispatch must not pre-burn the 1s guess
    window: a non-reasoning call dispatched 2.5s after submit still shows
    Processing for its first second in flight."""
    state = create_initial_state(thread_id="thread-1", now=0.0)
    state = start_turn(state, "hello", now=1.0)
    state = reduce_stream_event(
        state,
        {"type": "llm_call_started", "reasoning": False, "model": "gpt-test"},
        now=3.5,
    )
    assert activity_state_from_ui_state(state, now=4.0).phase == "processing"
    assert activity_state_from_ui_state(state, now=4.6).phase == "formulating"
