"""Deterministic tool-result pruning.

Owns the `/prune` command: rewrites large `ToolMessage`s in a thread's active
LangGraph state. No LLM is involved. The agent retains the full reasoning trail
(AIMessages and HumanMessages are untouched, including the tool_calls block
inside each AIMessage); only the result content is rewritten.

Two modes:
- ``full`` (default): replace the result with a short placeholder; the body is
  dropped and re-invoking the tool fetches the real result.
- ``soft``: keep the first ``SOFT_TRUNCATE_CHARS`` of the result and tag the
  truncation, so the gist survives. Used by the `/prune soft` command and by
  dream seeding, which copies the parent's conversation into the shadow thread
  and only needs the gist of big web/file tool results, not their full bodies.

The replacement preserves the message id and tool_call_id, so the add_messages
reducer replaces in place and the AIMessage to ToolMessage linkage stays valid.

Skipped by design:
- ToolMessages already tagged as pruned (idempotent across modes)
- ToolMessages whose content is <= the mode's threshold (pruning would not save
  space)
- The ``memory_read`` results of a memory seed (the fresh-thread init exchange
  and compaction's resume tail). They are the agent's memory baseline, injected
  by the framework rather than called by the agent, so a placeholder telling it
  to "call this tool again" would silently cost it its notepad and profile.
  A ``memory_read`` the agent made itself is ordinary output and prunes.

/prune holds the thread's turn lock for its read-modify-write and refuses a
thread mid-turn (``PRUNE_BUSY_MESSAGE``): a running turn writes its next
checkpoint from its own in-memory state, so a rewrite landed underneath it
would be undone. Like a clear it is model-free, so the thread is marked
releasing while it runs and a contender waits to be the next turn instead of
queueing behind a holder that never drains.

This is separate from /compact (which calls an LLM and replaces the entire
conversation with a summary).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Dict, List, Sequence, Tuple

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from .agent_memory_seed import MEMORY_INIT_TYPE, MEMORY_SEED_MARKER_TYPE
from .time_utils import utc_now

if TYPE_CHECKING:
    from .agent import NymeriaAgent

logger = logging.getLogger(__name__)


PRUNED_INTERNAL_TYPE = "pruned_tool_result"
SKIP_BELOW_CHARS = 200
SOFT_TRUNCATE_CHARS = 500
PRUNE_MODES = ("soft", "full")
PRUNE_BUSY_MESSAGE = "Cannot prune while the thread is processing"
_SEED_OPENER_TYPES = frozenset({MEMORY_INIT_TYPE, MEMORY_SEED_MARKER_TYPE})


def _memory_seed_call_ids(messages: Sequence[BaseMessage]) -> set[str]:
    """Tool-call ids of the ``memory_read`` calls made by a memory seed.

    A seed is an internal opener (``memory_init`` for a fresh thread,
    ``memory_seed_marker`` after compaction) followed directly by the AIMessage
    carrying its ``memory_read`` calls; see ``agent_memory_seed``.
    """
    seed_ids: set[str] = set()
    after_opener = False
    for msg in messages:
        kind = (getattr(msg, "additional_kwargs", None) or {}).get("internal_type")
        if kind in _SEED_OPENER_TYPES:
            after_opener = True
            continue
        if after_opener and isinstance(msg, AIMessage):
            for call in msg.tool_calls or []:
                if call.get("name") == "memory_read" and call.get("id"):
                    seed_ids.add(call["id"])
        after_opener = False
    return seed_ids


def _format_marker(original_chars: int, status_label: str) -> str:
    return (
        f"[/prune placeholder - original tool result removed "
        f"({original_chars} chars, {status_label}). "
        f"Call this tool again to get the real result.]"
    )


def _format_soft_marker(content: str, original_chars: int) -> str:
    head = content[:SOFT_TRUNCATE_CHARS].rstrip()
    return (
        f"{head}\n\n[/prune soft: truncated {original_chars - SOFT_TRUNCATE_CHARS} "
        f"more chars. Call this tool again for the full result.]"
    )


def _detect_status(msg: ToolMessage, content: str) -> str:
    if getattr(msg, "status", None) == "error":
        return "error"
    if isinstance(content, str) and content.startswith("[Error]"):
        return "error"
    return "success"


def build_pruned_replacements(
    messages: Sequence[BaseMessage],
    *,
    mode: str = "full",
) -> Tuple[List[ToolMessage], Dict[str, int]]:
    """Compute replacement ToolMessages and stats for one prune pass (pure, no I/O).

    Returns ``(replacements, stats)``. ``replacements`` are in-place rewrites
    (same id/tool_call_id) of every large, not-yet-pruned ToolMessage; pass them
    to ``graph.update_state({"messages": ...})`` to apply. Shared by
    ``PruneManager.prune_now`` (the /prune command) and dream shadow seeding.
    """
    threshold = SOFT_TRUNCATE_CHARS if mode == "soft" else SKIP_BELOW_CHARS
    replacements: List[ToolMessage] = []
    seed_call_ids = _memory_seed_call_ids(messages)
    pruned_count = 0
    skipped_already_pruned = 0
    skipped_too_short = 0
    skipped_memory_seed = 0
    chars_before = 0
    chars_after = 0
    timestamp = utc_now().isoformat()

    for msg in messages:
        if not isinstance(msg, ToolMessage):
            continue
        if msg.tool_call_id in seed_call_ids:
            skipped_memory_seed += 1
            continue
        kwargs = dict(msg.additional_kwargs or {})
        if kwargs.get("internal_type") == PRUNED_INTERNAL_TYPE:
            # Re-pruning is an idempotent no-op, EXCEPT that `full` may escalate
            # a previously soft-pruned entry to reclaim the rest of its space.
            if not (mode == "full" and kwargs.get("prune_mode") == "soft"):
                skipped_already_pruned += 1
                continue
        raw_content = msg.content
        content = raw_content if isinstance(raw_content, str) else str(raw_content)
        original_chars = len(content)
        if original_chars <= threshold:
            skipped_too_short += 1
            continue

        status_label = _detect_status(msg, content)
        # Preserve the TRUE original size across a soft->full escalation: a soft
        # entry already recorded it, and `original_chars` here is only the
        # truncated length.
        reported_chars = int(kwargs.get("original_chars", original_chars))
        if mode == "soft":
            marker = _format_soft_marker(content, original_chars)
            # Never let the soft marker bloat a result that is only just over the
            # threshold (head + tag could exceed the original). Skip if it would
            # not actually save space.
            if len(marker) >= original_chars:
                skipped_too_short += 1
                continue
        else:
            marker = _format_marker(reported_chars, status_label)

        new_kwargs = {
            **kwargs,
            "internal_type": PRUNED_INTERNAL_TYPE,
            "original_chars": reported_chars,
            "original_status": status_label,
            "pruned_at": timestamp,
            "prune_mode": mode,
        }
        replacement = msg.model_copy(
            update={"content": marker, "additional_kwargs": new_kwargs}
        )
        replacements.append(replacement)
        pruned_count += 1
        chars_before += original_chars
        chars_after += len(marker)

    stats: Dict[str, int] = {
        "pruned_count": pruned_count,
        "skipped_already_pruned": skipped_already_pruned,
        "skipped_too_short": skipped_too_short,
        "skipped_memory_seed": skipped_memory_seed,
        "chars_before": chars_before,
        "chars_after": chars_after,
        "chars_saved": chars_before - chars_after,
    }
    return replacements, stats


class PruneManager:
    """Owns /prune execution. Instantiated by NymeriaAgent as `agent._prune`."""

    def __init__(self, agent: "NymeriaAgent") -> None:
        self._agent = agent

    async def prune_now(
        self,
        thread_id: str,
        user_id: str = "default",
        *,
        mode: str = "full",
    ) -> Dict[str, Any]:
        """Rewrite large ToolMessages in this thread's state (mode soft|full)."""
        del user_id  # accepted for parity with compact_now; not needed for the mutation
        if mode not in PRUNE_MODES:
            return {
                "success": False,
                "reason": f"Unknown prune mode '{mode}'. Use 'soft' or 'full'.",
            }
        from .pending_prompt_queue import get_pending_queue

        thread_locks = self._agent._thread_locks
        lock = thread_locks.get_lock(thread_id)
        # Refuse rather than wait: the holder is a turn, and turns run for
        # minutes. /prune is not agent-callable, so a turn never prunes its
        # own thread and this cannot refuse its caller.
        if not lock.acquire(blocking=False):
            return {"success": False, "busy": True, "reason": PRUNE_BUSY_MESSAGE}
        backend = get_pending_queue()
        try:
            backend.begin_release(thread_id)
            thread_locks.set_lock_info(thread_id, "pruning")
            try:
                return await self._prune_locked(thread_id, mode)
            finally:
                thread_locks.clear_lock_info(thread_id)
        finally:
            backend.release_lock(thread_id, lock)

    async def _prune_locked(self, thread_id: str, mode: str) -> Dict[str, Any]:
        """The read-modify-write, run under the thread's turn lock."""
        agent = self._agent
        config = {"configurable": {"thread_id": thread_id}}

        try:
            graph = agent._default_async_graph
            state = await graph.aget_state(config)
            messages = state.values.get("messages", [])
        except Exception as e:
            logger.error(
                "Thread %s: Failed to read state for prune: %s", thread_id, e, exc_info=True
            )
            return {"success": False, "reason": f"Failed to read thread state: {e}"}

        replacements, stats = build_pruned_replacements(messages, mode=mode)

        if not replacements:
            logger.info(
                "Thread %s: /prune (%s) found nothing to compress "
                "(already_pruned=%d, too_short=%d)",
                thread_id,
                mode,
                stats["skipped_already_pruned"],
                stats["skipped_too_short"],
            )
            return {"success": True, **stats}

        try:
            await graph.aupdate_state(config, {"messages": replacements})
        except Exception as e:
            logger.error(
                "Thread %s: aupdate_state failed during /prune: %s",
                thread_id,
                e,
                exc_info=True,
            )
            return {"success": False, "reason": f"Failed to update state: {e}"}

        # Drop the context-occupancy figure immediately instead of showing
        # the pre-prune percentage until the next turn. The tracked figure is
        # the provider's measurement (system prompt, tool schemas and memories
        # included), so it is ADJUSTED by what the prune removed, never
        # replaced with a messages-only estimate (#260: that under-reported
        # by the whole fixed overhead, and compaction then fired late on
        # exactly the turn a user near the limit was about to send).
        # Best-effort: the estimator is the same chars-based one compaction
        # uses, and real usage replaces the figure on the next turn.
        try:
            # The post-prune list is the pre-prune snapshot with exactly the
            # replacements just applied (the reducer replaces by id), so the
            # delta is what THIS prune removed; a fresh state read could see a
            # concurrent turn's appends and cancel the drop.
            by_id = {m.id: m for m in replacements}
            post_messages = [by_id.get(getattr(m, "id", None), m) for m in messages]
            prune_model = agent._compaction._model_for(thread_id)
            estimate = agent._compaction._estimate_messages_tokens
            before = estimate(messages, prune_model)
            after = estimate(post_messages, prune_model)
            agent._token_tracker.adjust_context_estimate(
                thread_id,
                removed_tokens=max(0, before - after),
                remaining_estimate=after,
                context_model=prune_model,
            )
        except Exception as e:
            logger.debug(
                "Thread %s: post-prune context re-estimate failed: %s", thread_id, e
            )

        logger.info(
            "Thread %s: /prune (%s) complete - pruned=%d, already_pruned=%d, "
            "too_short=%d, chars_saved=%d",
            thread_id,
            mode,
            stats["pruned_count"],
            stats["skipped_already_pruned"],
            stats["skipped_too_short"],
            stats["chars_saved"],
        )

        return {"success": True, **stats}
