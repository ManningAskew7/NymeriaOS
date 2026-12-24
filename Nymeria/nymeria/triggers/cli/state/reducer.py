"""Reducer for normalized CLI stream events."""

from __future__ import annotations

import copy
import time
import uuid
from dataclasses import replace
from pathlib import PurePath
from typing import Any

from ..events import (
    CompactingEvent,
    CompactedEvent,
    ContextAttachedEvent,
    ContextUsageEvent,
    DiagnosticEvent,
    FallbackHoldReclaimedEvent,
    ProviderFallbackEvent,
    ProviderRetryEvent,
    DispatchedEvent,
    DoneEvent,
    ErrorEvent,
    IterationLimitEvent,
    LLMCallStartedEvent,
    NormalizedEvent,
    PromptQueueEvent,
    QueuedEvent,
    ResponseEvent,
    StreamNoticeEvent,
    TaskCompletedEvent,
    TaskStartedEvent,
    ThinkingEvent,
    ToolCallDeltaEvent,
    ToolCallEvent,
    ToolReloadEvent,
    ToolResultEvent,
    TurnRewoundEvent,
    WorkspaceArtifactEvent,
    normalize_stream_event,
)
from .model import (
    AssistantActivityPhase,
    AssistantMessage,
    CLIUIState,
    CompactResult,
    DiagnosticNotice,
    ErrorNotice,
    MessageStatus,
    MessageStep,
    QueueState,
    ResponseStep,
    SessionTokenUsage,
    SystemMessage,
    ThinkingStep,
    ToolCallStatus,
    ToolCallStep,
    ToolReloadInfo,
    TranscriptMessage,
    UserMessage,
    WorkspaceArtifact,
)
from .selectors import (
    select_intermediate_content,
    select_response_content,
    select_tool_calls,
)

# Events that prove a compaction is no longer running. The backend sends
# `compacted` only when a compaction SUCCEEDS; a failed one sends nothing, so
# the phase must also end on whatever the turn does next. Before this, only
# `compacted` and `done` cleared it, and an autonomous run that failed after
# compacting ends on `task_completed` (no `done`), so "Compacting..." stayed
# on screen with its clock running, outranking every other phase, until the
# next interactive turn finished.
# - task_completed / error: the run ended (a terminal error, or a stop).
# - task_started: a new run holds the thread lock, so no compaction is live.
# - every model-activity event: each compaction site awaits the compaction
#   before its stream yields anything else, and the summary call runs outside
#   the graph drive, so it streams none of these.
# `start_turn` clears it too (a new turn either queues, whose waiting phase
# outranks this one, or holds the lock; a pre-turn compaction re-announces).
_COMPACTION_OVER_EVENTS = (
    TaskCompletedEvent,
    TaskStartedEvent,
    ErrorEvent,
    LLMCallStartedEvent,
    ThinkingEvent,
    ResponseEvent,
    ToolCallDeltaEvent,
    ToolCallEvent,
    ToolResultEvent,
)


def create_initial_state(
    *,
    thread_id: str | None = None,
    user_id: str = "default",
    now: float | None = None,
) -> CLIUIState:
    """Create an empty reducer state."""

    timestamp = _timestamp(now)
    return CLIUIState(thread_id=thread_id, user_id=user_id, updated_at=timestamp)


def start_turn(
    state: CLIUIState,
    message: str,
    *,
    thread_id: str | None = None,
    user_id: str | None = None,
    attachments: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None,
    now: float | None = None,
    user_message_id: str | None = None,
    assistant_message_id: str | None = None,
) -> CLIUIState:
    """Append a user message and empty streaming assistant turn."""

    timestamp = _timestamp(now)
    selected_thread_id = thread_id or state.thread_id
    selected_user_id = user_id or state.user_id
    user_message = UserMessage(
        id=user_message_id or _new_id("user"),
        content=message,
        attachments=tuple(copy.deepcopy(list(attachments or []))),
        timestamp=timestamp,
    )
    assistant_message = AssistantMessage(
        id=assistant_message_id or _new_id("assistant"),
        timestamp=timestamp,
        activity_updated_at=timestamp,
    )
    return replace(
        state,
        thread_id=selected_thread_id,
        user_id=selected_user_id,
        messages=state.messages + (user_message, assistant_message),
        turn_status="submitting",
        turn_started_at=timestamp,
        current_assistant_id=assistant_message.id,
        is_queued=False,
        queue=None,
        queued_request_ids=(),
        is_compacting=False,
        compacting_message="",
        active_tool_calls={},
        tool_call_delta_buffer="",
        updated_at=timestamp,
    )


def mark_cancelling(state: CLIUIState, *, now: float | None = None) -> CLIUIState:
    """Move the active turn into the cancelling lifecycle state."""

    timestamp = _timestamp(now)
    state = _update_running_tools(state, "cancelled", timestamp)
    return replace(
        state,
        turn_status="cancelling",
        is_queued=False,
        queue=None,
        updated_at=timestamp,
    )


def reduce_events(
    state: CLIUIState,
    events: list[Any] | tuple[Any, ...],
    *,
    now: float | None = None,
) -> CLIUIState:
    """Apply a sequence of normalized or raw stream events."""

    next_state = state
    timestamp = now
    for event in events:
        next_state = reduce_stream_event(next_state, event, now=timestamp)
    return next_state


