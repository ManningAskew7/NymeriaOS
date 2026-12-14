"""Shared turn-loop helpers for ``NymeriaAgent.chat()`` / ``astream()``.

Hosts the two orchestration loop families the sync and async entry points
must keep behaviorally identical, each as a sync helper driven by
``chat()`` plus an async-generator twin driven by ``astream()``: the
in-turn tool-reload loop and the sub-turn compaction halt loop. Before
this module each was copy-pasted between (and within) the two paths,
the dominant drift risk in ``agent.py``. Also hosts
``build_queued_prompt_messages``, the one non-divergent piece of the
queued-prompt drain; the drain skeletons themselves stay in
``chat()``/``astream()`` (they legitimately differ) and the batch
mailbox-wake choreography lives in ``pending_prompt_queue.py``.

Conventions (matching the ``agent_*.py`` extraction family):

- Helpers take ``agent`` first and reach every collaborator through
  ``agent.<attr>`` so the test monkeypatch seams keep working.
- Async helpers are generators that ``yield`` SSE-bound event dicts; they
  cannot ``return`` a value, so the (possibly rebuilt) graph is surfaced
  through a caller-supplied ``graph_sink`` list (the
  ``compact_with_progress`` result-sink precedent).
- ``_create_human_message`` is imported function-locally from ``.agent``
  to keep the import graph acyclic (documented sibling convention).
"""

from __future__ import annotations

import logging
import threading
import uuid
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    Dict,
    List,
    Optional,
    Tuple,
)

from .agent_compaction import COMPACTING_MESSAGE
from .agent_streaming import drive_with_fanout
from .pending_prompt_queue import PendingPrompt, queued_prompt_header

if TYPE_CHECKING:
    from .agent import NymeriaAgent
    from .agent_streaming import GraphStreamProcessor

logger = logging.getLogger(__name__)


def run_tool_reload_loop_sync(
    agent: "NymeriaAgent",
    *,
    graph: Any,
    thread_id: str,
    user_id: str,
    config: Dict[str, Any],
    context_label: str,
) -> Tuple[Any, Optional[List[Any]]]:
    """Sync in-turn tool-reload loop (the ``chat()`` flavor).

    If ``tool_manage(action="enable")`` flagged a genuinely new tool during
    the previous drive, rebuild a fresh graph with it bound and continue via
    an internal resume message, up to ``MAX_TOOL_RELOADS_PER_TURN`` times.
    ``context_label`` is "tool reload" (first pass) or "queued prompt tool
    reload" (drain inject), preserving the original log wording per site.

    Returns ``(graph, messages)`` where ``messages`` is the message list of
    the last resume drive, or ``None`` when no reload ran (callers must gate
    on ``is not None``: an empty list is a valid update).
    """
    messages: Optional[List[Any]] = None
    reload_count = 0
    while reload_count < agent.MAX_TOOL_RELOADS_PER_TURN:
        reload_info = agent._pending_tool_reload.pop(thread_id, None)
        if not reload_info:
            break
        reload_count += 1
        agent._turn_reload_count[thread_id] = reload_count
        new_tools = reload_info.get("new_tools", [])
        logger.info(
            f"[CHAT] Thread {thread_id}: {context_label} #{reload_count}, "
            f"{len(new_tools)} new tool(s): {', '.join(new_tools)}"
        )
        agent.invalidate_thread_config_cache(thread_id)
        reload_graph = agent._get_graph_for_user(user_id, thread_id=thread_id)
        resume_msg = agent._create_tool_reload_resume_message(reload_info)
        result = reload_graph.invoke({"messages": [resume_msg]}, config=config)
        messages = result.get("messages", [])
        graph = reload_graph
    return graph, messages


