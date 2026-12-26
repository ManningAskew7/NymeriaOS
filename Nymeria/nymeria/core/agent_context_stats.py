"""Context-window usage stats and token-usage rehydration.

Extracted from ``NymeriaAgent``. The free functions here no longer depend on
the whole ``NymeriaAgent`` god-object: they take a narrow ``ContextStatsHost``
capability bundle (a ``Protocol``) describing exactly the collaborators and
facade methods they touch. ``NymeriaAgent`` satisfies that Protocol
structurally, so its thin facade methods keep passing ``self`` unchanged and
external callers (chat router, bots, CLI, command_service, agent_compaction)
continue to use ``agent.get_context_stats(thread_id)`` and
``agent._rehydrate_token_usage(thread_id)`` exactly as before. A hand-built
stub satisfies the same Protocol, so each function is unit-testable without
building a ``NymeriaAgent``.

The Protocol seam mirrors ``core/turn_executor.py`` (the ``TurnExecutor``
narrow ``Protocol``), the cleanest such seam in the codebase.

Distinct from ``agent_context.py``, which handles context-window
trimming + RAG indexing.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Protocol, runtime_checkable

from langchain_core.messages import AIMessage

from ..config.model_capabilities import compaction_output_reserve, get_context_limit
from .token_usage import extract_from_message, extract_last_from_messages

logger = logging.getLogger(__name__)


@runtime_checkable
class ContextStatsHost(Protocol):
    """Narrow capability surface the context-stats functions need from a host.

    ``NymeriaAgent`` satisfies this structurally (every member below is a real
    attribute or method on it), so the facade methods pass ``self`` unchanged;
    a hand-built stub satisfies it too, which is what the isolated unit tests
    use. Data collaborators are typed ``Any`` because the functions reach into
    large, partly-private surfaces (e.g. ``_token_tracker._usage``); the facade
    methods carry real signatures because routing through them is what keeps
    the test monkey-patch seams (``NymeriaAgent._rehydrate_token_usage`` etc.)
    intercepting the call.
    """

    # Service collaborators.
    settings: Any
    _token_tracker: Any
    _default_graph: Any
    _compaction: Any
    thread_metadata_manager: Any
    accounts_repo: Any

    # Facade capabilities (kept as host methods so their monkey-patch seams
    # stay live: patching NymeriaAgent._method reroutes these calls).
    def _get_llm_config_for_thread(
        self, thread_id: str = "", acting_user_id: str | None = None
    ) -> Any: ...

    def _rehydrate_token_usage(self, thread_id: str) -> None: ...

    def _extract_tokens_from_response(self, messages: list) -> tuple: ...

    def _compute_turn_usage_and_cost(
        self, thread_id: str, messages: list, llm_config: Any
    ) -> tuple: ...

    def _record_turn_cost(
        self, thread_id: str, user_id: str, cost_usd: Any, cost_unavailable: bool
    ) -> None: ...

    def get_context_cycle_count(self, thread_id: str) -> int: ...

    def _compact_trigger_tokens(
        self,
        model_limit: int,
        threshold: float = 0.8,
        *,
        mode: str = "tokens",
        tokens: int = 200_000,
        output_reserve: Optional[int] = None,
    ) -> int: ...


def rehydrate_token_usage(host: ContextStatsHost, thread_id: str) -> None:
    """
    Estimate token usage from checkpoint messages when tracker has no data.

    This handles the case where the server was restarted and the in-memory
    token tracker is empty, but the thread has conversation history in the
    checkpoint database with usage metadata. Also seeds the cumulative USD
    cost from the persisted ``ThreadMetadata.total_cost_usd_micros``.
    """
    try:
        config = {"configurable": {"thread_id": thread_id}}
        state = host._default_graph.get_state(config)
        messages = state.values.get("messages", [])

        total_input = 0
        total_output = 0

        for msg in messages:
            if not isinstance(msg, AIMessage):
                continue
            inp, out = extract_from_message(msg)
            total_input += inp
            total_output += out

        last_input, _last_output = extract_last_from_messages(messages)

        if total_input or total_output:
            # Cumulative = summed per-call usage across history (consumption);
            # occupancy = the final call's prompt tokens. The high-water index
            # is set past the history so new turns post-restart only count
            # messages added from this point forward. Turn fields stay zeroed
            # with turn_recorded=False (the last turn is unknowable here).
            # The occupancy stamp uses the thread's current effective model:
            # history does not say which model measured the final call, and
            # the current model is the one the estimate will be read against.
            try:
                context_model = host._get_llm_config_for_thread(thread_id).model
            except Exception:  # noqa: BLE001 - stamp is best-effort.
                context_model = None
            host._token_tracker.seed_rehydrated(
                thread_id,
                total_input_tokens=total_input,
                total_output_tokens=total_output,
                context_tokens=last_input,
                message_index=len(messages),
                context_model=context_model,
            )
            logger.debug(
                f"Rehydrated token usage for thread {thread_id}: "
                f"cumulative={total_input}+{total_output}, context={last_input}"
            )

        _rehydrate_cost_from_metadata(host, thread_id)
    except Exception as e:
        logger.debug(f"Could not rehydrate token usage for thread {thread_id}: {e}")


def _seed_cost_from_meta(host: ContextStatsHost, thread_id: str, meta: Any) -> bool:
    """Seed the tracker's cumulative cost from one ThreadMetadata row.

    Returns True when a positive cost was found and seeded (so the caller can
    stop scanning); a missing or zero cost returns False.
    """
    micros = getattr(meta, "total_cost_usd_micros", 0) or 0
    if micros <= 0:
        return False
    usage = host._token_tracker.get_usage(thread_id)
    # Ensure the usage row exists in the tracker so the seeded cost survives
    # the read.
    host._token_tracker._usage.setdefault(thread_id, usage)
    usage.total_cost_usd = float(micros) / 1_000_000.0
    return True


def _rehydrate_cost_from_metadata(host: ContextStatsHost, thread_id: str) -> None:
    """Seed the in-memory cumulative cost from persisted ThreadMetadata.

    Fast path: read the registered thread owner's metadata directly (one DB
    lookup + one file read). Fall back to scanning every user's metadata file
    when the owner is unknown, has no metadata for this thread, or has a zero
    recorded cost: turn cost is persisted under the turn's user_id, which is
    not guaranteed to equal the registered owner (callable, dream-shadow,
    shared, or reassigned threads). The fallback reproduces the original
    "first metadata row wins" scan exactly.
    """
    try:
        manager = getattr(host, "thread_metadata_manager", None)
        if manager is None:
            return

        # Fast path: go straight to the registered owner's metadata file.
        accounts_repo = getattr(host, "accounts_repo", None)
        owner = None
        if accounts_repo is not None:
            try:
                owner = accounts_repo.get_thread_owner(thread_id)
            except Exception:  # noqa: BLE001 - owner lookup is best-effort.
                owner = None
        if owner is not None:
            meta = manager.get_thread(owner, thread_id)
            if meta is not None and _seed_cost_from_meta(host, thread_id, meta):
                return

        # Fallback: scan all users' metadata and stop at the first hit.
        for path in manager.metadata_dir.glob("*.json"):
            user_id = path.stem
            meta = manager.get_thread(user_id, thread_id)
            if meta is None:
                continue
            _seed_cost_from_meta(host, thread_id, meta)
            return
    except Exception as exc:  # noqa: BLE001 - best-effort.
        logger.debug("Cost rehydration skipped for %s: %s", thread_id, exc)


def record_turn_usage(
    host: ContextStatsHost,
    thread_id: str,
    user_id: str,
    messages: list,
    turn_llm_seconds: float | None = None,
) -> tuple[int, int, bool]:
    """Record a finished turn's token usage and USD cost.

    Per-turn tokens are summed across all of the turn's model calls (the same
    message slice the cost calculator prices, via
    ``host._compute_turn_usage_and_cost``); context occupancy comes from the
    final call's prompt tokens. The tracker is always updated: a turn whose
    extraction found nothing records ``turn_recorded=False`` and keeps the
    previous occupancy estimate instead of zeroing the context bar. Factored
    out of the three byte-identical copies that lived inline in ``chat`` and
    ``astream`` (the success and error/overflow paths).

    Returns ``(turn_input_tokens, turn_output_tokens, recorded)`` where
    ``recorded`` mirrors the tracker's ``turn_recorded`` flag, so the
    astream-success caller can gate its debug log on the same condition.
    """
    context_input, _context_output = host._extract_tokens_from_response(messages)
    llm_config_for_cost = host._get_llm_config_for_thread(thread_id)
    turn_input, turn_output, cost_usd, cost_unavailable = (
        host._compute_turn_usage_and_cost(thread_id, messages, llm_config_for_cost)
    )
    recorded = bool(turn_input or turn_output)
    host._token_tracker.record_turn(
        thread_id,
        turn_input_tokens=turn_input,
        turn_output_tokens=turn_output,
        context_tokens=context_input if context_input > 0 else None,
        cost_usd=cost_usd,
        cost_unavailable=cost_unavailable,
        turn_llm_seconds=turn_llm_seconds,
        context_model=getattr(llm_config_for_cost, "model", None),
    )
    host._record_turn_cost(thread_id, user_id, cost_usd, cost_unavailable)
    # Idle compaction times itself off the prompt-cache window this turn's
    # calls proved; derive it here, where the turn's messages are in hand
    # (never raises; getattr because hand-built hosts may lack the manager).
    compaction = getattr(host, "_compaction", None)
    if compaction is not None:
        compaction.note_cache_clock(thread_id, messages, llm_config_for_cost)
    return turn_input, turn_output, recorded


def get_context_stats(host: ContextStatsHost, thread_id: str) -> Dict[str, Any]:
    """
    Get context window usage statistics for a thread.

    Args:
        thread_id: Thread identifier

    Returns:
        Dict with context stats
    """
    usage = host._token_tracker.get_usage(thread_id)

    # If tracker has no data for this thread, try rehydrating from checkpoint.
    # Route through host._rehydrate_token_usage(...) (the facade) -- NOT the
    # free function directly -- to preserve monkey-patch seams in tests that
    # patch NymeriaAgent._rehydrate_token_usage.
    if usage.context_tokens == 0 and usage.total_tokens == 0:
        host._rehydrate_token_usage(thread_id)
        usage = host._token_tracker.get_usage(thread_id)

    # Use per-thread effective model for correct context limit calculation
    llm_config = host._get_llm_config_for_thread(thread_id)
    effective_model = llm_config.model
    model_limit = get_context_limit(effective_model)

    # Token-audit defect #11: after a mid-thread model switch the stored
    # occupancy was measured under the prior model, so dividing it by the
    # new model's limit mixes the two. Re-stamp the figure once for the new
    # model, scaled by the chars-based estimator's ratio on the same
    # messages (#260: the measured figure and its overhead are kept, not
    # replaced by a messages-only estimate; the estimator is model-blind for
    # text, so the ratio departs from 1 only through image sizing). The next
    # real turn replaces it with measured usage. Best-effort: on failure the
    # stale value keeps rendering and the stamp is left unchanged so a later
    # poll retries; the stamp is what stops a second poll from re-scaling.
    if (
        usage.context_tokens > 0
        and usage.context_model
        and usage.context_model != effective_model
    ):
        try:
            config = {"configurable": {"thread_id": thread_id}}
            messages = host._default_graph.get_state(config).values.get("messages", [])
            estimate = host._compaction._estimate_messages_tokens(
                messages, effective_model
            )
            if estimate > 0:
                # Scale the measured figure by the estimator's ratio on the
                # same messages (#260): a plain replacement would drop the
                # fixed prompt overhead the measurement carried.
                old_estimate = host._compaction._estimate_messages_tokens(
                    messages, usage.context_model
                )
                host._token_tracker.rebase_context_estimate(
                    thread_id,
                    old_estimate=old_estimate,
                    new_estimate=estimate,
                    context_model=effective_model,
                )
                usage = host._token_tracker.get_usage(thread_id)
        except Exception as exc:  # noqa: BLE001 - display-only refinement.
            logger.debug(
                "Thread %s: model-switch context re-estimate failed: %s",
                thread_id,
                exc,
            )

    context_used = usage.context_tokens  # Last call's prompt_tokens = actual window usage
    compact_trigger = _resolved_compact_trigger(host, thread_id, llm_config, model_limit)

    return {
        **_sliding_window_position(host, thread_id),
        "thread_id": thread_id,
        "model": effective_model,
        "total_tokens": context_used,
        # This turn's consumption, summed across the turn's model calls.
        # ``turn_recorded=False`` marks the zeros as "extraction found
        # nothing", so clients must not accumulate them into session usage.
        "input_tokens": usage.turn_input_tokens,
        "output_tokens": usage.turn_output_tokens,
        "turn_recorded": usage.turn_recorded,
        # LLM-stream wall time and the derived output rate for the last
        # recorded turn; None when timing or tokens are unknown.
        "turn_llm_seconds": (
            round(usage.turn_llm_seconds, 3) if usage.turn_llm_seconds else None
        ),
        "tokens_per_second": (
            round(usage.turn_output_tokens / usage.turn_llm_seconds, 1)
            if usage.turn_llm_seconds and usage.turn_output_tokens > 0
            else None
        ),
        "cumulative_tokens": usage.total_tokens,
        "context_limit": model_limit,
        "usage_percentage": _usage_percentage(context_used, model_limit),
        "compaction_count": usage.compaction_count,
        "compact_trigger_tokens": compact_trigger,
        "compact_threshold_mode": _resolved_threshold_mode(host, thread_id),
        "last_compaction": usage.last_compaction_at.isoformat() if usage.last_compaction_at else None,
        "context_management": host.settings.context_management,
        "cost_usd_last": usage.last_cost_usd,
        "cost_usd_cumulative": round(usage.total_cost_usd, 6),
        "cost_unavailable": usage.cost_unavailable,
    }


def _usage_percentage(context_used: int, model_limit: int) -> float:
    """Share of the model's context window in use, 0 when the window is unknown."""
    return round(context_used / model_limit * 100, 1) if model_limit else 0