def reduce_stream_event(
    state: CLIUIState,
    event: Any,
    *,
    now: float | None = None,
) -> CLIUIState:
    """Apply one normalized stream event to the immutable CLI state."""

    normalized = _normalize(event, default_thread_id=state.thread_id)
    timestamp = _timestamp(now)
    state = _with_event_thread(state, normalized, timestamp)
    if state.is_compacting and isinstance(normalized, _COMPACTION_OVER_EVENTS):
        state = replace(state, is_compacting=False, compacting_message="")

    if isinstance(normalized, QueuedEvent):
        return _reduce_queued(state, normalized, timestamp)
    if isinstance(normalized, LLMCallStartedEvent):
        return _reduce_llm_call_started(state, normalized, timestamp)
    if isinstance(normalized, ContextUsageEvent):
        return _reduce_context_usage(state, normalized, timestamp)
    if isinstance(normalized, ThinkingEvent):
        return _reduce_thinking(state, normalized, timestamp)
    if isinstance(normalized, ToolCallDeltaEvent):
        return _reduce_tool_call_delta(state, normalized, timestamp)
    if isinstance(normalized, ToolCallEvent):
        return _reduce_tool_call(state, normalized, timestamp)
    if isinstance(normalized, ToolResultEvent):
        return _reduce_tool_result(state, normalized, timestamp)
    if isinstance(normalized, WorkspaceArtifactEvent):
        return _reduce_workspace_artifact(state, normalized, timestamp)
    if isinstance(normalized, ResponseEvent):
        return _reduce_response(state, normalized, timestamp)
    if isinstance(normalized, CompactingEvent):
        return _reduce_compacting(state, normalized, timestamp)
    if isinstance(normalized, CompactedEvent):
        return _reduce_compacted(state, normalized, timestamp)
    if isinstance(normalized, ContextAttachedEvent):
        return _reduce_context_attached(state, normalized, timestamp)
    if isinstance(normalized, IterationLimitEvent):
        return _reduce_iteration_limit(state, normalized, timestamp)
    if isinstance(normalized, TurnRewoundEvent):
        return _reduce_turn_rewound(state, normalized, timestamp)
    if isinstance(normalized, TaskStartedEvent):
        return _reduce_task_started(state, normalized, timestamp)
    if isinstance(normalized, TaskCompletedEvent):
        return _reduce_task_completed(state, normalized, timestamp)
    if isinstance(normalized, ToolReloadEvent):
        return _reduce_tool_reload(state, normalized, timestamp)
    if isinstance(normalized, DispatchedEvent):
        return _reduce_dispatched(state, normalized, timestamp)
    if isinstance(normalized, ProviderFallbackEvent):
        return _reduce_provider_fallback(state, normalized, timestamp)
    if isinstance(normalized, FallbackHoldReclaimedEvent):
        return _reduce_fallback_hold_reclaimed(state, normalized, timestamp)
    if isinstance(normalized, ProviderRetryEvent):
        return _reduce_provider_retry(state, normalized, timestamp)
    if isinstance(normalized, ErrorEvent):
        return _reduce_error(state, normalized, timestamp)
    if isinstance(normalized, DoneEvent):
        return _reduce_done(state, normalized, timestamp)
    if isinstance(normalized, PromptQueueEvent):
        return _reduce_prompt_queue(state, normalized, timestamp)
    if isinstance(normalized, StreamNoticeEvent):
        return _reduce_stream_notice(state, normalized, timestamp)
    if isinstance(normalized, DiagnosticEvent):
        return _reduce_diagnostic(state, normalized, timestamp)

    return state


# Longest "Picked up mid-turn: ..." notice; the full text went to the model.
_QUEUED_INPUT_NOTICE_CHARS = 160


def _reduce_prompt_queue(
    state: CLIUIState,
    event: PromptQueueEvent,
    timestamp: float,
) -> CLIUIState:
    """Show what a running turn picked up mid-turn; the rest is bookkeeping.

    Only ``prompt_injected`` carries content, and each input lands in the
    transcript where the turn absorbed it. A user message (typed mid-turn in
    this terminal or in another client) becomes a normal user message; it was
    NOT shown when it was sent, because until this point the model had not
    read it. The one exception is the request of a stream that was itself
    queued (``prompt_queued`` recorded its id): ``start_turn`` already echoed
    that one. Every other input (a background job finishing, a thread reply,
    a hook nudge) gets a one-line marker. The remaining kinds change nothing
    visible; they used to surface as "Unknown stream event type" diagnostics.
    """
    if event.kind == "prompt_queued" and event.prompt_id:
        return replace(
            state,
            queued_request_ids=state.queued_request_ids + (event.prompt_id,),
            updated_at=timestamp,
        )
    if event.kind != "prompt_injected":
        return state
    absorbed: list[TranscriptMessage] = []
    for prompt in event.prompts:
        if str(prompt.get("source") or "") == "user":
            if str(prompt.get("prompt_id") or "") not in state.queued_request_ids:
                absorbed.append(
                    UserMessage(
                        id=_new_id("user"),
                        content=str(prompt.get("text") or ""),
                        timestamp=timestamp,
                    )
                )
            continue
        text = str(prompt.get("text") or "").strip()
        first_line = text.splitlines()[0].strip() if text else ""
        if first_line.startswith("[") and first_line.endswith("]"):
            first_line = first_line[1:-1].strip()
        summary = first_line or str(
            prompt.get("source_label") or prompt.get("source") or "queued input"
        )
        content = f"Picked up mid-turn: {summary}"
        if len(content) > _QUEUED_INPUT_NOTICE_CHARS:
            content = content[: _QUEUED_INPUT_NOTICE_CHARS - 3].rstrip() + "..."
        absorbed.append(
            SystemMessage(
                id=_new_id("system"),
                kind="queued_input",
                content=content,
                timestamp=timestamp,
                details={"source": str(prompt.get("source") or "")},
            )
        )
    if not absorbed:
        return state
    return replace(state, messages=state.messages + tuple(absorbed), updated_at=timestamp)


def _reduce_queued(
    state: CLIUIState,
    event: QueuedEvent,
    timestamp: float,
) -> CLIUIState:
    return replace(
        state,
        turn_status="queued",
        is_queued=True,
        queue=QueueState(
            message=event.message,
            holder=event.holder,
            held_seconds=event.held_seconds,
            updated_at=timestamp,
        ),
        updated_at=timestamp,
    )


def _reduce_context_usage(
    state: CLIUIState,
    event: ContextUsageEvent,
    timestamp: float,
) -> CLIUIState:
    """A model call ended: the context figures follow it, mid-turn.

    Folded INTO ``context_stats``, never replacing it: the event carries
    occupancy only, and what the end-of-turn stats alone know (the turn's
    token consumption, rate, cost, compaction count) stays until the next
    ``done`` replaces the whole dict. Session totals are accumulated there,
    from that ``done``, so nothing here can count a turn twice.

    A turn dispatched to another thread reports that thread's window.
    """
    if event.dispatched_to:
        return state
    used = event.usage.get("total_tokens")
    if isinstance(used, bool) or not isinstance(used, (int, float)) or used < 0:
        return state
    return replace(
        state,
        context_stats={**state.context_stats, **copy.deepcopy(event.usage)},
        updated_at=timestamp,
    )