async def run_tool_reload_loop(
    agent: "NymeriaAgent",
    *,
    stream_processor: "GraphStreamProcessor",
    thread_id: str,
    user_id: str,
    abort_event: threading.Event,
    pending_batch: Optional[List[PendingPrompt]],
    context_label: str,
    graph_sink: List[Any],
) -> AsyncGenerator[Dict[str, Any], None]:
    """Async in-turn tool-reload loop (the ``astream()`` flavor).

    Yields a ``tool_reload`` event per reload, then the resumed stream's
    events. When ``pending_batch`` is set (drain-inject site) every yielded
    event is also mirrored into each prompt's fanout mailbox so queued
    SSE consumers see the reload and the resumed stream; with no batch the
    fanout list is empty and the drive is equivalent to a plain
    ``stream_processor.drive``. Each rebuilt graph is appended to
    ``graph_sink`` (callers adopt ``graph_sink[-1]`` when non-empty).

    The reload's ``source`` field stays local to this helper; the caller's
    turn-source variable is deliberately not touched (historically the
    first-pass copy rebound it, corrupting ``holder_kind`` for DONE hooks).
    """
    reload_count = 0
    while reload_count < agent.MAX_TOOL_RELOADS_PER_TURN:
        if abort_event.is_set():
            break
        reload_info = agent._pending_tool_reload.pop(thread_id, None)
        if not reload_info:
            break
        reload_count += 1
        agent._turn_reload_count[thread_id] = reload_count
        new_tools = reload_info.get("new_tools", [])
        ttl_key = reload_info.get("ttl", "2h")
        ttl_seconds = reload_info.get("ttl_seconds")
        reload_source = reload_info.get("source") or "tool_search"
        skill_name = reload_info.get("skill_name")
        reason = reload_info.get("reason")

        logger.info(
            f"[ASTREAM] Thread {thread_id}: {context_label} #{reload_count}, "
            f"{len(new_tools)} new tool(s): {', '.join(new_tools)} (ttl={ttl_key})"
        )
        reload_evt = {
            "type": "tool_reload",
            "tools": new_tools,
            "ttl": ttl_key,
            "ttl_seconds": ttl_seconds,
            "source": reload_source,
            "skill_name": skill_name,
            "reason": reason,
        }
        yield reload_evt
        if pending_batch:
            for p in pending_batch:
                if p.fanout_mailbox is not None:
                    p.fanout_mailbox.put(reload_evt)

        # Build a fresh graph. invalidate_thread_config_cache was already
        # called by the enable tool, but we invalidate again defensively in
        # case something else cached in between.
        agent.invalidate_thread_config_cache(thread_id)
        reload_graph = agent._get_async_graph_for_user(user_id, thread_id=thread_id)
        resume_msg = agent._create_tool_reload_resume_message(reload_info)
        async for evt in drive_with_fanout(
            stream_processor,
            reload_graph,
            {"messages": [resume_msg]},
            pending_batch or [],
        ):
            yield evt
        graph_sink.append(reload_graph)


def _focus_kwargs(request: Any) -> Dict[str, Any]:
    """``priority=`` for a compaction the turn asked for with a focus text,
    else nothing: a threshold compaction is called exactly as it always was,
    so its summary prompt stays byte-identical."""
    focus = getattr(request, "focus", None)
    return {"priority": focus} if focus else {}


def requested_compaction_skipped_message(reason: Any) -> Any:
    """The note a turn gets when the compaction it asked for did not run.

    The agent's ``/compact --resume`` was acknowledged before the boundary
    was reached, so a compaction that then declines or fails must be
    reported: otherwise the agent carries on believing its context is small.
    """
    from .agent import _create_human_message

    return _create_human_message(
        f"[System: the compaction you requested did not run ({reason}). "
        "Your context is unchanged; continue the task.]",
        internal=True,
        internal_type="compaction_skipped",
    )