def _resolved_compact_trigger(
    host: ContextStatsHost, thread_id: str, llm_config: Any, model_limit: int
) -> Optional[int]:
    """The thread's auto-compact trigger in tokens; None when it is not active.

    Resolved here (per-thread threshold overrides and the output reserve
    included) so clients can render "until compact" markers without
    re-deriving threshold semantics.
    """
    if not model_limit or host.settings.context_management != "auto_compact":
        return None
    mode, pct, tokens = host._compaction._resolve_threshold_config(thread_id)
    return host._compact_trigger_tokens(
        model_limit,
        pct,
        mode=mode,
        tokens=tokens,
        output_reserve=compaction_output_reserve(
            llm_config.model, getattr(llm_config, "max_tokens", None)
        ),
    )


def _resolved_threshold_mode(host: ContextStatsHost, thread_id: str) -> Optional[str]:
    """How the thread states its auto-compact trigger: ``tokens`` or ``percentage``.

    None when auto-compaction is not the strategy. A client words the trigger
    the way it was configured (``200k`` or ``80%``).
    """
    if host.settings.context_management != "auto_compact":
        return None
    return host._compaction._resolve_threshold_config(thread_id)[0]


def _sliding_window_position(host: ContextStatsHost, thread_id: str) -> Dict[str, int]:
    """Turns held and the turns kept, in sliding-window mode; else nothing.

    Reads the thread's stored messages, so only ``get_context_stats`` calls
    it: mid-turn a client keeps the figures it has. The count is capped at the
    limit, since the trim that enforces it runs after the turn.
    """
    if host.settings.context_management != "sliding_window":
        return {}
    limit = host.settings.sliding_window_cycles
    # 0 is also what a failed read gives: claim no position then.
    cycles = host.get_context_cycle_count(thread_id)
    if cycles <= 0:
        return {}
    return {"context_cycles": min(cycles, limit), "sliding_window_cycles": limit}


def live_context_usage(
    host: ContextStatsHost, thread_id: str, context_tokens: int
) -> Dict[str, Any]:
    """Context-window occupancy as of one model call, for a mid-turn update.

    ``context_tokens`` is that call's provider-reported prompt size, the same
    quantity ``record_turn_usage`` stores as occupancy when the turn ends.
    The keys are a subset of ``get_context_stats`` with the same meaning, so
    a client folds this into the stats it already holds and the figure does
    not move when the end-of-turn stats replace it.

    Display only. The tracker is neither read (mid-turn it still holds the
    previous turn) nor written: compaction decides from its own readings, and
    nothing here may change what it sees.
    """
    llm_config = host._get_llm_config_for_thread(thread_id)
    model_limit = get_context_limit(llm_config.model)
    return {
        "total_tokens": context_tokens,
        "context_limit": model_limit,
        "usage_percentage": _usage_percentage(context_tokens, model_limit),
        "compact_trigger_tokens": _resolved_compact_trigger(
            host, thread_id, llm_config, model_limit
        ),
        "compact_threshold_mode": _resolved_threshold_mode(host, thread_id),
        "context_management": host.settings.context_management,
        "model": llm_config.model,
    }