def _reduce_llm_call_started(
    state: CLIUIState,
    event: LLMCallStartedEvent,
    timestamp: float,
) -> CLIUIState:
    """An LLM call just dispatched: a fresh TTFT window opens.

    Every call's pre-first-token wait reads honest "Processing..." from
    the moment of dispatch, at turn start AND at each post-tool sub-turn
    (the context window plus tool results are on their way back to the
    provider), with the quiet clock restarted at dispatch. The stamped
    reasoning flag makes ``select_activity_phase`` SUPPRESS the quiet-time
    "Formulating..." guess for a reasoning-enabled call: the server says
    when its thinking starts (text, or an empty ``thinking`` event before
    any), so quiet is genuine waiting and "Processing..." holds until then.
    """
    index = _last_assistant_index(state.messages)
    if index is None:
        return state
    message = state.messages[index]
    if not isinstance(message, AssistantMessage) or message.status != "streaming":
        return state
    return _replace_message(
        state,
        index,
        replace(
            message,
            activity_phase="processing",
            activity_updated_at=timestamp,
            llm_call_reasoning=event.reasoning,
        ),
        timestamp,
    )


def _reduce_thinking(
    state: CLIUIState,
    event: ThinkingEvent,
    timestamp: float,
) -> CLIUIState:
    if event.update:
        if not event.content:
            return state
        # Not reasoning: a note for the user, so it is shown as text.
        state = _ensure_streaming_assistant(state, timestamp, phase="typing")
        return _update_last_assistant(
            state,
            lambda message: _with_appended_update(message, event.content, timestamp),
            timestamp,
            turn_status="streaming",
        )
    state = _ensure_streaming_assistant(state, timestamp, phase="thinking")
    if not event.content:
        # The model is thinking and has sent no text yet (Claude 5.6 sends a
        # block's summary in one piece at its end): the status line says so,
        # and the transcript gets a step only when there is text for one.
        return replace(state, turn_status="streaming", updated_at=timestamp)
    return _update_last_assistant(
        state,
        lambda message: _with_appended_thinking(message, event.content, timestamp),
        timestamp,
        turn_status="streaming",
    )


def _reduce_tool_call_delta(
    state: CLIUIState,
    event: ToolCallDeltaEvent,
    timestamp: float,
) -> CLIUIState:
    # Direct evidence the model is now writing a tool call (the backend
    # emits one hint per LLM call at the first tool-argument chunk), so
    # "Formulating..." applies immediately: it ends a thinking stretch
    # without any Streaming in between, and beats the quiet-time guess.
    state = _ensure_streaming_assistant(state, timestamp, phase="formulating")
    return replace(
        state,
        turn_status="streaming",
        is_queued=False,
        queue=None,
        tool_call_delta_buffer=state.tool_call_delta_buffer + event.content,
        updated_at=timestamp,
    )


def _reduce_tool_call(
    state: CLIUIState,
    event: ToolCallEvent,
    timestamp: float,
) -> CLIUIState:
    state = _ensure_streaming_assistant(state, timestamp, phase="waiting")
    tool_id = event.id or _new_id(event.name or "tool")
    step = ToolCallStep(
        id=tool_id,
        name=event.name,
        arguments=copy.deepcopy(event.args),
        status="running",
        started_at=timestamp,
        updated_at=timestamp,
    )
    active = dict(state.active_tool_calls)
    active[tool_id] = step

    state = _update_last_assistant(
        state,
        lambda message: _with_tool_call(message, step, timestamp),
        timestamp,
        active_tool_calls=active,
        turn_status="streaming",
    )
    return replace(state, tool_call_delta_buffer="")


def _reduce_tool_result(
    state: CLIUIState,
    event: ToolResultEvent,
    timestamp: float,
) -> CLIUIState:
    state = _ensure_streaming_assistant(state, timestamp, phase="processing_results")
    tool_id = event.id or _find_running_tool_id_by_name(state, event.name)
    tool_id = tool_id or _new_id(event.name or "tool-result")
    status = _normalize_tool_status(event.status)
    existing = state.active_tool_calls.get(tool_id)
    step = ToolCallStep(
        id=tool_id,
        name=event.name or (existing.name if existing else ""),
        arguments=copy.deepcopy(existing.arguments if existing else {}),
        result=copy.deepcopy(event.result),
        artifacts=existing.artifacts if existing else (),
        status=status,
        started_at=existing.started_at if existing else timestamp,
        updated_at=timestamp,
        ended_at=timestamp,
        duration_ms=event.duration_ms,
    )
    active = dict(state.active_tool_calls)
    active[tool_id] = step

    return _update_last_assistant(
        replace(state, active_tool_calls=active),
        lambda message: _with_tool_result(message, step, timestamp),
        timestamp,
        turn_status="streaming",
    )


def _reduce_workspace_artifact(
    state: CLIUIState,
    event: WorkspaceArtifactEvent,
    timestamp: float,
) -> CLIUIState:
    artifact = _artifact_from_event(event)
    artifacts = _merge_artifact(state.artifacts, artifact)
    tool_id = event.tool_call_id or _find_tool_id_by_name(state, event.tool_name)

    active = dict(state.active_tool_calls)
    if tool_id and tool_id in active:
        active[tool_id] = replace(
            active[tool_id],
            artifacts=_merge_artifact(active[tool_id].artifacts, artifact),
            updated_at=timestamp,
        )

    if tool_id:
        state = _update_last_assistant(
            replace(state, artifacts=artifacts, active_tool_calls=active),
            lambda message: _with_tool_artifact(
                message,
                tool_id,
                artifact,
                timestamp,
            ),
            timestamp,
        )
        return state

    return replace(state, artifacts=artifacts, updated_at=timestamp)


def _reduce_response(
    state: CLIUIState,
    event: ResponseEvent,
    timestamp: float,
) -> CLIUIState:
    state = _ensure_streaming_assistant(state, timestamp, phase="typing")
    return _update_last_assistant(
        state,
        lambda message: _with_appended_response(message, event.content, timestamp),
        timestamp,
        turn_status="streaming",
    )


def _reduce_compacting(
    state: CLIUIState,
    event: CompactingEvent,
    timestamp: float,
) -> CLIUIState:
    return replace(
        state,
        is_compacting=True,
        compacting_message=event.message,
        updated_at=timestamp,
    )