def run_subturn_compact_loop_sync(
    agent: "NymeriaAgent",
    *,
    graph: Any,
    thread_id: str,
    user_id: str,
    config: Dict[str, Any],
) -> Optional[List[Any]]:
    """Sync sub-turn auto-compaction halt loop (the ``chat()`` flavor).

    ``route_after_tools`` flagged that the running context crossed the
    trigger mid-loop; compact and re-invoke ``{"messages": []}`` to
    continue on the SAME graph. Capped per turn by
    ``should_halt_for_subturn_compaction``. Returns the last re-drive's
    message list, or ``None`` when no compaction ran (gate on
    ``is not None``). Like its async twin, it must follow EVERY drive,
    the queued-prompt re-invokes included.
    """
    messages: Optional[List[Any]] = None
    while thread_id in agent._subturn_compact_requested:
        agent._subturn_compact_requested.discard(thread_id)
        # Any compaction satisfies a request the turn made, so its focus
        # steers this one even when the threshold is what halted the graph.
        request = agent._take_turn_compact_request(thread_id)
        compact_result = agent._compaction._do_compact_sync(
            thread_id, user_id, **_focus_kwargs(request)
        )
        resume_input: Dict[str, Any] = {"messages": []}
        if not (compact_result and compact_result.get("success")):
            reason = compact_result.get("reason") if compact_result else "none"
            logger.warning(
                f"[CHAT] Thread {thread_id}: sub-turn compaction "
                f"skipped/failed: {reason}"
            )
            if request is None or not request.resume:
                break
            # The turn halted only because it asked to, and it is mid-task:
            # carry on uncompacted and say so, rather than end on unprocessed
            # tool results.
            resume_input = {"messages": [requested_compaction_skipped_message(reason)]}
        else:
            agent._compactions_this_turn[thread_id] = (
                agent._compactions_this_turn.get(thread_id, 0) + 1
            )
        result = graph.invoke(resume_input, config=config)
        messages = result.get("messages", [])
    agent._subturn_compact_requested.discard(thread_id)
    return messages