def _reduce_compacted(
    state: CLIUIState,
    event: CompactedEvent,
    timestamp: float,
) -> CLIUIState:
    notice = SystemMessage(
        id=_new_id("system"),
        kind="compaction_notice",
        content="Context compacted",
        context_summary=event.summary,
        messages_removed=event.messages_removed,
        auto_resumed=event.auto_resumed,
        timestamp=timestamp,
    )
    messages: tuple[TranscriptMessage, ...] = (notice,)
    current_assistant_id = None
    turn_status = "complete"
    if event.auto_resumed:
        assistant = AssistantMessage(
            id=_new_id("assistant"),
            timestamp=timestamp,
            activity_updated_at=timestamp,
        )
        messages = (notice, assistant)
        current_assistant_id = assistant.id
        turn_status = "streaming"

    return replace(
        state,
        messages=messages,
        turn_status=turn_status,
        current_assistant_id=current_assistant_id,
        is_queued=False,
        queue=None,
        is_compacting=False,
        compacting_message="",
        last_compact_result=CompactResult(
            summary=event.summary,
            messages_removed=event.messages_removed,
            auto_resumed=event.auto_resumed,
            timestamp=timestamp,
        ),
        active_tool_calls={},
        updated_at=timestamp,
    )


def _reduce_context_attached(
    state: CLIUIState,
    event: ContextAttachedEvent,
    timestamp: float,
) -> CLIUIState:
    messages = list(state.messages)
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, UserMessage):
            messages[index] = replace(message, context_summary=event.summary)
            break
    return replace(
        state,
        messages=tuple(messages),
        context_attached_message=event.summary,
        updated_at=timestamp,
    )


def _reduce_iteration_limit(
    state: CLIUIState,
    event: IterationLimitEvent,
    timestamp: float,
) -> CLIUIState:
    content = event.content or "Reached turn safety limit."
    notice = SystemMessage(
        id=_new_id("system"),
        kind="iteration_limit",
        content=content,
        timestamp=timestamp,
        details={
            "scope": event.scope,
            "reason": event.reason,
            "max_iterations": event.max_iterations,
            "tool_call_count": event.tool_call_count,
            "agent_name": event.agent_name,
            "repeated_tool_name": event.repeated_tool_name,
            "repeated_count": event.repeated_count,
        },
    )
    return replace(
        state,
        messages=state.messages + (notice,),
        updated_at=timestamp,
    )


def _reduce_turn_rewound(
    state: CLIUIState,
    event: TurnRewoundEvent,
    timestamp: float,
) -> CLIUIState:
    """Append the refusal-rewind notice, truncating only an interactive turn.

    The backend already removed the refused exchange from the checkpoint
    (backlog #105). For an INTERACTIVE turn we mirror that locally: cut from
    the last UserMessage onward (the whole refused exchange) then add the
    notice. For an AUTONOMOUS turn (TODO/trigger/dream, which the CLI reduces
    off the mirrored bus) there is no interactive UserMessage at the tail, so
    walking back for one would delete a PRIOR interactive exchange: we append
    the notice only and never truncate. The `autonomous` boundary check is
    belt-and-suspenders for the interactive path too. The refused prompt is
    restored to the composer by the runtime (interactive only), not here.
    """
    notice = SystemMessage(
        id=_new_id("system"),
        kind="turn_rewound",
        content=event.content or "The turn was rewound after a provider refusal.",
        timestamp=timestamp,
        details={
            "reason": event.reason,
            "removed": event.removed,
            "to_message_id": event.to_message_id,
            "model": event.model,
            "autonomous": event.autonomous,
        },
    )
    if event.autonomous:
        return replace(
            state,
            messages=state.messages + (notice,),
            updated_at=timestamp,
        )

    messages = list(state.messages)
    cut_index = len(messages)
    for i in range(len(messages) - 1, -1, -1):
        msg = messages[i]
        if isinstance(msg, UserMessage):
            cut_index = i
            # A queued-prompt batch paints consecutive UserMessages and the
            # server rewinds the whole run, so cut from the first of it.
            while cut_index > 0 and isinstance(
                messages[cut_index - 1], UserMessage
            ):
                cut_index -= 1
            break
        if isinstance(msg, SystemMessage) and msg.kind in (
            "autonomous",
            "turn_rewound",
        ):
            # An autonomous turn boundary, or a PRIOR rewind notice, before
            # any UserMessage: this tail is not the refused interactive
            # exchange. In particular a duplicated/replayed turn_rewound
            # must never walk past its own notice and delete the healthy
            # prior exchange (seq bookkeeping makes replay suffix-only
            # today; this keeps a future transport change non-destructive).
            break
        if not isinstance(msg, (AssistantMessage, SystemMessage)):
            # An unexpected message type between the tail and the user prompt:
            # stop rather than cut across it.
            break
    trimmed = messages[:cut_index]
    removed_assistant = any(
        isinstance(msg, AssistantMessage) for msg in messages[cut_index:]
    )
    new_current = state.current_assistant_id
    if removed_assistant:
        new_current = None
    return replace(
        state,
        messages=tuple(trimmed) + (notice,),
        current_assistant_id=new_current,
        updated_at=timestamp,
    )


def _reduce_task_started(
    state: CLIUIState,
    event: TaskStartedEvent,
    timestamp: float,
) -> CLIUIState:
    notice = SystemMessage(
        id=_new_id("system"),
        kind="autonomous",
        content=_autonomous_started_content(event),
        timestamp=timestamp,
        details={
            "task_id": event.task_id,
            "todo_id": event.todo_id,
            "source": event.source,
        },
    )
    assistant = AssistantMessage(
        id=_new_id("assistant"),
        timestamp=timestamp,
        activity_phase="processing",
        activity_updated_at=timestamp,
    )
    return replace(
        state,
        messages=state.messages + (notice, assistant),
        current_assistant_id=assistant.id,
        turn_status="streaming",
        turn_started_at=timestamp,
        is_queued=False,
        queue=None,
        active_tool_calls={},
        tool_call_delta_buffer="",
        updated_at=timestamp,
    )


def _reduce_task_completed(
    state: CLIUIState,
    event: TaskCompletedEvent,
    timestamp: float,
) -> CLIUIState:
    state = _ensure_streaming_assistant(state, timestamp, phase="typing")
    content = event.content or (
        f"Task failed: {event.error_message}" if event.error_message else ""
    )
    if content:
        state = _update_last_assistant(
            state,
            lambda message: _with_completion_content(message, content, timestamp),
            timestamp,
        )

    message_status: MessageStatus = "error" if event.error else "complete"
    state = _update_running_tools(state, "error" if event.error else "success", timestamp)
    errors = state.errors
    if event.error:
        errors = errors + (
            ErrorNotice(
                content=event.error_message or event.content or "Autonomous task failed.",
                code="autonomous_task_error",
                details={
                    "task_id": event.task_id,
                    "todo_id": event.todo_id,
                },
                timestamp=timestamp,
            ),
        )
    return _update_last_assistant(
        state,
        lambda message: _finalize_assistant(message, message_status),
        timestamp,
        turn_status="error" if event.error else "complete",
        is_queued=False,
        queue=None,
        active_tool_calls={},
        tool_call_delta_buffer="",
        errors=errors,
        **_turn_timing_updates(state, timestamp, "error" if event.error else "complete"),
    )


def _reduce_tool_reload(
    state: CLIUIState,
    event: ToolReloadEvent,
    timestamp: float,
) -> CLIUIState:
    info = ToolReloadInfo(
        tools=event.tools,
        ttl=event.ttl,
        ttl_seconds=event.ttl_seconds,
        source=event.source,
        skill_name=event.skill_name,
        reason=event.reason,
    )
    if _last_assistant_index(state.messages) is not None:
        return _update_last_assistant(
            state,
            lambda message: replace(message, tool_reload_info=info),
            timestamp,
        )

    notice = SystemMessage(
        id=_new_id("system"),
        kind="tool_reload",
        content="Tools reloaded",
        timestamp=timestamp,
        details={
            "tools": event.tools,
            "ttl": event.ttl,
            "ttl_seconds": event.ttl_seconds,
            "source": event.source,
            "skill_name": event.skill_name,
            "reason": event.reason,
        },
    )
    return replace(state, messages=state.messages + (notice,), updated_at=timestamp)


def _reduce_provider_fallback(
    state: CLIUIState,
    event: ProviderFallbackEvent,
    timestamp: float,
) -> CLIUIState:
    """One transcript line per applied model switch (any consent mode).

    The copy is the shared bot/CLI formatter (``sse_consumer``), fed from the
    NORMALIZED fields (``raw`` may still carry the API envelope with a nested
    ``data``), so every text surface renders an applied swap identically
    (refusal vs transport, hold phrase, the superseded-output clause on a
    mid-stream rewind)."""
    from ...sse_consumer import format_provider_fallback_message

    content = format_provider_fallback_message({
        "from_model": event.from_model,
        "to_model": event.to_model,
        "hold_seconds": event.hold_seconds,
        "permanent": event.permanent,
        "reason": event.reason,
        "http_status": event.http_status,
        "rewound": event.rewound,
    })
    notice = SystemMessage(
        id=_new_id("system"),
        kind="provider_status",
        content=content,
        timestamp=timestamp,
    )
    return replace(state, messages=state.messages + (notice,), updated_at=timestamp)


def _reduce_fallback_hold_reclaimed(
    state: CLIUIState,
    event: FallbackHoldReclaimedEvent,
    timestamp: float,
) -> CLIUIState:
    """One transcript line per primary reclaim (#439), in the shared bot/CLI
    copy (``sse_consumer``), fed from the NORMALIZED fields."""
    from ...sse_consumer import format_fallback_hold_reclaimed_message

    content = format_fallback_hold_reclaimed_message({
        "outcome": event.outcome,
        "from_model": event.from_model,
        "to_model": event.to_model,
        "expires_at": event.expires_at,
        "permanent": event.permanent,
    })
    notice = SystemMessage(
        id=_new_id("system"),
        kind="provider_status",
        content=content,
        timestamp=timestamp,
    )
    return replace(state, messages=state.messages + (notice,), updated_at=timestamp)


def _reduce_stream_notice(
    state: CLIUIState,
    event: StreamNoticeEvent,
    timestamp: float,
) -> CLIUIState:
    """One transcript line for a notice-style event; nothing for a silent one.

    An announcement that can arrive twice (its own stream and the autonomous
    bus) carries a ``dedupe_key`` and is shown once.
    """

    if not event.content:
        return state
    message_id = f"notice:{event.dedupe_key}" if event.dedupe_key else _new_id("system")
    if event.dedupe_key and any(message.id == message_id for message in state.messages):
        return state
    notice = SystemMessage(
        id=message_id,
        kind="provider_status",
        content=event.content,
        timestamp=timestamp,
    )
    return replace(state, messages=state.messages + (notice,), updated_at=timestamp)


def _reduce_provider_retry(
    state: CLIUIState,
    event: ProviderRetryEvent,
    timestamp: float,
) -> CLIUIState:
    model = event.model or "the model"
    attempt = f" ({event.attempt}/{event.max_retries})" if event.attempt else ""
    detail = event.reason or "transient provider error"
    notice = SystemMessage(
        id=_new_id("system"),
        kind="provider_status",
        content=f"Retrying {model}{attempt}: {detail}.",
        timestamp=timestamp,
    )
    return replace(state, messages=state.messages + (notice,), updated_at=timestamp)


def _reduce_dispatched(
    state: CLIUIState,
    event: DispatchedEvent,
    timestamp: float,
) -> CLIUIState:
    title = event.title or event.target_thread_id or "thread"
    short_id = event.target_thread_id[:8] if event.target_thread_id else ""
    suffix = f" ({short_id})" if short_id and short_id != title else ""
    dispatch_info = {
        "content": f"Response from {title}{suffix}",
        "thread_id": event.target_thread_id,
        "title": event.title,
        "original_thread_id": event.original_thread_id,
        "matched_ref": event.matched_ref,
    }
    return _update_last_assistant(
        state,
        lambda assistant: replace(
            assistant,
            dispatch_info={
                **assistant.dispatch_info,
                **dispatch_info,
            },
        ),
        timestamp,
    )