async def run_subturn_compact_loop(
    agent: "NymeriaAgent",
    *,
    stream_processor: "GraphStreamProcessor",
    thread_id: str,
    user_id: str,
    abort_event: threading.Event,
    graph_sink: List[Any],
    pending_batch: Optional[List[PendingPrompt]] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """Async sub-turn auto-compaction halt loop (the ``astream()`` flavor).

    route_after_tools flagged that the running context crossed the
    auto-compact trigger mid-loop (the agent had a pending LLM call, it was
    NOT done). Compact, then re-drive with ``{"messages": []}`` on a FRESH
    graph so the agent continues from the reloaded memory. The continuation
    may cross the trigger again; the loop repeats until it doesn't, capped
    by ``should_halt_for_subturn_compaction`` (MAX_COMPACTIONS_PER_TURN).
    Each resume graph is appended to ``graph_sink``.

    ``route_after_tools`` can raise this halt on ANY drive, so every drive
    site must run this loop afterwards, the queued-prompt re-drives included:
    a halt nobody services ends the turn on unprocessed tool results. At the
    drain-inject site ``pending_batch`` mirrors every event into the queuers'
    fanout mailboxes, as ``run_tool_reload_loop`` does.
    """
    fanout = pending_batch or []

    def _mirror(evt: Dict[str, Any]) -> Dict[str, Any]:
        for prompt in fanout:
            if prompt.fanout_mailbox is not None:
                prompt.fanout_mailbox.put(evt)
        return evt

    while (
        thread_id in agent._subturn_compact_requested
        and not abort_event.is_set()
    ):
        agent._subturn_compact_requested.discard(thread_id)
        # Any compaction satisfies a request the turn made, so its focus
        # steers this one even when the threshold is what halted the graph.
        request = agent._take_turn_compact_request(thread_id)
        yield _mirror({"type": "compacting", "message": COMPACTING_MESSAGE})
        compact_result = await agent._do_auto_compact(
            thread_id, user_id, **_focus_kwargs(request)
        )
        resume_input: Dict[str, Any] = {"messages": []}
        if not (compact_result and compact_result.get("success")):
            reason = compact_result.get("reason") if compact_result else "none"
            logger.warning(
                f"[ASTREAM] Thread {thread_id}: sub-turn compaction "
                f"skipped/failed: {reason}"
            )
            if request is None or not request.resume:
                break
            # The turn halted only because it asked to, and it is mid-task:
            # carry on uncompacted and say so, rather than end on unprocessed
            # tool results.
            resume_input = {"messages": [requested_compaction_skipped_message(reason)]}
        else:
            agent._compactions_this_turn[thread_id] = (
                agent._compactions_this_turn.get(thread_id, 0) + 1
            )
            yield _mirror({
                "type": "compacted",
                "messages_removed": compact_result.get("messages_removed", 0),
                "auto_resumed": True,
                "summary": compact_result.get("summary"),
                "subturn": True,
            })
        resume_graph = agent._get_async_graph_for_user(user_id, thread_id=thread_id)
        async for evt in drive_with_fanout(
            stream_processor, resume_graph, resume_input, fanout
        ):
            yield evt
        graph_sink.append(resume_graph)
    agent._subturn_compact_requested.discard(thread_id)


def warn_if_turn_stranded(
    messages: List[Any], *, thread_id: str, aborted: bool, path: str
) -> bool:
    """Tripwire: a turn that ends with tool results as its last message, with
    no stop and no safety halt, ended on a model call that never ran (a graph
    halt some loop above failed to re-drive). Logs it; returns whether it fired.

    Callers skip this on a safety halt, which reports itself. A stopped turn
    legitimately ends there (its dangling calls are patched in), hence
    ``aborted``.
    """
    if aborted or not messages:
        return False
    if getattr(messages[-1], "type", None) != "tool":
        return False
    logger.warning(
        "[%s] Thread %s: turn ended with tool results the model never saw "
        "(a halted graph was not re-driven); the task is likely unfinished",
        path,
        thread_id,
    )
    return True


def build_queued_prompt_messages(
    pending_batch: List[PendingPrompt],
    *,
    agent: Any = None,
    thread_id: Optional[str] = None,
    batch_id: Optional[str] = None,
) -> List[Any]:
    """Build separate, attributed inputs for one queued-batch continuation.

    Internal flags retain their execution semantics. Batch identity also survives
    checkpoints so the user can see which requests the model received together.
    Stale system notices are skipped before numbering the actual model inputs.
    """
    from .agent import _create_human_message
    from .pending_prompt_queue import queued_prompt_source_label

    built = []
    for p in pending_batch:
        text = p.message
        if p.source == "system":
            if agent is not None and thread_id:
                from .agent_tools import consume_tool_expiry_notice

                text = consume_tool_expiry_notice(agent, thread_id, commit=True)
                if not text:
                    logger.info("Thread %s: queued tool expiry notice skipped at absorb", thread_id)
                    continue
            msg = _create_human_message(text, internal=True, internal_type="tool_expiry_notice")
            msg.additional_kwargs["tool_expiry_notice"] = text
        else:
            msg = _create_human_message(
                text, internal=p.is_autonomous,
                internal_type="autonomous_wakeup" if p.is_autonomous else None,
            )
        built.append((p, msg, text))

    batch_id = batch_id or uuid.uuid4().hex
    messages: List[Any] = []
    for position, (p, msg, text) in enumerate(built, start=1):
        msg.content = f"{queued_prompt_header(p, position=position, total=len(built))}\n\n{text}"
        msg.id = msg.id or uuid.uuid4().hex
        msg.additional_kwargs["queued_batch"] = {
            "id": batch_id, "position": position, "total": len(built),
            "prompt_id": p.prompt_id, "message_id": msg.id, "source": p.source,
            "source_label": queued_prompt_source_label(p), "user_id": p.user_id,
            "enqueued_at": p.enqueued_at, "text": text,
        }
        messages.append(msg)
    return messages