def _reduce_error(
    state: CLIUIState,
    event: ErrorEvent,
    timestamp: float,
) -> CLIUIState:
    state = _ensure_streaming_assistant(state, timestamp, phase="processing")
    if event.code == "cancelled":
        return _reduce_turn_stopped(state, timestamp)
    notice = ErrorNotice(
        content=event.content,
        code=event.code,
        details=copy.deepcopy(event.details),
        timestamp=timestamp,
    )
    content = event.content or "Unknown error"
    # A real stream error may be the last event the stream ever yields, so
    # timing closes here.
    state = _update_last_assistant(
        state,
        lambda message: _with_error_response(message, content, timestamp, "error"),
        timestamp,
        turn_status="error",
        errors=state.errors + (notice,),
        is_queued=False,
        queue=None,
        **_turn_timing_updates(state, timestamp, "error"),
    )
    return state


def _reduce_turn_stopped(state: CLIUIState, timestamp: float) -> CLIUIState:
    """A stop reached the turn: mark where it ended.

    The backend reports it as an error with code ``cancelled``, but a stop is
    the user's own request, not a failure. It is therefore kept out of
    ``state.errors`` (which the renderers print as ``Error: ...`` and the
    status bar shows as a failed turn) and out of the reply text; one marker
    in the transcript says the turn was stopped, live and on replay.

    Not terminal: the ``done`` that follows closes the turn and its timing
    (``_reduce_done`` reads the ``cancelling`` status left here).
    """

    state = _update_running_tools(state, "cancelled", timestamp)
    state = _update_last_assistant(
        state,
        lambda message: replace(message, status="complete"),
        timestamp,
        turn_status="cancelling",
        is_queued=False,
        queue=None,
    )
    marker = SystemMessage(
        id=_new_id("system"),
        kind="turn_stopped",
        content="Stopped.",
        timestamp=timestamp,
    )
    return replace(state, messages=state.messages + (marker,), updated_at=timestamp)


def _turn_timing_updates(
    state: CLIUIState,
    timestamp: float,
    outcome: str,
) -> dict[str, Any]:
    """State updates closing out turn timing at a turn-ending event.

    Three cases:
    - The session saw the turn start: close timing with the real duration.
    - No start seen and no turn in flight (the redundant terminal event that
      trails a close, e.g. the done after a terminal error or after
      task_completed): keep the recorded values; the turn they describe was
      already closed and rendered.
    - No start seen but a turn WAS in flight (mid-turn viewer attach): a
      partial duration would be misleading, so the previous turn's duration
      is cleared rather than carried onto this turn's summary line. The
      outcome is still stamped so stats-derived summary segments can tell
      how the turn ended.
    """
    if state.turn_started_at is not None:
        return {
            "turn_started_at": None,
            "last_turn_duration_seconds": max(
                0.0, timestamp - state.turn_started_at
            ),
            "last_turn_outcome": outcome,
        }
    if state.turn_status in ("complete", "error"):
        return {}
    return {
        "last_turn_duration_seconds": None,
        "last_turn_outcome": outcome,
    }


def _reduce_done(
    state: CLIUIState,
    event: DoneEvent,
    timestamp: float,
) -> CLIUIState:
    if event.status == "cancelled":
        state = _update_running_tools(state, "cancelled", timestamp)

    is_dispatched = bool(event.dispatched_to)
    context_stats = (
        state.context_stats
        if is_dispatched
        else copy.deepcopy(event.context_stats)
        if event.context_stats
        else state.context_stats
    )
    active_model = state.active_model if is_dispatched else event.model or state.active_model
    turn_status = "error" if state.turn_status == "error" else "complete"
    message_status: MessageStatus = "error" if state.turn_status == "error" else "complete"

    session_usage = (
        state.session_usage
        if is_dispatched
        else _accumulate_session_usage(
            state.session_usage,
            context_stats,
            active_model,
        )
    )

    # The backend's ``done`` after a stop carries no status of its own: the
    # ``cancelling`` state its cancelled error left is what marks the stop.
    stopped = event.status == "cancelled" or state.turn_status == "cancelling"
    outcome = "cancelled" if stopped else turn_status
    state = _update_last_assistant(
        state,
        lambda message: _finalize_assistant(message, message_status),
        timestamp,
        turn_status=turn_status,
        is_queued=False,
        queue=None,
        is_compacting=False,
        compacting_message="",
        context_stats=context_stats,
        active_model=active_model,
        tool_call_count=event.tool_call_count,
        session_usage=session_usage,
        **_turn_timing_updates(state, timestamp, outcome),
    )
    return state


def _reduce_diagnostic(
    state: CLIUIState,
    event: DiagnosticEvent,
    timestamp: float,
) -> CLIUIState:
    notice = DiagnosticNotice(
        source_type=event.source_type,
        message=event.message,
        payload=copy.deepcopy(event.payload),
        timestamp=timestamp,
    )
    return replace(
        state,
        diagnostics=state.diagnostics + (notice,),
        updated_at=timestamp,
    )


def _with_event_thread(
    state: CLIUIState,
    event: NormalizedEvent,
    timestamp: float,
) -> CLIUIState:
    if event.thread_id and event.thread_id != state.thread_id:
        return replace(state, thread_id=event.thread_id, updated_at=timestamp)
    return state


def _ensure_streaming_assistant(
    state: CLIUIState,
    timestamp: float,
    *,
    phase: AssistantActivityPhase,
) -> CLIUIState:
    index = _last_assistant_index(state.messages)
    messages = state.messages
    # Output after a user message the turn absorbed mid-turn (prompt_injected)
    # is a new reply. Appending it to the interrupted one would put the
    # message after everything the model said about it when the transcript is
    # replayed. The split waits for that output, so a turn that ends right
    # after absorbing a message still closes on the reply it had.
    if index is not None and any(
        isinstance(later, UserMessage) for later in messages[index + 1 :]
    ):
        interrupted = messages[index]
        assert isinstance(interrupted, AssistantMessage)
        if interrupted.status == "streaming":
            messages = (
                messages[:index]
                + (_finalize_assistant(interrupted, "complete"),)
                + messages[index + 1 :]
            )
        index = None
    if index is None:
        assistant = AssistantMessage(
            id=_new_id("assistant"),
            timestamp=timestamp,
            activity_phase=phase,
            activity_updated_at=timestamp,
        )
        return replace(
            state,
            messages=messages + (assistant,),
            current_assistant_id=assistant.id,
            turn_status="streaming",
            is_queued=False,
            queue=None,
            updated_at=timestamp,
        )

    message = state.messages[index]
    assert isinstance(message, AssistantMessage)
    if message.status == "streaming" and message.activity_phase == phase:
        return replace(
            state,
            turn_status="streaming",
            is_queued=False,
            queue=None,
            updated_at=timestamp,
        )

    updated = replace(
        message,
        status="streaming",
        activity_phase=phase,
        activity_updated_at=timestamp,
    )
    return _replace_message(
        state,
        index,
        updated,
        timestamp,
        turn_status="streaming",
        is_queued=False,
        queue=None,
        current_assistant_id=updated.id,
    )


def _update_last_assistant(
    state: CLIUIState,
    updater,
    timestamp: float,
    **state_updates: Any,
) -> CLIUIState:
    index = _last_assistant_index(state.messages)
    if index is None:
        state = _ensure_streaming_assistant(state, timestamp, phase="processing")
        index = _last_assistant_index(state.messages)
    assert index is not None
    message = state.messages[index]
    assert isinstance(message, AssistantMessage)
    updated = updater(message)
    return _replace_message(state, index, updated, timestamp, **state_updates)


def _replace_message(
    state: CLIUIState,
    index: int,
    message: TranscriptMessage,
    timestamp: float,
    **state_updates: Any,
) -> CLIUIState:
    messages = (
        state.messages[:index]
        + (message,)
        + state.messages[index + 1 :]
    )
    return replace(
        state,
        messages=messages,
        updated_at=timestamp,
        **state_updates,
    )


def _with_appended_thinking(
    message: AssistantMessage,
    content: str,
    timestamp: float,
) -> AssistantMessage:
    steps = list(message.steps)
    if steps and isinstance(steps[-1], ThinkingStep):
        last = steps[-1]
        steps[-1] = replace(
            last,
            content=last.content + content,
            updated_at=timestamp,
        )
    else:
        steps.append(
            ThinkingStep(
                content=content,
                started_at=timestamp,
                updated_at=timestamp,
            )
        )
    next_message = replace(
        message,
        steps=tuple(steps),
        activity_phase="thinking",
        activity_updated_at=timestamp,
    )
    return _with_derived_fields(next_message)


def _with_appended_response(
    message: AssistantMessage,
    content: str,
    timestamp: float,
) -> AssistantMessage:
    steps = list(message.steps)
    # Never into a progress update: that step is the API's summary, and the
    # model's own words after it are a separate block.
    if steps and isinstance(steps[-1], ResponseStep) and not steps[-1].update:
        last = steps[-1]
        steps[-1] = replace(
            last,
            content=last.content + content,
            updated_at=timestamp,
        )
    else:
        steps.append(
            ResponseStep(
                content=content,
                started_at=timestamp,
                updated_at=timestamp,
            )
        )
    next_message = replace(
        message,
        steps=tuple(steps),
        activity_phase="typing",
        activity_updated_at=timestamp,
    )
    return _with_derived_fields(next_message)


def progress_update_step(content: str, *, started_at: float, updated_at: float) -> ResponseStep:
    """The step a progress update is shown as: response-styled text that
    opens with the label saying it is a summary (the same label the chat
    apps show). One constructor for the live stream and the history reload,
    so a reloaded thread reads exactly as it streamed."""
    from ...update_notes import UPDATE_NOTE_LABEL

    return ResponseStep(
        content=UPDATE_NOTE_LABEL + content,
        started_at=started_at,
        updated_at=updated_at,
        update=True,
    )


def _with_appended_update(
    message: AssistantMessage,
    content: str,
    timestamp: float,
) -> AssistantMessage:
    steps = list(message.steps)
    if steps and isinstance(steps[-1], ResponseStep) and steps[-1].update:
        last = steps[-1]
        steps[-1] = replace(
            last,
            content=last.content + content,
            updated_at=timestamp,
        )
    else:
        steps.append(
            progress_update_step(content, started_at=timestamp, updated_at=timestamp)
        )
    next_message = replace(
        message,
        steps=tuple(steps),
        activity_phase="typing",
        activity_updated_at=timestamp,
    )
    return _with_derived_fields(next_message)


def _with_tool_call(
    message: AssistantMessage,
    step: ToolCallStep,
    timestamp: float,
) -> AssistantMessage:
    steps = [existing for existing in message.steps if not _same_tool(existing, step.id)]
    steps.append(step)
    next_message = replace(
        message,
        steps=tuple(steps),
        activity_phase="waiting",
        activity_updated_at=timestamp,
    )
    return _with_derived_fields(next_message)


def _with_tool_result(
    message: AssistantMessage,
    step: ToolCallStep,
    timestamp: float,
) -> AssistantMessage:
    steps: list[MessageStep] = []
    replaced = False
    for existing in message.steps:
        if _same_tool(existing, step.id):
            steps.append(step)
            replaced = True
        else:
            steps.append(existing)
    if not replaced:
        steps.append(step)
    running = any(
        isinstance(existing, ToolCallStep) and existing.status == "running"
        for existing in steps
    )
    next_message = replace(
        message,
        steps=tuple(steps),
        activity_phase="waiting" if running else "processing_results",
        activity_updated_at=timestamp,
    )
    return _with_derived_fields(next_message)


def _with_tool_artifact(
    message: AssistantMessage,
    tool_id: str,
    artifact: WorkspaceArtifact,
    timestamp: float,
) -> AssistantMessage:
    steps: list[MessageStep] = []
    for existing in message.steps:
        if _same_tool(existing, tool_id) and isinstance(existing, ToolCallStep):
            steps.append(
                replace(
                    existing,
                    artifacts=_merge_artifact(existing.artifacts, artifact),
                    updated_at=timestamp,
                )
            )
        else:
            steps.append(existing)
    return _with_derived_fields(replace(message, steps=tuple(steps)))


def _with_error_response(
    message: AssistantMessage,
    content: str,
    timestamp: float,
    status: MessageStatus,
) -> AssistantMessage:
    prefix = "\n\n---\nError: "
    step_text = f"{prefix}{content}"
    next_message = _with_appended_response(message, step_text, timestamp)
    return replace(next_message, status=status)


def _with_completion_content(
    message: AssistantMessage,
    content: str,
    timestamp: float,
) -> AssistantMessage:
    # The reply only: a progress update shown earlier is not part of the
    # answer this event completes.
    existing = select_response_content(message)
    if not existing:
        return _with_appended_response(message, content, timestamp)
    if content.startswith(existing):
        suffix = content[len(existing) :]
        if suffix:
            return _with_appended_response(message, suffix, timestamp)
    return message


def _finalize_assistant(
    message: AssistantMessage,
    status: MessageStatus,
) -> AssistantMessage:
    return _with_derived_fields(replace(message, status=status))


def _with_derived_fields(message: AssistantMessage) -> AssistantMessage:
    return replace(
        message,
        content=select_response_content(message),
        intermediate_content=select_intermediate_content(message),
        tool_calls=select_tool_calls(message),
    )


def _update_running_tools(
    state: CLIUIState,
    status: ToolCallStatus,
    timestamp: float,
) -> CLIUIState:
    active = {
        tool_id: (
            replace(call, status=status, updated_at=timestamp, ended_at=timestamp)
            if call.status == "running"
            else call
        )
        for tool_id, call in state.active_tool_calls.items()
    }

    def update_message(message: AssistantMessage) -> AssistantMessage:
        steps: list[MessageStep] = []
        for step in message.steps:
            if isinstance(step, ToolCallStep) and step.status == "running":
                steps.append(
                    replace(
                        step,
                        status=status,
                        updated_at=timestamp,
                        ended_at=timestamp,
                    )
                )
            else:
                steps.append(step)
        return _with_derived_fields(replace(message, steps=tuple(steps)))

    return _update_last_assistant(
        replace(state, active_tool_calls=active),
        update_message,
        timestamp,
    )


def _last_assistant_index(
    messages: tuple[TranscriptMessage, ...],
) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        if isinstance(messages[index], AssistantMessage):
            return index
    return None


def _same_tool(step: MessageStep, tool_id: str) -> bool:
    return isinstance(step, ToolCallStep) and step.id == tool_id


def _find_running_tool_id_by_name(state: CLIUIState, name: str) -> str:
    if not name:
        return ""
    for tool_id, call in state.active_tool_calls.items():
        if call.name == name and call.status == "running":
            return tool_id
    return ""


def _find_tool_id_by_name(state: CLIUIState, name: str) -> str:
    if not name:
        return ""
    for tool_id, call in state.active_tool_calls.items():
        if call.name == name:
            return tool_id
    return ""


def _normalize_tool_status(status: str) -> ToolCallStatus:
    if status in {"success", "error", "cancelled", "running", "pending"}:
        return status  # type: ignore[return-value]
    if status in {"failed", "failure"}:
        return "error"
    return "success"


def _autonomous_started_content(event: TaskStartedEvent) -> str:
    label = "Autonomous TODO started" if event.todo_id else "Autonomous task started"
    prompt = _summarize_autonomous_prompt(event.prompt, event.todo_id)
    return f"{label}: {prompt}" if prompt else f"{label}."


def _summarize_autonomous_prompt(prompt: str, todo_id: str) -> str:
    text = " ".join(str(prompt or "").split())
    if not text:
        return ""
    if todo_id:
        prefix = f"Work on TODO {todo_id}:"
        if text.startswith(prefix):
            return text[len(prefix) :].strip()
    if text.startswith("Work on TODO "):
        _head, separator, tail = text.partition(":")
        if separator and tail.strip():
            return tail.strip()
    return text


def _artifact_from_event(event: WorkspaceArtifactEvent) -> WorkspaceArtifact:
    payload = copy.deepcopy(event.artifact)
    path = event.path or str(payload.get("path") or "")
    name = str(payload.get("name") or (PurePath(path).name if path else ""))
    mime_type = str(payload.get("mime_type") or payload.get("mimeType") or "")
    size = payload.get("size_bytes", payload.get("sizeBytes"))
    size_bytes = size if isinstance(size, int) and not isinstance(size, bool) else None
    return WorkspaceArtifact(
        path=path,
        name=name,
        mime_type=mime_type,
        size_bytes=size_bytes,
        payload=payload,
    )


def _merge_artifact(
    artifacts: tuple[WorkspaceArtifact, ...],
    incoming: WorkspaceArtifact,
) -> tuple[WorkspaceArtifact, ...]:
    if not incoming.path:
        return artifacts + (incoming,)
    result = list(artifacts)
    for index, artifact in enumerate(result):
        if artifact.path == incoming.path:
            result[index] = incoming
            return tuple(result)
    result.append(incoming)
    return tuple(result)


def _accumulate_session_usage(
    current: SessionTokenUsage,
    context_stats: dict[str, Any],
    model: str,
) -> SessionTokenUsage:
    # ``turn_recorded=False`` marks a turn whose usage extraction found
    # nothing: the server keeps token fields honest-zero and clients must not
    # accumulate (pre-repair servers could carry the PREVIOUS turn's non-zero
    # values here, which double-counted). Absent key = older server; fall
    # back to the zero-guard alone.
    if context_stats.get("turn_recorded") is False:
        return current
    input_tokens = _safe_int(context_stats.get("input_tokens"))
    output_tokens = _safe_int(context_stats.get("output_tokens"))
    if input_tokens == 0 and output_tokens == 0:
        return current

    per_model = dict(current.per_model)
    model_key = model or "unknown"
    prev_in, prev_out = per_model.get(model_key, (0, 0))
    per_model[model_key] = (prev_in + input_tokens, prev_out + output_tokens)

    return SessionTokenUsage(
        total_input=current.total_input + input_tokens,
        total_output=current.total_output + output_tokens,
        turn_count=current.turn_count + 1,
        per_model=per_model,
    )


def _safe_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return 0


def _normalize(event: Any, *, default_thread_id: str | None) -> NormalizedEvent:
    return normalize_stream_event(event, default_thread_id=default_thread_id)


def _timestamp(now: float | None) -> float:
    return time.monotonic() if now is None else now


def _new_id(prefix: str) -> str:
    cleaned = "".join(ch for ch in prefix.lower() if ch.isalnum() or ch == "-")
    return f"{cleaned or 'id'}-{uuid.uuid4().hex[:10]}"


__all__ = [
    "create_initial_state",
    "mark_cancelling",
    "reduce_events",
    "reduce_stream_event",
    "start_turn",
]
