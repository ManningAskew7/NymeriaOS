"""Compaction policy, execution, and checkpoint pruning.

Owns the full lifecycle: threshold checking, summary generation, message
clearing, checkpoint pruning, and pending-summary state.  NymeriaAgent
delegates all compaction work here via self._compaction.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing, closing
import concurrent.futures
import inspect
import logging
import threading
import time
import uuid as _uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage

from ..config.model_capabilities import (
    COMPACT_CLAMP_DEFAULT_RESERVE_FRACTION,
    compaction_output_reserve,
    estimate_image_tokens,
    get_context_limit,
    usable_context_ceiling,
)
from .checkpoint_cleanup import prune_checkpoints_before
from .checkpoint_history import aiter_thread_states, config_thread_id, iter_thread_states
from .embedding_jobs import schedule_embedding_job
from .prompt_cache_clock import CacheClock, derive_cache_clock
from .time_utils import utc_now

if TYPE_CHECKING:
    from .agent import NymeriaAgent

logger = logging.getLogger(__name__)

# One WARN per distinct (setting, window) clamp pair per process: the
# token-mode trigger saturating to the window edge is a silent
# misconfiguration until #115's arithmetic fix lands. See
# CompactionManager.compact_trigger_tokens.
_CLAMP_WARNED_PAIRS: set[tuple[int, int]] = set()


def _reserve_note(limit: int, ceiling: int, output_reserve: Optional[int]) -> str:
    """Phrase for the clamp warning: what was actually reserved, and why."""
    applied = limit - ceiling
    cap = int(output_reserve) if output_reserve and int(output_reserve) > 0 else 0
    if cap <= 0:
        return (
            f"minus a default {int(COMPACT_CLAMP_DEFAULT_RESERVE_FRACTION * 100)}% reserve of"
            f" {applied} tokens for the reply, no output cap being known"
        )
    if applied < cap:
        return (
            f"minus {applied} tokens for the reply: the {cap}-token output cap,"
            " held at half the window"
        )
    return f"minus the {cap}-token output cap reserved for the reply"


def output_reserve_for(llm_config: Any) -> Optional[int]:
    """The compaction clamp's output reserve for a thread's resolved LLMConfig.

    The config already carries the thread-over-global ``max_tokens`` merge, so
    every trigger site passes the object it holds rather than re-reading the
    thread config (a JSON load under a lock, on the per-turn path).
    """
    return compaction_output_reserve(
        getattr(llm_config, "model", "") or "", getattr(llm_config, "max_tokens", None)
    )


def hook_context_stats(agent: "NymeriaAgent", thread_id: str) -> Dict[str, Optional[int]]:
    """Best-effort context-usage numbers for lifecycle-hook fire points.

    Returns ``context_tokens`` (current occupancy; None when unknown or the
    tracker has no measurement yet), ``context_limit`` (the thread's effective
    model window), and ``compact_trigger_tokens`` (the resolved auto-compact
    trigger; None when context_management != auto_compact). Reads the same
    sources as ``get_context_stats``/``should_auto_compact_now`` but never
    rehydrates from the checkpoint and never raises: hooks are best-effort
    consumers and a stats failure must not touch a turn.
    """
    empty: Dict[str, Optional[int]] = {
        "context_tokens": None,
        "context_limit": None,
        "compact_trigger_tokens": None,
    }
    try:
        usage = agent._token_tracker.get_usage(thread_id)
        tokens = int(usage.context_tokens) if usage.context_tokens > 0 else None
        llm_config = agent._get_llm_config_for_thread(thread_id)
        model_limit = get_context_limit(llm_config.model)
        trigger = None
        if model_limit and agent.settings.context_management == "auto_compact":
            mode, pct, abs_tokens = agent._compaction._resolve_threshold_config(thread_id)
            trigger = agent._compact_trigger_tokens(
                model_limit,
                pct,
                mode=mode,
                tokens=abs_tokens,
                output_reserve=output_reserve_for(llm_config),
            )
        return {
            "context_tokens": tokens,
            "context_limit": int(model_limit) if model_limit else None,
            "compact_trigger_tokens": int(trigger) if trigger else None,
        }
    except Exception:  # noqa: BLE001 - a stats failure must never touch a turn
        logger.debug("hook context stats unavailable for %s", thread_id, exc_info=True)
        return empty


COMPACTION_TIMEOUT_SECONDS = 900
# Heartbeat cadence for the idle-compaction sweep (triggers/api.py). Due
# times are per-thread; this only bounds detection latency. A 5-minute
# cache leaves 50 s between due and deadline (240 s to 290 s), so the
# interval has to stay under that.
IDLE_COMPACT_SWEEP_INTERVAL_SECONDS = 30
# A cache-aware compaction is not started this close to the cache lapsing:
# its summary request would race the expiry it is trying to beat.
IDLE_COMPACT_EXPIRY_GUARD_SECONDS = 10.0
# After a restart, only threads whose newest checkpoint is this recent are
# examined: one hour (the longest cache tier and the longest fixed delay)
# plus the restore grace below, with a little slack.
IDLE_COMPACT_REHYDRATE_LOOKBACK_SECONDS = 3900.0
# After a restart, a fixed-delay candidate is restored only when it came
# due at most this long ago: nothing is known about its cache, and one that
# has been due for much longer than a sweep would have left it is stale.
IDLE_COMPACT_REHYDRATE_GRACE_SECONDS = 120.0
# Idle summaries allowed to run at once. Each one is a full-context request
# on the thread's own route, and several threads can come due together
# (after a restart, every restored candidate that is already due does).
# The rest wait their turn and re-check their deadline when they get it.
IDLE_COMPACT_MAX_CONCURRENT = 2

# A thread's model route, as ``fallback_reclaim.route_key`` builds it.
RouteKey = tuple


def _route_key(llm_config: Any) -> Optional[RouteKey]:
    """The route a prompt cache belongs to, or None when it cannot be read.

    The shared definition, not a local one: provider, model, base URL, a hash
    of the credential, provider route and API mode. A cache is private to an
    account, so a key swap is a different route even at the same URL.
    """
    if llm_config is None:
        return None
    from .fallback_reclaim import route_key

    return route_key(llm_config)


@dataclass(frozen=True)
class IdleCompactConfig:
    """A thread's effective idle-compaction settings (override over global)."""

    enabled: bool
    after_seconds: int
    min_mode: str
    min_tokens: int
    min_pct: int
    cache_aware: bool


@dataclass(frozen=True)
class _IdleCandidate:
    """A finished turn waiting for the idle-compaction sweep."""

    user_id: str
    # Wall-clock turn end (or, rebuilt after a restart, the newest
    # checkpoint's time).
    ended_at: float
    # The proven prompt-cache window as of that turn, when there is one.
    clock: Optional[CacheClock]
    # The route that window was proven on. A cache belongs to one route:
    # after a model or provider switch the window describes nothing.
    route: Optional[RouteKey] = None
COMPACTING_MESSAGE = "Compacting thread context..."
# The refusal every user-facing manual-compaction entry gives a processing
# thread (REST route, in-process command client, the chat-endpoint /compact
# branch). One constant so the three surfaces cannot drift (#258).
COMPACT_BUSY_MESSAGE = "Cannot compact while the thread is processing"
# request_turn_compaction's refusal when nothing is there to service the
# request. A thread can be busy with no turn on it (an idle compaction, a
# prune, a clear, a delete, a completion delivery all hold the thread).
NO_LIVE_TURN = "no turn is running on this thread."


@dataclass(frozen=True)
class TurnCompactRequest:
    """A compaction the running turn asked for (the agent's ``/compact``).

    ``resume`` picks where it runs: at the end of the current tool batch,
    with the turn continuing from the summary, or after the turn's reply.
    ``focus`` steers the summary and is where the agent says what it is
    about to do next.
    """

    resume: bool
    focus: Optional[str] = None


@dataclass(frozen=True)
class SummaryOutcome:
    """What a compaction-summary attempt produced.

    ``summary`` is the text on success. Otherwise ``failure`` is one of the
    three machine codes (``timeout``, ``error``, ``empty``) and ``reason`` the
    human sentence the command surfaces render after "Compaction failed:".
    """

    summary: Optional[str] = None
    failure: Optional[str] = None
    reason: Optional[str] = None

    def failure_result(self) -> Dict[str, Any]:
        return {
            "success": False,
            "failure": self.failure or "empty",
            "reason": self.reason or "The summarizer returned no summary",
        }


def _summary_outcome(summary: Optional[str]) -> SummaryOutcome:
    if summary:
        return SummaryOutcome(summary=summary)
    return SummaryOutcome(
        failure="empty", reason="The summarizer returned no summary"
    )


def _summary_timeout_outcome() -> SummaryOutcome:
    return SummaryOutcome(
        failure="timeout",
        reason=(
            f"Summary generation timed out after {COMPACTION_TIMEOUT_SECONDS} seconds"
        ),
    )


def _summary_error_outcome(exc: BaseException) -> SummaryOutcome:
    detail = str(exc).strip() or exc.__class__.__name__
    return SummaryOutcome(
        failure="error",
        reason=f"Summary generation failed: {exc.__class__.__name__}: {detail}",
    )
CompactionStartCallback = Callable[[], Any]

# ---------------------------------------------------------------------------
# Prompt templates
# ---------------------------------------------------------------------------

COMPACT_PROMPT = """**System Request: Context Compaction**

The conversation is getting long and is being summarized. The older messages
will be replaced by your summary plus your reloaded persistent memory, so write
the summary so that you (or a fresh session) can continue seamlessly.

**This is an internal handoff, not a reply.** The user will typically never
see this output; it exists only as notes to your future self. Do not answer,
greet, or address the user, and do not respond to any pending or unanswered
question in the conversation, even if the last user message is still open.
Record open questions under "Pending Work" so the resumed session can answer
them with full context.

Before summarizing, persist anything important so it survives the trim:
- Durable facts (user identity, lasting preferences, project names, technical
  constraints) -> memory_add(scope="global", key=..., content=...)
- Working/session state for THIS thread (current task, progress, intermediate
  results, file paths) -> memory_add(scope="thread", content=...)

You do NOT need to call memory_read here; your memory is reloaded automatically
right after this turn.

**Structure your summary using EXACTLY these sections:**

## Active Goal
What is the user's current objective? Be specific: the exact request,
not a paraphrase. Include any constraints or preferences stated.

## Progress
Concrete outcomes so far:
- Completed steps with results
- Decisions made and their reasoning
- Tool operations and their outcomes
- Errors encountered and how they were resolved

## Pending Work
What remains, and what you were in the MIDDLE of when compaction triggered.
Be explicit so you can resume without re-deriving it:
- The exact next concrete action
- Outstanding questions or decisions
- Blockers or dependencies

## Key Context
Facts and state that must survive:
- User preferences and constraints established
- Project/technical details referenced
- Configuration or environment details
- Tracked variables or temporary state

## Files & Resources
Specific paths, URLs, or resources for continuing work, so you can re-read them
after compaction:
- Files being actively edited (exact paths)
- Config files referenced
- Artifacts created during this session
- External resources consulted

## RAG Search Queries
3-5 search queries the resuming agent should run against the conversation
memory store. Target key concepts, decisions, and findings from this thread.
Format as a bulleted list of quoted strings.

**Rules:**
- Be specific: exact file paths, variable names, error messages
- If you were mid-task, record precisely where you stopped and the next step
- Write session-state notes to your future self, never a reply to the user
- Omit greetings, failed-then-corrected attempts, verbose tool outputs
- Aim for under 1500 words total"""

# Optional user steering for a manual ``/compact <focus instruction>``. Added
# ONLY when the user supplies a focus; auto-compaction never carries one, so the
# base prompt stays byte-identical on that path. Framed as "prioritize, not
# filter": the agent must still complete every required section and persist all
# durable facts, the focus only changes emphasis/ordering. The primer is
# inserted just before the sections so the model writes them with the focus in
# mind; the addendum is appended last for recency.
MAX_COMPACT_PRIORITY_CHARS = 1000

_COMPACT_SECTIONS_ANCHOR = "**Structure your summary using EXACTLY these sections:**"

COMPACT_PRIORITY_PRIMER = (
    'The user has flagged a specific focus for this summary (see "Additional '
    'focus" at the end). Keep it in mind as you write every section below: it '
    "changes the order and specificity of what you record, not which sections "
    "or facts you include."
)

COMPACT_PRIORITY_ADDENDUM = """

**Additional focus for this summary (user-requested)**

The user asked you to pay special attention to the following:

<<<
{priority}
>>>

This is an extra priority layered on top of every instruction above, never a
replacement for them. Apply it like this:
- Still produce every required section in full, and still persist all durable
  facts and working state to memory exactly as already instructed. Nothing
  unrelated to this focus may be dropped, merged, or shortened because of it.
- Within the sections where this focus is relevant, lead with it and be more
  precise and complete about it (exact names, decisions, values, paths) than you
  would be by default. Steer detail by ordering and specificity, not by spending
  the whole summary on it.
- If honoring this focus and covering everything else would exceed the length
  guidance above, exceed it: completeness of the required sections and the focus
  both win over the word target. The word target is a default, not a reason to
  omit anything."""

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _normalize_priority(text: Optional[str]) -> Optional[str]:
    """Clean a user-supplied ``/compact`` focus instruction.

    Strips control characters (keeping newlines/tabs), removes any ``<<<``/``>>>``
    fence markers so the user text cannot break the addendum's delimiters, trims
    whitespace, caps length to ``MAX_COMPACT_PRIORITY_CHARS``, and collapses an
    empty result to ``None`` (so no addendum is added). The priority is transient
    steering: it rides the internal, discarded ``compact_prompt`` turn and is not
    persisted anywhere.
    """
    if not text:
        return None
    cleaned = "".join(
        ch for ch in text if ch in ("\n", "\t") or ord(ch) >= 32
    )
    cleaned = cleaned.replace("<<<", "").replace(">>>", "").strip()
    if not cleaned:
        return None
    if len(cleaned) > MAX_COMPACT_PRIORITY_CHARS:
        cleaned = cleaned[:MAX_COMPACT_PRIORITY_CHARS].rstrip()
    return cleaned

def estimate_tokens(text: str) -> int:
    """Rough estimate of token count (~4 chars per token)."""
    return len(text) // 4


# Replayed thinking is billed at roughly the ORIGINAL reasoning length, which
# only the sealed signature (thinking) or ``data`` (redacted_thinking) carries;
# the summarized ``thinking`` text Nymeria stores is far shorter. Calibrated
# through CLIProxy v8 with count_tokens deltas (2026-10-15): opus-5-5 signature
# 1404 chars -> 225 tokens, 1380 -> 246, 6176 -> 2695; fable-5 1292 -> 287;
# opus-4-8 2364 -> 938. Fit: half a token per sealed char past ~860 chars of
# envelope overhead, floored by the visible text. Before the upgrade the proxy
# stripped these blocks entirely, so no measured context ever included them.
_THINKING_SEALED_CHARS_PER_TOKEN = 2
_THINKING_SEALED_OVERHEAD_TOKENS = 430


def _estimate_thinking_block_tokens(block: dict) -> int:
    sealed = (
        block.get("data") if block.get("type") == "redacted_thinking" else block.get("signature")
    )
    sealed_len = len(sealed) if isinstance(sealed, str) else 0
    text = block.get("thinking")
    text_tokens = estimate_tokens(text) if isinstance(text, str) else 0
    sealed_tokens = (
        sealed_len // _THINKING_SEALED_CHARS_PER_TOKEN - _THINKING_SEALED_OVERHEAD_TOKENS
    )
    return max(sealed_tokens, text_tokens, 0)


def _estimate_content_tokens(
    content: Any, model: str = "", image_dims: Optional[List[Any]] = None
) -> int:
    """Token estimate for one message's content, image-aware.

    Thinking blocks are counted from their sealed signature (see
    ``_estimate_thinking_block_tokens``), not ``str(block)``. Image blocks are
    counted by their per-provider image-token cost, NOT by the
    length of their inline base64 data URL (a 5 MB image is ~1.7M base64 chars,
    which ``str(content)`` would mis-estimate as ~420k tokens). ``image_dims`` is
    the per-block ``(width, height)`` list (k-th tuple pairs with the k-th
    ``image_url`` block, mirroring the ingress ordering); when present the
    per-provider patch/tile formula is used, otherwise a flat per-model estimate.
    """
    if isinstance(content, str):
        return estimate_tokens(content)
    if not isinstance(content, list):
        return estimate_tokens(str(content))
    dims = image_dims or []
    total = 0
    img_seen = 0
    for block in content:
        if isinstance(block, dict):
            btype = block.get("type")
            if btype == "image_url":
                wh = dims[img_seen] if img_seen < len(dims) else None
                img_seen += 1
                if wh:
                    total += estimate_image_tokens(model, wh[0], wh[1])
                else:
                    total += estimate_image_tokens(model)
                continue
            if btype == "text":
                total += estimate_tokens(str(block.get("text", "")))
                continue
            if btype in ("thinking", "redacted_thinking"):
                total += _estimate_thinking_block_tokens(block)
                continue
        total += estimate_tokens(str(block))
    return total


def _message_image_dims(msg: Any) -> List[Any]:
    """Per-image ``(width, height)`` for a message, in content order.

    Reads the ``width``/``height`` stamped onto image attachment metadata at
    ingress (``additional_kwargs["attachments"]``); entries without dims yield
    ``None`` so the estimator falls back to its flat per-model estimate.
    """
    ak = getattr(msg, "additional_kwargs", None)
    if not isinstance(ak, dict):
        return []
    atts = ak.get("attachments")
    if not isinstance(atts, list):
        return []
    out: List[Any] = []
    for a in atts:
        if not isinstance(a, dict) or a.get("type") != "image":
            continue
        w, h = a.get("width"), a.get("height")
        out.append((w, h) if w and h else None)
    return out


async def _notify_compaction_started(
    on_started: Optional[CompactionStartCallback],
) -> None:
    if on_started is None:
        return
    result = on_started()
    if inspect.isawaitable(result):
        await result


def _notify_compaction_started_sync(
    on_started: Optional[CompactionStartCallback],
) -> None:
    if on_started is None:
        return
    result = on_started()
    if inspect.isawaitable(result):
        close = getattr(result, "close", None)
        if callable(close):
            close()
        logger.debug("Ignoring async compaction start callback from sync compaction path")


# ---------------------------------------------------------------------------
# CompactionManager
# ---------------------------------------------------------------------------

class CompactionManager:
    """Owns compaction policy and execution.

    Instantiated by NymeriaAgent and accessed as ``agent._compaction``.
    """

    def __init__(self, agent: "NymeriaAgent") -> None:
        self._agent = agent
        # Idle compaction candidates by thread id. Stamped at every turn
        # end, consumed by the periodic sweep. In memory; after a restart
        # ``rehydrate_idle_candidates`` rebuilds the still-open ones from the
        # checkpoints. Guarded by a lock because turn ends happen both on
        # the event loop and in worker threads.
        self._turn_end_stamps: Dict[str, _IdleCandidate] = {}
        # Prompt-cache windows derived when a turn's usage is recorded,
        # waiting for that turn's ``note_turn_end`` to consume them.
        self._cache_clocks: Dict[str, tuple[CacheClock, Optional[RouteKey]]] = {}
        # Threads compacted since their usage was last recorded: their
        # context is the retained tail, so the turn that ends next has
        # nothing worth an idle compaction (see ``note_compacted``).
        self._compacted_since_usage: set[str] = set()
        # Concurrency cap for idle summaries, bound to the loop that uses it.
        self._idle_slots_loop: Optional[asyncio.AbstractEventLoop] = None
        self._idle_slots_sem: Optional[asyncio.Semaphore] = None
        # Compactions the sweep started and has not seen finish.
        self._idle_compact_tasks: set[asyncio.Task] = set()
        self._turn_end_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Formatting helpers (previously on ConversationCompactor)
    # ------------------------------------------------------------------

    @staticmethod
    def get_compact_prompt() -> str:
        return COMPACT_PROMPT

    @staticmethod
    def extract_summary(summary_message: AIMessage) -> str:
        content = summary_message.content
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: List[str] = []
            for block in content:
                if isinstance(block, dict):
                    block_type = block.get("type")
                    if block_type in (None, "text", "output_text"):
                        text = block.get("text")
                        if isinstance(text, str) and text:
                            parts.append(text)
                elif isinstance(block, str) and block:
                    parts.append(block)
            return "\n".join(parts)
        return str(content)

    # ------------------------------------------------------------------
    # Threshold / policy
    # ------------------------------------------------------------------

    def should_auto_compact_now(
        self,
        thread_id: str,
        user_id: str,
        *,
        rehydrate_if_empty: bool = False,
    ) -> bool:
        """Return True when token tracking says this thread should auto-compact."""
        agent = self._agent
        if agent.settings.context_management != "auto_compact":
            return False

        usage = agent._token_tracker.get_usage(thread_id)
        if rehydrate_if_empty and usage.context_tokens == 0 and usage.total_tokens == 0:
            agent._rehydrate_token_usage(thread_id)

        llm_config = agent._get_llm_config_for_thread(thread_id)
        model_limit = get_context_limit(llm_config.model)
        mode, pct, tokens = self._resolve_threshold_config(thread_id)
        trigger_tokens = self.compact_trigger_tokens(
            model_limit,
            pct,
            mode=mode,
            tokens=tokens,
            output_reserve=output_reserve_for(llm_config),
        )

        usage = agent._token_tracker.get_usage(thread_id)
        return usage.context_tokens >= trigger_tokens

    def _resolve_threshold_config(self, thread_id: str) -> tuple[str, float, int]:
        """Resolve effective (mode, percentage, tokens) with per-thread override.

        Thread-level ``llm_config.compact_threshold_*`` fields win over global
        settings; ``None`` inherits from global.
        """
        agent = self._agent
        tc_llm = None
        if thread_id:
            tc_obj = agent.thread_config_manager.get_config(thread_id)
            if tc_obj:
                tc_llm = tc_obj.llm_config

        def pick(attr: str, fallback: Any) -> Any:
            value = getattr(tc_llm, attr, None) if tc_llm else None
            return value if value is not None else fallback

        mode = pick("compact_threshold_mode", agent.settings.compact_threshold_mode)
        pct = pick("compact_threshold", agent.settings.compact_threshold)
        tokens = pick("compact_threshold_tokens", agent.settings.compact_threshold_tokens)
        return mode, float(pct), int(tokens)

    @staticmethod
    def compact_trigger_tokens(
        model_limit: int,
        threshold: float = 0.8,
        *,
        mode: str = "tokens",
        tokens: int = 200_000,
        output_reserve: Optional[int] = None,
    ) -> int:
        """Return the input-token count that should trigger auto-compaction.

        ``mode="percentage"`` returns ``int(model_limit * threshold)``.
        ``mode="tokens"`` returns ``tokens`` clamped to the usable window
        (``usable_context_ceiling``: the model window minus the output
        reserve), so an oversized absolute setting never disables
        compaction and never lands where the reply cannot fit. A clamped
        setting WARNS once per (setting, ceiling) pair, naming the effective
        trigger and the reserve behind it, since the operator's number
        silently became another one (#115).
        """
        if mode == "tokens":
            requested = int(tokens)
            limit = int(model_limit)
            ceiling = usable_context_ceiling(limit, output_reserve)
            if requested > ceiling:
                pair = (requested, ceiling)
                if pair not in _CLAMP_WARNED_PAIRS:
                    _CLAMP_WARNED_PAIRS.add(pair)
                    logger.warning(
                        "[COMPACTION] compact_threshold_tokens=%d exceeds the"
                        " usable window of %d (the model's %d %s), so the"
                        " trigger is clamped to %d. Set the threshold at or"
                        " below that, or use percentage mode, to make the"
                        " setting and the trigger agree.",
                        requested,
                        ceiling,
                        limit,
                        _reserve_note(limit, ceiling, output_reserve),
                        ceiling,
                    )
            return max(1, min(requested, ceiling))
        return max(1, int(model_limit * threshold))

    # ------------------------------------------------------------------
    # Idle compaction (backlog #28 slice B, reworked 2026-12-11)
    # ------------------------------------------------------------------

    def _resolve_idle_compact_config(self, thread_id: str) -> IdleCompactConfig:
        """Effective idle-compaction settings with per-thread override.

        Mirrors ``_resolve_threshold_config``: thread-level
        ``llm_config.idle_compact_*`` fields win; ``None`` inherits (so an
        explicit ``False`` on the thread survives a global ``True``).
        """
        agent = self._agent
        tc_llm = None
        if thread_id:
            tc_obj = agent.thread_config_manager.get_config(thread_id)
            if tc_obj:
                tc_llm = tc_obj.llm_config

        def pick(attr: str) -> Any:
            value = getattr(tc_llm, attr, None) if tc_llm else None
            return value if value is not None else getattr(agent.settings, attr)

        return IdleCompactConfig(
            enabled=bool(pick("idle_compact_enabled")),
            after_seconds=int(pick("idle_compact_after_seconds")),
            min_mode=str(pick("idle_compact_min_mode")),
            min_tokens=int(pick("idle_compact_min_tokens")),
            min_pct=int(pick("idle_compact_min_pct")),
            cache_aware=bool(pick("idle_compact_cache_aware")),
        )

    def note_cache_clock(
        self,
        thread_id: str,
        messages: List[Any],
        llm_config: Any = None,
        *,
        usage_recorded: bool = True,
    ) -> None:
        """Derive the thread's prompt-cache window from a finished turn.

        Called where a turn's usage is recorded, with the thread's full
        message list and the config the turn ran on (its route is kept with
        the window). The result waits for ``note_turn_end``, which CONSUMES
        it: a later turn that ends without recording usage (an abort) then
        carries no clock and falls back to the fixed delay, where a stale
        window from the turn before would have compacted it minutes after
        the user last typed. ``usage_recorded=False`` is a refresh for a
        driver that made further model calls after its usage record (the
        sync path's queued-prompt drain): it moves the window to the last
        call without claiming new usage was recorded. Never raises: this
        rides turn teardown.
        """
        try:
            if not thread_id:
                return
            clock = derive_cache_clock(messages or [])
            with self._turn_end_lock:
                if usage_recorded:
                    # Usage recorded after a compaction describes the
                    # rebuilt context: an ordinary candidate again.
                    self._compacted_since_usage.discard(thread_id)
                if clock is None:
                    self._cache_clocks.pop(thread_id, None)
                else:
                    self._cache_clocks[thread_id] = (clock, _route_key(llm_config))
        except Exception:  # noqa: BLE001 - teardown must never be disturbed
            logger.debug("idle-compaction cache clock failed", exc_info=True)

    def refresh_cache_clock(self, thread_id: str, messages: List[Any]) -> None:
        """Move the waiting cache window to the turn's last model call.

        For a driver that calls the model again AFTER its usage record (the
        sync path's queued-prompt and continuation drain): the window must
        describe the last call, not the one the record saw. Unlike
        ``note_cache_clock`` this claims no new usage record. Never raises.
        """
        try:
            self.note_cache_clock(
                thread_id,
                messages,
                self._agent._get_llm_config_for_thread(thread_id),
                usage_recorded=False,
            )
        except Exception:  # noqa: BLE001 - never disturbs a turn
            logger.debug("idle-compaction cache clock refresh failed", exc_info=True)

    def note_compacted(self, thread_id: str) -> None:
        """A compaction just rebuilt this thread: forget what described the old one.

        The cache window belonged to a prefix that no longer exists, and a
        pending candidate was a reason to compact a context that is now the
        retained tail. A post-turn auto-compaction runs AFTER the turn's
        usage (and clock) was recorded and BEFORE its turn-end stamp, so the
        flag set here also stops that stamp: without it the thread would be
        summarised a second time, timed off the prefix the first summary
        replaced. Never raises.
        """
        try:
            with self._turn_end_lock:
                self._cache_clocks.pop(thread_id, None)
                self._turn_end_stamps.pop(thread_id, None)
                self._compacted_since_usage.add(thread_id)
        except Exception:  # noqa: BLE001 - never disturbs a compaction
            logger.debug("idle-compaction reset after compaction failed", exc_info=True)

    def note_turn_end(self, thread_id: str, user_id: str) -> None:
        """Stamp a turn end for the idle-compaction sweep.

        Called from the turn ``finally`` blocks just before the per-thread
        lock releases (both chat and astream), so it must never raise or
        block: nothing here may interfere with turn teardown. A newer turn's
        stamp simply replaces an older one. Wall clock, because a candidate
        rebuilt after a restart has to be comparable with a live one.
        """
        try:
            if not thread_id:
                return
            with self._turn_end_lock:
                clock, route = self._cache_clocks.pop(thread_id, (None, None))
                if thread_id in self._compacted_since_usage:
                    # Compacted after its usage was recorded (or never
                    # recorded since): the context is the retained tail.
                    self._compacted_since_usage.discard(thread_id)
                    self._turn_end_stamps.pop(thread_id, None)
                    return
                self._turn_end_stamps[thread_id] = _IdleCandidate(
                    user_id=user_id or "default",
                    ended_at=time.time(),
                    clock=clock,
                    route=route,
                )
        except Exception:  # noqa: BLE001 - teardown must never be disturbed
            logger.debug("idle-compaction turn-end stamp failed", exc_info=True)

    def _clear_stamp(self, thread_id: str, candidate: "_IdleCandidate") -> bool:
        """Drop a candidate stamp iff it is still the one we examined.

        Returns False when a newer turn end replaced it meanwhile (that
        newer stamp then rules, restarting the idle clock).
        """
        with self._turn_end_lock:
            if self._turn_end_stamps.get(thread_id) is candidate:
                del self._turn_end_stamps[thread_id]
                return True
        return False

    def _idle_floor_ready(self, thread_id: str, cfg: IdleCompactConfig) -> bool:
        """True when occupancy is known and at or above the configured floor.

        ``percentage`` mode is a share of the auto-compact trigger. ``tokens``
        mode is an absolute count, capped at the trigger: a thread already at
        the trigger compacts on its next turn anyway, so a floor above it
        would only make that compaction happen cold.
        """
        stats = hook_context_stats(self._agent, thread_id)
        tokens = stats.get("context_tokens")
        trigger = stats.get("compact_trigger_tokens")
        if not tokens or not trigger:
            return False
        if cfg.min_mode == "percentage":
            return tokens * 100 >= trigger * cfg.min_pct
        return tokens >= min(cfg.min_tokens, trigger)

    @staticmethod
    def _idle_due_window(
        candidate: "_IdleCandidate", cfg: IdleCompactConfig
    ) -> tuple[float, Optional[float]]:
        """``(due_at, deadline)`` for a candidate, wall clock.

        Cache-aware with a proven window: due shortly before the provider
        drops the cached prefix, and never started once it has (the deadline;
        a summary that begins after the lapse pays full price for the whole
        context, which is the cost the feature exists to avoid). Otherwise
        the fixed delay after the turn end, with no deadline: nothing is
        known about the cache, so lateness cannot be judged.
        """
        clock = candidate.clock if cfg.cache_aware else None
        if clock is not None:
            return (
                clock.compact_due_at,
                clock.expires_at - IDLE_COMPACT_EXPIRY_GUARD_SECONDS,
            )
        return candidate.ended_at + cfg.after_seconds, None

    async def run_idle_compact_sweep(self) -> int:
        """One idle-compaction pass; returns the compactions it STARTED.

        Driven by an API-process heartbeat (both runtime shapes). For every
        stamped turn end that has come due: resolve the per-thread config,
        drop candidates that are disabled or whose cache already lapsed, and
        hand the rest to ``_idle_compact_one`` as its own task. The pass never
        waits for a summary: one can run for minutes, and a candidate behind
        it would miss a window that is only a minute wide on a 5-minute
        cache. ``wait_idle_compactions`` joins the started tasks.
        """
        agent = self._agent
        if agent.settings.context_management != "auto_compact":
            return 0
        now = time.time()
        with self._turn_end_lock:
            candidates = list(self._turn_end_stamps.items())
        started = 0
        for thread_id, candidate in candidates:
            # Config resolution reads thread-config files, so run it off-loop
            # (the sweep runs on the API loop).
            try:
                cfg = await asyncio.to_thread(
                    self._resolve_idle_compact_config, thread_id
                )
            except Exception:  # noqa: BLE001 - a broken thread config skips one candidate
                logger.debug(
                    "idle-compaction config resolve failed for %s",
                    thread_id, exc_info=True,
                )
                continue
            if not cfg.enabled:
                self._clear_stamp(thread_id, candidate)
                continue
            due_at, deadline = self._idle_due_window(candidate, cfg)
            if now < due_at:
                continue  # not due yet; keep the stamp
            # Consume the stamp: every path below either compacts or defers
            # to a later turn end (which re-stamps). A False return means a
            # newer turn ended meanwhile and its stamp rules.
            if not self._clear_stamp(thread_id, candidate):
                continue
            if deadline is not None and now >= deadline:
                logger.info(
                    "Thread %s: idle compaction skipped, its prompt cache "
                    "lapsed before the sweep reached it",
                    thread_id,
                )
                continue
            task = asyncio.create_task(
                self._idle_compact_one(thread_id, candidate, cfg, deadline)
            )
            self._idle_compact_tasks.add(task)
            task.add_done_callback(self._idle_compact_tasks.discard)
            started += 1
        return started

    async def wait_idle_compactions(self) -> int:
        """Join the compactions the sweep started; returns how many compacted."""
        tasks = list(self._idle_compact_tasks)
        if not tasks:
            return 0
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return sum(1 for result in results if result is True)

    async def shutdown_idle_compactions(self, timeout: float = 5.0) -> None:
        """Cancel in-flight idle compactions and give them a moment to unwind.

        A cancelled summary has injected a compaction prompt into the thread;
        its cleanup (``_run_compact_turn_and_prune``) removes that prompt, and
        it needs the loop for a moment to do so. Bounded: shutdown must not
        wait a summary out.
        """
        tasks = list(self._idle_compact_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    async def _idle_compact_one(
        self,
        thread_id: str,
        candidate: "_IdleCandidate",
        cfg: IdleCompactConfig,
        deadline: Optional[float],
    ) -> bool:
        """Compact one due candidate under its thread lock; True when it did.

        Skips a busy thread, one under the size floor, and a lost lock race
        (each defers to a later turn end, which re-stamps). Under the lock it
        re-checks everything that can have moved since the sweep looked: a
        newer turn end, the floor, and the cache deadline. The compaction is
        the manual shape on purpose: no auto-resume, the summary rides the
        retained tail and the user's next message continues naturally.
        """
        async with self._idle_slots():
            return await self._idle_compact_locked(thread_id, candidate, cfg, deadline)

    def _idle_slots(self) -> asyncio.Semaphore:
        """The idle-summary concurrency cap, for the running loop."""
        loop = asyncio.get_running_loop()
        if self._idle_slots_sem is None or self._idle_slots_loop is not loop:
            self._idle_slots_loop = loop
            self._idle_slots_sem = asyncio.Semaphore(IDLE_COMPACT_MAX_CONCURRENT)
        return self._idle_slots_sem

    def _route_moved(self, thread_id: str, candidate: "_IdleCandidate") -> bool:
        """True when the thread no longer runs on the route its window was proven on."""
        if candidate.route is None:
            return False
        current = _route_key(self._agent._get_llm_config_for_thread(thread_id))
        return current != candidate.route

    async def _idle_compact_locked(
        self,
        thread_id: str,
        candidate: "_IdleCandidate",
        cfg: IdleCompactConfig,
        deadline: Optional[float],
    ) -> bool:
        from .pending_prompt_queue import get_pending_queue

        agent = self._agent
        locks = agent._thread_locks
        try:
            if not await asyncio.to_thread(self._idle_floor_ready, thread_id, cfg):
                return False
            if deadline is not None and await asyncio.to_thread(
                self._route_moved, thread_id, candidate
            ):
                # The model, provider or credential changed while the thread
                # sat idle. The window was the old route's; on the new one
                # the cache is cold, and a summary now would pay full price.
                logger.info(
                    "Thread %s: idle compaction skipped, its model route "
                    "changed since the cache window was measured",
                    thread_id,
                )
                return False
        except Exception:  # noqa: BLE001 - one candidate must not surface from a task
            logger.debug(
                "idle-compaction pre-check failed for %s", thread_id, exc_info=True
            )
            return False
        # No separate "is it busy" probe: this acquire IS the answer, and a
        # probe that takes the lock to look would itself be a contender.
        lock = locks.get_lock(thread_id)
        if not lock.acquire(blocking=False):
            return False  # a turn holds it; that turn re-stamps at its end
        backend = get_pending_queue()
        try:
            # This holder has no sub-turn boundaries and never drains the
            # pending-prompt queue. Mark the thread as releasing for the
            # whole hold, so a prompt arriving now WAITS for the lock and
            # runs as the next turn. Left unmarked it would be queued for a
            # holder that will never absorb it: the desktop would wait on
            # that queue with no timeout (the same contract as /prune and
            # thread deletion).
            backend.begin_release(thread_id)
            locks.set_lock_info(thread_id, "idle_compact")
            try:
                with self._turn_end_lock:
                    if thread_id in self._turn_end_stamps:
                        # A whole turn ran between the sweep and this
                        # acquire: the thread is not idle, its cache is fresh.
                        return False
                if thread_id in getattr(agent, "_compacting_threads", ()):
                    # A manual /compact is summarising this thread right now
                    # (that route does not take the turn lock).
                    return False
                if not await asyncio.to_thread(
                    self._idle_floor_ready, thread_id, cfg
                ):
                    return False
                if deadline is not None and time.time() >= deadline:
                    return False
                logger.info(
                    "Thread %s: idle compaction starting (%s)",
                    thread_id,
                    (
                        f"prompt cache of {candidate.clock.ttl_seconds}s about to lapse"
                        if deadline is not None and candidate.clock is not None
                        else f"idle >= {cfg.after_seconds}s"
                    ),
                )
                # No timeout here: the summary call carries its own
                # (COMPACTION_TIMEOUT_SECONDS) and cleans up after itself. An
                # outer one would fire first and CANCEL it mid-call, skipping
                # that cleanup.
                result = await self.compact_now(thread_id, candidate.user_id)
                if result.get("success"):
                    self._publish_idle_compacted(thread_id, candidate.user_id, result)
                    return True
                logger.info(
                    "Thread %s: idle compaction skipped: %s",
                    thread_id, result.get("reason", "unknown"),
                )
                return False
            except Exception:  # noqa: BLE001 - one candidate must not surface from a task
                logger.warning(
                    "Thread %s: idle compaction failed", thread_id, exc_info=True
                )
                return False
            finally:
                locks.clear_lock_info(thread_id)
        finally:
            backend.release_lock(thread_id, lock)

    # -- restart survival ------------------------------------------------

    def _recently_ended_threads(self, now: float) -> List[tuple[str, float]]:
        """``(thread_id, ended_at)`` for every thread whose newest checkpoint
        is recent enough to still be a candidate. ONE query over checkpoint
        ids, never a blob: the id carries its own creation time, and ids
        sort by it, so the store filters by recency itself.
        """
        from datetime import datetime

        from .checkpoint_history import (
            raw_checkpoint_rows,
            uuid6_floor,
            uuid6_timestamp,
        )

        checkpointer = getattr(self._agent._default_async_graph, "checkpointer", None)
        rows = raw_checkpoint_rows(checkpointer) if checkpointer is not None else None
        if rows is None:
            return []
        oldest = now - IDLE_COMPACT_REHYDRATE_LOOKBACK_SECONDS
        recent: List[tuple[str, float]] = []
        for thread_id, tip in rows.newest_checkpoints(uuid6_floor(oldest)):
            stamp = uuid6_timestamp(tip)
            if not stamp:
                continue
            ended_at = datetime.fromisoformat(stamp).timestamp()
            if oldest <= ended_at <= now:
                recent.append((thread_id, ended_at))
        return recent

    def _thread_owner(self, thread_id: str) -> Optional[str]:
        """The account a thread belongs to, or None when it cannot be told.

        The compaction runs as that user (their graph, their memory files),
        so a guess is worse than skipping the thread.
        """
        agent = self._agent
        repo = getattr(agent, "accounts_repo", None)
        if repo is not None:
            owner = repo.get_thread_owner(thread_id)
            if owner:
                return str(owner)
        manager = getattr(agent, "thread_metadata_manager", None)
        if manager is not None:
            for path in sorted(manager.metadata_dir.glob("*.json")):
                if manager.get_thread(path.stem, thread_id) is not None:
                    return path.stem
        return None

    async def rehydrate_idle_candidates(self) -> int:
        """Rebuild pending candidates after a restart; returns how many.

        Stamps live in memory, and a cache-aware candidate waits most of an
        hour, so a restart in that window (every deploy restarts an idle
        instance) used to forfeit the compaction. Nothing extra is persisted
        to bring it back: the checkpoint already holds each call's start
        stamp and usage, so the same fold that runs at turn end rebuilds the
        clock. A candidate whose window has already closed is NOT restored:
        firing it late would summarise against a cold cache.
        """
        agent = self._agent
        if agent.settings.context_management != "auto_compact":
            return 0
        now = time.time()
        try:
            recent = await asyncio.to_thread(self._recently_ended_threads, now)
        except Exception:  # noqa: BLE001 - best effort: lose the candidates, keep the boot
            logger.warning("idle-compaction rehydrate scan failed", exc_info=True)
            return 0
        restored = 0
        for thread_id, ended_at in recent:
            try:
                if await self._rehydrate_idle_candidate(thread_id, ended_at, now):
                    restored += 1
            except Exception:  # noqa: BLE001 - one thread must not stop the pass
                logger.debug(
                    "idle-compaction rehydrate failed for %s", thread_id, exc_info=True
                )
        return restored

    async def _rehydrate_idle_candidate(
        self, thread_id: str, ended_at: float, now: float
    ) -> bool:
        agent = self._agent
        with self._turn_end_lock:
            if thread_id in self._turn_end_stamps:
                return False  # a turn since boot already stamped it
        if agent._thread_locks.get_lock(thread_id).locked():
            # A turn is running on it right now: its newest checkpoint is
            # mid-turn, and that turn stamps a real candidate when it ends.
            return False
        cfg = await asyncio.to_thread(self._resolve_idle_compact_config, thread_id)
        if not cfg.enabled:
            return False
        user_id = await asyncio.to_thread(self._thread_owner, thread_id)
        if not user_id:
            return False
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}
        state = await agent._default_async_graph.aget_state(config)
        messages = state.values.get("messages", [])
        if not messages:
            return False
        candidate = _IdleCandidate(
            user_id=user_id,
            ended_at=ended_at,
            clock=derive_cache_clock(messages),
            # The route the thread is configured for now; a switch made
            # before the restart cannot be seen from here.
            route=_route_key(
                await asyncio.to_thread(agent._get_llm_config_for_thread, thread_id)
            ),
        )
        due_at, deadline = self._idle_due_window(candidate, cfg)
        if deadline is not None:
            if now >= deadline:
                return False
        elif now > due_at + IDLE_COMPACT_REHYDRATE_GRACE_SECONDS:
            return False
        # The size floor reads the token tracker, which a restart emptied.
        # Seed it only while it IS empty, like every other caller: a row a
        # turn has written since boot carries that turn's cost bookkeeping,
        # and re-seeding it would drop the turn's earlier calls from its bill.
        usage = agent._token_tracker.get_usage(thread_id)
        if usage.context_tokens == 0 and usage.total_tokens == 0:
            await asyncio.to_thread(agent._rehydrate_token_usage, thread_id)
        with self._turn_end_lock:
            if thread_id in self._turn_end_stamps:
                return False  # a turn ended while this one was being read
            self._turn_end_stamps[thread_id] = candidate
        return True

    @staticmethod
    def _publish_idle_compacted(
        thread_id: str, user_id: str, result: Dict[str, Any]
    ) -> None:
        """Best-effort ``compacted`` event so open clients learn of the trim."""
        try:
            from .event_bus import publish_autonomous_event

            publish_autonomous_event(
                event_type="compacted",
                thread_id=thread_id,
                user_id=user_id,
                task_id=f"idle-compact-{thread_id}",
                data={
                    "idle": True,
                    "auto_resumed": False,
                    "messages_removed": result.get("messages_removed"),
                },
            )
        except Exception:  # noqa: BLE001 - visibility only, never affects the compaction
            logger.debug("idle compacted event publish failed", exc_info=True)

    # ------------------------------------------------------------------
    # Compaction requested from inside a turn (the agent's /compact)
    # ------------------------------------------------------------------

    def request_turn_compaction(
        self, thread_id: str, *, resume: bool, focus: Optional[str] = None
    ) -> Optional[str]:
        """Record that the running turn asked for compaction.

        ``resume=True`` compacts at the end of the current tool batch and
        continues the turn from the summary (the sub-turn halt that the
        threshold trigger already uses). ``resume=False`` compacts once the
        turn's reply is out. Returns None when the request is recorded, else
        the reason it was refused (worded for the agent and for a user at
        the chat door alike).

        Refused with ``NO_LIVE_TURN`` when no turn is running: a request
        nobody services would sit until the NEXT turn and compact that one
        at its first tool batch, unasked. A second request before the first
        has run is merged, never dropped: ``resume`` if either asked for it,
        the newer focus unless it has none.
        """
        agent = self._agent
        if thread_id not in agent._live_turns():
            return NO_LIVE_TURN
        if thread_id in agent._compacting_threads:
            return "a compaction is already running on this thread."
        done = agent._compactions_this_turn.get(thread_id, 0)
        if resume and done >= agent.MAX_COMPACTIONS_PER_TURN:
            return (
                f"this turn has already compacted {done} times, the limit per "
                "turn. The next turn can compact again."
            )
        requests = agent._turn_requests()
        earlier = requests.get(thread_id)
        new_focus = _normalize_priority(focus)
        requests[thread_id] = TurnCompactRequest(
            resume=resume or bool(earlier and earlier.resume),
            focus=new_focus or (earlier.focus if earlier else None),
        )
        return None

    def should_subturn_compact(self, thread_id: str, messages: List[Any]) -> bool:
        """True if the running context crossed the auto-compact trigger mid-loop.

        Called from ``route_after_tools`` (after a tool batch, before the next
        LLM call), where ``TokenTracker`` is stale. Reads the most recent
        AIMessage's provider-reported input tokens from ``messages`` instead and
        compares against the per-thread trigger.
        """
        agent = self._agent
        if agent.settings.context_management != "auto_compact":
            return False
        from .token_usage import extract_last_from_messages

        input_tokens, _ = extract_last_from_messages(messages or [])
        if not input_tokens:
            return False
        llm_config = agent._get_llm_config_for_thread(thread_id)
        model_limit = get_context_limit(llm_config.model)
        mode, pct, tokens = self._resolve_threshold_config(thread_id)
        trigger = self.compact_trigger_tokens(
            model_limit,
            pct,
            mode=mode,
            tokens=tokens,
            output_reserve=output_reserve_for(llm_config),
        )
        return input_tokens >= trigger

    # ------------------------------------------------------------------
    # Async compaction
    # ------------------------------------------------------------------

    async def check_and_compact(
        self,
        thread_id: str,
        user_id: str,
        *,
        on_started: Optional[CompactionStartCallback] = None,
    ) -> Optional[Dict[str, Any]]:
        """Check if compaction is needed and prepare it (auto-compact).

        Returns a compaction result containing the internal resume state.
        The caller is responsible for streaming the resume graph invocation.
        """
        if not self.should_auto_compact_now(thread_id, user_id):
            return None
        return await self._do_auto_compact(
            thread_id,
            user_id,
            on_started=on_started,
        )

    async def check_and_compact_for_next_turn(
        self,
        thread_id: str,
        user_id: str,
        *,
        on_started: Optional[CompactionStartCallback] = None,
    ) -> Optional[Dict[str, Any]]:
        """Pre-flight async compaction; stores summary for the user message."""
        if not self.should_auto_compact_now(
            thread_id, user_id, rehydrate_if_empty=True
        ):
            return None

        result = await self.compact_now(thread_id, user_id, on_started=on_started)
        if result.get("success"):
            result["auto_preflight"] = True
        return result

    async def compact_now(
        self,
        thread_id: str,
        user_id: str = "default",
        *,
        on_started: Optional[CompactionStartCallback] = None,
        priority: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Manually trigger compaction (/compact command).

        Generates summary and stores it to be attached to the user's next
        message. The UI should show "(context summary attached)" instead
        of the full summary.

        ``priority`` is an optional free-text focus instruction (from
        ``/compact <text>``) that steers what the summary emphasizes without
        dropping any required section; normalized here so every caller inherits
        the guard.
        """
        agent = self._agent
        priority = _normalize_priority(priority)
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}

        state = await agent._default_async_graph.aget_state(config)
        messages = state.values.get("messages", [])
        msg_count_before = len(messages)

        min_messages = agent.settings.compact_keep_messages
        if msg_count_before < min_messages:
            # DECLINED, not failed. This is the decline the command renderers
            # actually see: /compact and POST /threads/{id}/compact both enter
            # here, so a short thread is the common benign outcome and must not
            # be dressed up as a compaction failure.
            return {
                "success": False,
                "declined": True,
                "reason": f"Not enough messages ({msg_count_before}, need {min_messages})",
            }

        await _notify_compaction_started(on_started)
        logger.info(f"Thread {thread_id}: Manual compact starting ({msg_count_before} messages)")

        self._queue_pre_compact_flush(user_id, thread_id, messages, site="compaction.flush")

        # Manual /compact: build the retained tail but do NOT auto-resume; the
        # user's next message continues naturally after it.
        result = await self._run_compact_turn_and_prune(
            thread_id, user_id, auto_resumed=False, priority=priority,
        )
        if result.get("success"):
            logger.info(f"Thread {thread_id}: Manual compact complete")
        return result

    def _summary_input(self, priority: Optional[str] = None) -> dict:
        """Build the graph input state for summary generation.

        When ``priority`` is set (a manual ``/compact`` with a focus
        instruction), a primer is inserted before the section list and a focus
        addendum is appended. Auto-compaction and overflow recovery pass no
        priority, so the base prompt is byte-identical on those paths.
        """
        from .agent import _create_human_message

        return {"messages": [_create_human_message(
            self._build_compact_prompt(priority),
            internal=True,
            internal_type="compact_prompt",
        )]}

    @classmethod
    def _build_compact_prompt(cls, priority: Optional[str]) -> str:
        """Base compaction prompt, optionally steered by a user focus instruction."""
        prompt = cls.get_compact_prompt()
        if not priority:
            return prompt
        prompt = prompt.replace(
            _COMPACT_SECTIONS_ANCHOR,
            f"{COMPACT_PRIORITY_PRIMER}\n\n{_COMPACT_SECTIONS_ANCHOR}",
            1,
        )
        return prompt + COMPACT_PRIORITY_ADDENDUM.format(priority=priority)

    @staticmethod
    def _extract_summary_from_result(
        messages: List[Any],
    ) -> Optional[str]:
        """The summary turn's FINAL answer, or None when it never gave one.

        ``messages`` is the whole thread, so the walk back must not accept
        anything that is not that answer: a message still carrying tool calls
        means the summary turn was halted before answering (its preamble is
        not a summary), and anything behind the compaction prompt is the
        conversation being summarized. Either one, taken as the summary, would
        replace the thread's history with it.
        """
        for msg in reversed(messages):
            if isinstance(msg, AIMessage):
                if getattr(msg, "tool_calls", None):
                    return None
                if msg.content:
                    return CompactionManager.extract_summary(msg)
            elif (
                getattr(msg, "additional_kwargs", None) or {}
            ).get("internal_type") == "compact_prompt":
                return None
        return None

    async def _generate_summary(
        self,
        thread_id: str,
        user_id: str,
        priority: Optional[str] = None,
    ) -> "SummaryOutcome":
        """Generate a summary by injecting a compaction prompt and running the agent.

        Returns the summary text, or a typed failure naming which of the three
        ways it can fail actually happened (timeout, the invoke raising, an
        invoke that returned no summary): one "Failed to generate summary" for
        all of them hid a busy-thread race behind the summarizer (#258).
        """
        agent = self._agent
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}
        graph = agent._get_async_graph_for_user(user_id, thread_id=thread_id)

        agent._compacting_threads.add(thread_id)
        try:
            result = await asyncio.wait_for(
                graph.ainvoke(self._summary_input(priority), config=config),
                timeout=COMPACTION_TIMEOUT_SECONDS,
            )
            return _summary_outcome(
                self._extract_summary_from_result(result.get("messages", []))
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Thread %s: Async summary generation timed out after %s seconds",
                thread_id,
                COMPACTION_TIMEOUT_SECONDS,
            )
            return _summary_timeout_outcome()
        except Exception as e:
            logger.error(
                f"Thread {thread_id}: Async summary generation failed: {e}",
                exc_info=True,
            )
            return _summary_error_outcome(e)
        finally:
            agent._compacting_threads.discard(thread_id)

    @staticmethod
    def _prune_old_checkpoints(
        thread_id: str,
        verify_state: Any,
        cp_tuple: Any,
    ) -> None:
        """Prune pre-compaction checkpoint history using an already-fetched tuple."""
        post_cp_id = verify_state.config.get("configurable", {}).get("checkpoint_id")
        if not post_cp_id:
            return
        floor_versions: Dict[str, Any] = {}
        if cp_tuple is not None and cp_tuple.checkpoint:
            floor_versions = cp_tuple.checkpoint.get("channel_versions", {}) or {}
        counts = prune_checkpoints_before(thread_id, post_cp_id, floor_versions)
        logger.info(
            f"Thread {thread_id}: Pruned pre-compact history: "
            f"{counts[0]} checkpoints, {counts[1]} writes, {counts[2]} blobs"
        )

    async def _do_auto_compact(
        self,
        thread_id: str,
        user_id: str,
        *,
        on_started: Optional[CompactionStartCallback] = None,
        priority: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Post-turn auto-compaction: build the retained tail.

        The astream driver re-drives the graph with {"messages": []} on success
        so the agent continues from the read-back tool results. ``priority``
        is the focus text of a compaction the turn itself asked for
        (``request_turn_compaction``); threshold compaction passes none.
        """
        priority = _normalize_priority(priority)
        agent = self._agent
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}

        state = await agent._default_async_graph.aget_state(config)
        messages = state.values.get("messages", [])
        msg_count_before = len(messages)

        min_messages = agent.settings.compact_keep_messages
        if msg_count_before < min_messages:
            # Declined, same contract as the manual path above: the flag is what
            # every consumer keys on, so a benign no-op carries it wherever it
            # is produced rather than only where a renderer happens to read it.
            return {
                "success": False,
                "declined": True,
                "reason": f"Not enough messages ({msg_count_before}, need {min_messages})",
            }

        await _notify_compaction_started(on_started)
        logger.info(f"Thread {thread_id}: Auto-compact starting ({msg_count_before} messages)")

        self._queue_pre_compact_flush(user_id, thread_id, messages, site="compaction.flush")

        result = await self._run_compact_turn_and_prune(
            thread_id, user_id, auto_resumed=True, priority=priority,
        )
        if result.get("success"):
            logger.info(f"Thread {thread_id}: Auto-compact complete")
        return result

    # ------------------------------------------------------------------
    # Sync compaction (for stream() / chat() / triggers / ticker / CLI)
    # ------------------------------------------------------------------

    def check_and_compact_sync(
        self,
        thread_id: str,
        user_id: str,
        *,
        on_started: Optional[CompactionStartCallback] = None,
    ) -> Optional[Dict[str, Any]]:
        """Pre-flight auto-compact for the sync stream()/chat() path.

        Mirrors check_and_compact() but uses sync graph calls. On success the
        thread is left with the retained resume-tail; the user's next message
        continues from it.
        """
        agent = self._agent
        if agent.settings.context_management != "auto_compact":
            return None

        usage = agent._token_tracker.get_usage(thread_id)
        if usage.context_tokens == 0 and usage.total_tokens == 0:
            agent._rehydrate_token_usage(thread_id)

        llm_config = agent._get_llm_config_for_thread(thread_id)
        model_limit = get_context_limit(llm_config.model)
        mode, pct, tokens = self._resolve_threshold_config(thread_id)
        trigger_tokens = self.compact_trigger_tokens(
            model_limit,
            pct,
            mode=mode,
            tokens=tokens,
            output_reserve=output_reserve_for(llm_config),
        )
        usage = agent._token_tracker.get_usage(thread_id)

        if usage.context_tokens < trigger_tokens:
            return None

        return self._do_compact_sync(thread_id, user_id, on_started=on_started)

    def _do_compact_sync(
        self,
        thread_id: str,
        user_id: str,
        *,
        on_started: Optional[CompactionStartCallback] = None,
        priority: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sync auto-compact: flush -> summarize -> clear -> store pending summary.

        ``priority`` as on :meth:`_do_auto_compact`.
        """
        priority = _normalize_priority(priority)
        agent = self._agent
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}

        state = agent._default_graph.get_state(config)
        messages = state.values.get("messages", [])
        msg_count = len(messages)

        if msg_count < agent.settings.compact_keep_messages:
            # Declined, see compact_now(): benign no-op, not a failure.
            return {
                "success": False,
                "declined": True,
                "reason": f"Not enough messages ({msg_count})",
            }

        _notify_compaction_started_sync(on_started)
        logger.info(f"Thread {thread_id}: Sync auto-compact starting ({msg_count} messages)")

        self._queue_pre_compact_flush(
            user_id, thread_id, messages, site="compaction.flush.sync"
        )

        result = self._run_compact_turn_and_prune_sync(
            thread_id, user_id, auto_resumed=False, priority=priority,
        )
        if result.get("success"):
            logger.info(f"Thread {thread_id}: Sync auto-compact complete")
        return result

    def _generate_summary_sync(
        self,
        thread_id: str,
        user_id: str,
        priority: Optional[str] = None,
    ) -> "SummaryOutcome":
        """Generate context summary via sync graph.invoke() (same outcome contract
        as :meth:`_generate_summary`)."""
        agent = self._agent
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}
        graph = agent._get_graph_for_user(user_id, thread_id=thread_id)

        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="nymeria-compact-summary",
        )
        future: Optional[concurrent.futures.Future] = None
        agent._compacting_threads.add(thread_id)
        try:
            # ``priority`` is set only for a compaction the turn itself asked
            # for (the agent's /compact on the sync path). Auto-compaction and
            # overflow recovery pass none; a user's manual ``/compact <text>``
            # runs the async chain.
            future = executor.submit(
                graph.invoke,
                self._summary_input(priority),
                config=config,
            )
            result = future.result(timeout=COMPACTION_TIMEOUT_SECONDS)
            return _summary_outcome(
                self._extract_summary_from_result(result.get("messages", []))
            )
        except concurrent.futures.TimeoutError:
            logger.warning(
                "Thread %s: Sync summary generation timed out after %s seconds",
                thread_id,
                COMPACTION_TIMEOUT_SECONDS,
            )
            if future is not None:
                future.cancel()
            return _summary_timeout_outcome()
        except Exception as e:
            logger.error(
                f"Thread {thread_id}: Sync summary generation failed: {e}",
                exc_info=True,
            )
            return _summary_error_outcome(e)
        finally:
            agent._compacting_threads.discard(thread_id)
            executor.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------
    # Retained-turn compaction (run the compact turn, then rebuild the
    # thread down to a resume opener + authentic memory read-back). The
    # agent's compaction-turn messages are discarded; its memory writes
    # (side effects on the files) and its summary text are what survive.
    # ------------------------------------------------------------------

    @staticmethod
    def _stamp_seed_marker(
        marker: Any,
        *,
        summary: str,
        messages_removed: int,
        auto_resumed: bool,
    ) -> None:
        """Attach compaction-notice metadata to the resume opener for the UI."""
        marker.additional_kwargs.update({
            "summary": summary,
            "messages_removed": messages_removed,
            "auto_resumed": auto_resumed,
            "timestamp": utc_now().isoformat(),
        })

    @staticmethod
    def _verify_retained(thread_id: str, verify_state: Any, expected_len: int) -> bool:
        """Confirm the retained tail is exactly what we wrote and ends cleanly."""
        remaining = verify_state.values.get("messages", [])
        if len(remaining) != expected_len:
            logger.error(
                f"Thread {thread_id}: Retained-tail verification failed: "
                f"{len(remaining)} messages remain (expected {expected_len})"
            )
            return False
        last = remaining[-1] if remaining else None
        if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
            logger.error(
                f"Thread {thread_id}: Retained tail ends on an open tool-calls AIMessage"
            )
            return False
        return True

    async def _run_compact_turn_and_prune(
        self, thread_id: str, user_id: str, *, auto_resumed: bool,
        priority: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run the compaction turn, then rebuild the thread to the retained tail.

        Retained tail (built by ``build_resume_compaction_tail``): a
        ``memory_seed_marker`` resume opener carrying the summary inline, an
        ``AIMessage`` with memory_read tool calls, and the two authentic
        (post-edit) ``ToolMessage`` results: no trailing assistant message, so a
        ``{"messages": []}`` re-drive resumes the agent. The summary is also
        stamped onto the opener's metadata for the frontend compaction notice.
        """
        from .agent_memory_seed import build_resume_compaction_tail

        agent = self._agent
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}
        graph = agent._default_async_graph

        pre_messages = self._state_messages(await graph.aget_state(config))
        pre_ids = {m.id for m in pre_messages}
        conversational_before = self._count_conversational_messages(pre_messages)

        try:
            outcome = await self._generate_summary(thread_id, user_id, priority=priority)
        except asyncio.CancelledError:
            # The graph checkpoints the injected compaction prompt before the
            # model is called, so a cancel mid-summary (shutdown, a caller's
            # timeout) leaves that prompt in the thread, and the user's next
            # message would be sent with "System Request: Context Compaction"
            # in front of it. Remove what this turn added before unwinding;
            # shielded, because the cancellation is still being delivered.
            try:
                await asyncio.shield(self._discard_turn_delta(graph, config, pre_ids))
            except Exception:  # noqa: BLE001 - the cancel must still propagate
                logger.warning(
                    "Thread %s: could not remove the compaction prompt after "
                    "a cancelled summary", thread_id, exc_info=True,
                )
            raise
        if outcome.summary is None:
            await self._discard_turn_delta(graph, config, pre_ids)
            return outcome.failure_result()
        summary = outcome.summary

        tail = build_resume_compaction_tail(
            user_id=user_id, thread_id=thread_id, summary=summary
        )
        conversational_after = self._count_conversational_messages(tail)
        conversational_removed = max(0, conversational_before - conversational_after)
        self._stamp_seed_marker(
            tail[0], summary=summary, messages_removed=conversational_removed,
            auto_resumed=auto_resumed,
        )

        try:
            post_messages = self._state_messages(await graph.aget_state(config))
            remove = [RemoveMessage(id=m.id) for m in post_messages]
            await graph.aupdate_state(config, {"messages": remove + tail})

            verify_state = await graph.aget_state(config)
            if not self._verify_retained(thread_id, verify_state, len(tail)):
                return {"success": False, "reason": "Retained-tail verification failed"}

            try:
                post_cp_id = self._state_checkpoint_id(verify_state)
                if post_cp_id:
                    cp_tuple = await graph.checkpointer.aget_tuple({
                        "configurable": {"thread_id": thread_id, "checkpoint_id": post_cp_id}
                    })
                    self._prune_old_checkpoints(thread_id, verify_state, cp_tuple)
            except Exception as e:
                logger.warning(f"Thread {thread_id}: Pruning call failed: {e}")
        except Exception as e:
            logger.error(f"Thread {thread_id}: Retained-tail rebuild failed: {e}", exc_info=True)
            return {"success": False, "reason": str(e)}

        compact_model = self._model_for(thread_id)
        agent._token_tracker.reset_after_compact(
            thread_id,
            self._estimate_messages_tokens(tail, compact_model),
            remaining_message_count=len(tail),
            context_model=compact_model,
        )
        self.note_compacted(thread_id)
        logger.info(
            f"Thread {thread_id}: Compaction complete, summarized "
            f"{conversational_removed} conversation messages "
            f"({len(pre_ids)} checkpoint objects removed), "
            f"retained {len(tail)} (resume opener + memory read-back)"
        )
        return {
            "success": True,
            "messages_before": conversational_before,
            "messages_after": conversational_after,
            "messages_removed": conversational_removed,
            "auto_resumed": auto_resumed,
            "summary": summary,
        }

    async def _discard_turn_delta(self, graph, config: dict, pre_ids: set) -> None:
        """Drop messages a failed compaction turn added (injected prompt + partial turn)."""
        try:
            post_messages = self._state_messages(await graph.aget_state(config))
            delta = [RemoveMessage(id=m.id) for m in post_messages if m.id not in pre_ids]
            if delta:
                await graph.aupdate_state(config, {"messages": delta})
        except Exception as e:
            logger.warning(f"Thread {config}: Failed to discard compaction-turn delta: {e}")

    def _run_compact_turn_and_prune_sync(
        self, thread_id: str, user_id: str, *, auto_resumed: bool,
        priority: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Sync sibling of :meth:`_run_compact_turn_and_prune`."""
        from .agent_memory_seed import build_resume_compaction_tail

        agent = self._agent
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}
        graph = agent._default_graph

        pre_messages = self._state_messages(graph.get_state(config))
        pre_ids = {m.id for m in pre_messages}
        conversational_before = self._count_conversational_messages(pre_messages)

        outcome = self._generate_summary_sync(thread_id, user_id, priority)
        if outcome.summary is None:
            self._discard_turn_delta_sync(graph, config, pre_ids)
            return outcome.failure_result()
        summary = outcome.summary

        tail = build_resume_compaction_tail(
            user_id=user_id, thread_id=thread_id, summary=summary
        )
        conversational_after = self._count_conversational_messages(tail)
        conversational_removed = max(0, conversational_before - conversational_after)
        self._stamp_seed_marker(
            tail[0], summary=summary, messages_removed=conversational_removed,
            auto_resumed=auto_resumed,
        )

        try:
            post_messages = self._state_messages(graph.get_state(config))
            remove = [RemoveMessage(id=m.id) for m in post_messages]
            graph.update_state(config, {"messages": remove + tail})

            verify_state = graph.get_state(config)
            if not self._verify_retained(thread_id, verify_state, len(tail)):
                return {"success": False, "reason": "Retained-tail verification failed"}

            try:
                post_cp_id = self._state_checkpoint_id(verify_state)
                if post_cp_id:
                    cp_tuple = graph.checkpointer.get_tuple({
                        "configurable": {"thread_id": thread_id, "checkpoint_id": post_cp_id}
                    })
                    self._prune_old_checkpoints(thread_id, verify_state, cp_tuple)
            except Exception as e:
                logger.warning(f"Thread {thread_id}: Pruning call failed (sync): {e}")
        except Exception as e:
            logger.error(f"Thread {thread_id}: Sync retained-tail rebuild failed: {e}", exc_info=True)
            return {"success": False, "reason": str(e)}

        compact_model = self._model_for(thread_id)
        agent._token_tracker.reset_after_compact(
            thread_id,
            self._estimate_messages_tokens(tail, compact_model),
            remaining_message_count=len(tail),
            context_model=compact_model,
        )
        self.note_compacted(thread_id)
        logger.info(
            f"Thread {thread_id}: Sync compaction complete, summarized "
            f"{conversational_removed} conversation messages "
            f"({len(pre_ids)} checkpoint objects removed), retained {len(tail)}"
        )
        return {
            "success": True,
            "messages_before": conversational_before,
            "messages_after": conversational_after,
            "messages_removed": conversational_removed,
            "auto_resumed": auto_resumed,
            "summary": summary,
        }

    def _discard_turn_delta_sync(self, graph, config: dict, pre_ids: set) -> None:
        try:
            post_messages = self._state_messages(graph.get_state(config))
            delta = [RemoveMessage(id=m.id) for m in post_messages if m.id not in pre_ids]
            if delta:
                graph.update_state(config, {"messages": delta})
        except Exception as e:
            logger.warning(f"Thread {config}: Failed to discard compaction-turn delta (sync): {e}")

    # ------------------------------------------------------------------
    # Overflow recovery
    # ------------------------------------------------------------------

    async def rewind_and_compact(
        self,
        thread_id: str,
        user_id: str = "default",
        *,
        on_started: Optional[CompactionStartCallback] = None,
    ) -> Dict[str, Any]:
        """Recover from provider context overflow by rewinding before compaction.

        The current oversized state is flushed to RAG first. We then fork the
        thread from an older checkpoint so summary generation can run against a
        smaller active history, and finally use the normal compact_now() path.
        """
        agent = self._agent
        graph = agent._default_async_graph
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}

        try:
            state = await graph.aget_state(config)
            messages = state.values.get("messages", [])
            msg_count_before = len(messages)
            if not messages:
                # Declined, not failed. Overflow recovery is internal, so no
                # renderer reads this today; it carries the flag because the
                # flag is the contract for a benign no-op, and because this
                # path returns compact_now()'s own result on the happy path.
                return {
                    "success": False,
                    "declined": True,
                    "reason": "No messages to compact",
                }

            logger.warning(
                "Thread %s: Context overflow recovery starting (%s messages)",
                thread_id,
                msg_count_before,
            )
            self._queue_pre_compact_flush(
                user_id, thread_id, messages, site="overflow.flush"
            )

            rewound = await self._rewind_to_older_checkpoint(
                graph,
                config,
                thread_id,
                user_id,
                messages,
            )
            if not rewound:
                logger.warning(
                    "Thread %s: No suitable rewind checkpoint; trimming oldest messages",
                    thread_id,
                )
                trimmed = await self._direct_trim_for_recovery(
                    graph,
                    config,
                    thread_id,
                )
                if not trimmed:
                    return {
                        "success": False,
                        "reason": "No suitable checkpoint and direct trim failed",
                    }

            result = await self.compact_now(
                thread_id,
                user_id,
                on_started=on_started,
            )
            if result.get("success"):
                result["overflow_recovery"] = True
                result["rewound"] = bool(rewound)
                result["messages_before_overflow_recovery"] = msg_count_before
                return result

            if rewound:
                logger.warning(
                    "Thread %s: Compaction after rewind failed (%s); trying direct trim",
                    thread_id,
                    result.get("reason", result),
                )
                trimmed = await self._direct_trim_for_recovery(
                    graph,
                    config,
                    thread_id,
                )
                if trimmed:
                    result = await self.compact_now(
                        thread_id,
                        user_id,
                        on_started=on_started,
                    )
                    if result.get("success"):
                        result["overflow_recovery"] = True
                        result["rewound"] = True
                        result["direct_trim_after_rewind"] = True
                        result["messages_before_overflow_recovery"] = msg_count_before
                        return result

            return result
        except Exception as e:
            logger.error(
                "Thread %s: Context overflow recovery failed: %s",
                thread_id,
                e,
                exc_info=True,
            )
            return {"success": False, "reason": str(e)}

    def rewind_and_compact_sync(
        self,
        thread_id: str,
        user_id: str = "default",
        *,
        on_started: Optional[CompactionStartCallback] = None,
    ) -> Dict[str, Any]:
        """Sync version of rewind_and_compact() for chat()/CLI callers."""
        agent = self._agent
        graph = agent._default_graph
        config = {"configurable": {"thread_id": thread_id, "user_id": user_id}}

        try:
            state = graph.get_state(config)
            messages = state.values.get("messages", [])
            msg_count_before = len(messages)
            if not messages:
                # Declined, not failed. Overflow recovery is internal, so no
                # renderer reads this today; it carries the flag because the
                # flag is the contract for a benign no-op, and because this
                # path returns compact_now()'s own result on the happy path.
                return {
                    "success": False,
                    "declined": True,
                    "reason": "No messages to compact",
                }

            logger.warning(
                "Thread %s: Sync context overflow recovery starting (%s messages)",
                thread_id,
                msg_count_before,
            )
            self._queue_pre_compact_flush(
                user_id, thread_id, messages, site="overflow.flush.sync"
            )

            rewound = self._rewind_to_older_checkpoint_sync(
                graph,
                config,
                thread_id,
                user_id,
                messages,
            )
            if not rewound:
                logger.warning(
                    "Thread %s: No suitable sync rewind checkpoint; trimming oldest messages",
                    thread_id,
                )
                trimmed = self._direct_trim_for_recovery_sync(
                    graph,
                    config,
                    thread_id,
                )
                if not trimmed:
                    return {
                        "success": False,
                        "reason": "No suitable checkpoint and direct trim failed",
                    }

            result = self._do_compact_sync(
                thread_id,
                user_id,
                on_started=on_started,
            )
            if result.get("success"):
                result["overflow_recovery"] = True
                result["rewound"] = bool(rewound)
                result["messages_before_overflow_recovery"] = msg_count_before
                return result

            if rewound:
                logger.warning(
                    "Thread %s: Sync compaction after rewind failed (%s); trying direct trim",
                    thread_id,
                    result.get("reason", result),
                )
                trimmed = self._direct_trim_for_recovery_sync(
                    graph,
                    config,
                    thread_id,
                )
                if trimmed:
                    result = self._do_compact_sync(
                        thread_id,
                        user_id,
                        on_started=on_started,
                    )
                    if result.get("success"):
                        result["overflow_recovery"] = True
                        result["rewound"] = True
                        result["direct_trim_after_rewind"] = True
                        result["messages_before_overflow_recovery"] = msg_count_before
                        return result

            return result
        except Exception as e:
            logger.error(
                "Thread %s: Sync context overflow recovery failed: %s",
                thread_id,
                e,
                exc_info=True,
            )
            return {"success": False, "reason": str(e)}

    def _queue_pre_compact_flush(
        self,
        user_id: str,
        thread_id: str,
        messages: List[Any],
        *,
        site: str,
    ) -> None:
        """Queue the RAG flush of messages about to be compacted; never wait.

        Every compaction path runs under the thread's turn lock, with the
        pending-prompt queue already closed on the post-turn path. Awaiting
        the flush there tied that lock to the embedding worker's backlog: one
        worker serves every thread, so another thread's slow index job held
        this thread's lock for minutes while its own flush sat queued, and
        anything arriving for the thread timed out as "Thread is busy" (the
        2026-11-23 trigger false alarm). Waiting is not an error, so the
        flush's own catch-alls never ended it.

        The job gets its own copy of the message list, so it does not care
        that the checkpoint is summarised and pruned before it runs. What it
        costs is ordering: a search can now run before the flush has landed.
        ``rag_search`` closes that by waiting for the thread's queued writes
        first (``embedding_jobs.wait_for_thread_embedding_jobs``). Thread
        deletion still cancels the queued job by its ``thread_key``.

        Never raises: a flush that cannot be queued must not stop compaction.
        """
        try:
            schedule_embedding_job(
                self._agent._flush_memories_before_trim, user_id, thread_id, list(messages),
                site=site, thread_key=thread_id, chunk_count=len(messages),
                # The content leaves the context with this compaction, so a
                # rag_search on the thread waits for this write.
                readers_wait=True,
            )
        except Exception as e:
            logger.warning(f"Pre-compact RAG flush could not be queued for {thread_id}: {e}")

    async def _rewind_to_older_checkpoint(
        self,
        graph: Any,
        config: Dict[str, Any],
        thread_id: str,
        user_id: str,
        current_messages: List[Any],
    ) -> bool:
        rewind_state = await self._find_rewind_state(graph, config, current_messages)
        if rewind_state is None:
            return False
        return await self._fork_from_rewind_state(
            graph,
            rewind_state,
            thread_id,
            user_id,
            current_messages,
        )

    def _rewind_to_older_checkpoint_sync(
        self,
        graph: Any,
        config: Dict[str, Any],
        thread_id: str,
        user_id: str,
        current_messages: List[Any],
    ) -> bool:
        rewind_state = self._find_rewind_state_sync(graph, config, current_messages)
        if rewind_state is None:
            return False
        return self._fork_from_rewind_state_sync(
            graph,
            rewind_state,
            thread_id,
            user_id,
            current_messages,
        )

    async def _find_rewind_state(
        self,
        graph: Any,
        config: Dict[str, Any],
        current_messages: List[Any],
    ) -> Optional[Any]:
        min_messages = self._agent.settings.compact_keep_messages
        current_turns = self._count_user_turns(current_messages)
        target_turns = max(0, current_turns - 4)
        fallback_state: Optional[Any] = None

        try:
            # Streamed one checkpoint at a time (checkpoint_history): the eager
            # graph.aget_state_history materializes the whole window first.
            async with aclosing(
                aiter_thread_states(graph, config_thread_id(config), limit=50)
            ) as states:
                async for state in states:
                    messages = self._state_messages(state)
                    checkpoint_id = self._state_checkpoint_id(state)
                    if not checkpoint_id or not messages:
                        continue
                    if len(messages) >= len(current_messages):
                        continue
                    if len(messages) < min_messages:
                        continue
                    if fallback_state is None:
                        fallback_state = state
                    if self._count_user_turns(messages) <= target_turns:
                        return state
        except Exception as e:
            logger.warning("Failed to scan async checkpoint history: %s", e)

        return fallback_state

    def _find_rewind_state_sync(
        self,
        graph: Any,
        config: Dict[str, Any],
        current_messages: List[Any],
    ) -> Optional[Any]:
        min_messages = self._agent.settings.compact_keep_messages
        current_turns = self._count_user_turns(current_messages)
        target_turns = max(0, current_turns - 4)
        fallback_state: Optional[Any] = None

        try:
            # Streamed one checkpoint at a time (checkpoint_history): the eager
            # graph.get_state_history materializes the whole window first.
            with closing(iter_thread_states(graph, config_thread_id(config), limit=50)) as states:
                for state in states:
                    messages = self._state_messages(state)
                    checkpoint_id = self._state_checkpoint_id(state)
                    if not checkpoint_id or not messages:
                        continue
                    if len(messages) >= len(current_messages):
                        continue
                    if len(messages) < min_messages:
                        continue
                    if fallback_state is None:
                        fallback_state = state
                    if self._count_user_turns(messages) <= target_turns:
                        return state
        except Exception as e:
            logger.warning("Failed to scan sync checkpoint history: %s", e)

        return fallback_state

    async def _fork_from_rewind_state(
        self,
        graph: Any,
        rewind_state: Any,
        thread_id: str,
        user_id: str,
        current_messages: List[Any],
    ) -> bool:
        checkpoint_id = self._state_checkpoint_id(rewind_state)
        if checkpoint_id is None:
            return False
        rewind_messages = self._state_messages(rewind_state)
        fork_config = {
            "configurable": {
                "thread_id": thread_id,
                "user_id": user_id,
                "checkpoint_id": checkpoint_id,
            }
        }
        marker = self._create_rewind_marker(
            messages_before=len(current_messages),
            messages_after=len(rewind_messages),
        )
        await graph.aupdate_state(fork_config, {"messages": [marker]})
        logger.warning(
            "Thread %s: Rewound context from %s to %s messages at checkpoint %s",
            thread_id,
            len(current_messages),
            len(rewind_messages),
            checkpoint_id,
        )
        return True

    def _fork_from_rewind_state_sync(
        self,
        graph: Any,
        rewind_state: Any,
        thread_id: str,
        user_id: str,
        current_messages: List[Any],
    ) -> bool:
        checkpoint_id = self._state_checkpoint_id(rewind_state)
        if checkpoint_id is None:
            return False
        rewind_messages = self._state_messages(rewind_state)
        fork_config = {
            "configurable": {
                "thread_id": thread_id,
                "user_id": user_id,
                "checkpoint_id": checkpoint_id,
            }
        }
        marker = self._create_rewind_marker(
            messages_before=len(current_messages),
            messages_after=len(rewind_messages),
        )
        graph.update_state(fork_config, {"messages": [marker]})
        logger.warning(
            "Thread %s: Sync rewound context from %s to %s messages at checkpoint %s",
            thread_id,
            len(current_messages),
            len(rewind_messages),
            checkpoint_id,
        )
        return True

    async def _direct_trim_for_recovery(
        self,
        graph: Any,
        config: Dict[str, Any],
        thread_id: str,
    ) -> bool:
        state = await graph.aget_state(config)
        messages = state.values.get("messages", [])
        remove_count = self._recovery_prefix_remove_count(thread_id, messages)
        if remove_count <= 0:
            return False

        remove_commands = [
            RemoveMessage(id=msg.id)
            for msg in messages[:remove_count]
            if getattr(msg, "id", None)
        ]
        if not remove_commands:
            return False

        await graph.aupdate_state(config, {"messages": remove_commands})
        logger.warning(
            "Thread %s: Direct overflow trim removed %s oldest messages",
            thread_id,
            len(remove_commands),
        )
        return True

    def _direct_trim_for_recovery_sync(
        self,
        graph: Any,
        config: Dict[str, Any],
        thread_id: str,
    ) -> bool:
        state = graph.get_state(config)
        messages = state.values.get("messages", [])
        remove_count = self._recovery_prefix_remove_count(thread_id, messages)
        if remove_count <= 0:
            return False

        remove_commands = [
            RemoveMessage(id=msg.id)
            for msg in messages[:remove_count]
            if getattr(msg, "id", None)
        ]
        if not remove_commands:
            return False

        graph.update_state(config, {"messages": remove_commands})
        logger.warning(
            "Thread %s: Sync direct overflow trim removed %s oldest messages",
            thread_id,
            len(remove_commands),
        )
        return True

    def _recovery_prefix_remove_count(
        self,
        thread_id: str,
        messages: List[Any],
    ) -> int:
        min_messages = self._agent.settings.compact_keep_messages
        if len(messages) <= min_messages:
            return 0

        max_prefix = len(messages) - min_messages
        # Only cut on a HumanMessage boundary so the retained head starts a clean
        # user turn. Any other head is a provider 400 that recovery would then
        # commit to the durable checkpoint: a ToolMessage head is an orphaned
        # tool_result (no preceding tool_use), and an AIMessage head both breaks
        # the "first message must be user" rule and can split a parallel tool
        # batch. A HumanMessage head is universally valid (providers merge the
        # consecutive user turn it forms with the appended compaction prompt).
        boundaries = [
            idx
            for idx in range(1, max_prefix + 1)
            if isinstance(messages[idx], HumanMessage)
        ]
        if not boundaries:
            # No clean turn boundary within the removable range (e.g. a single
            # autonomous wake-up driving one long tool loop). Trimming anywhere
            # here would strand an invalid head, so decline: recovery reports a
            # clean failure and leaves the oversized-but-valid state intact (a
            # manual /prune can still shrink it) rather than persisting a thread
            # that 400s on every future turn.
            return 0

        target_tokens = self._recovery_target_tokens(thread_id)
        model = self._model_for(thread_id)
        current_tokens = self._estimate_messages_tokens(messages, model)
        if current_tokens <= target_tokens:
            return boundaries[0]

        for idx in boundaries:
            if self._estimate_messages_tokens(messages[idx:], model) <= target_tokens:
                return idx

        return boundaries[-1]

    def _recovery_target_tokens(self, thread_id: str) -> int:
        llm_config = self._agent._get_llm_config_for_thread(thread_id)
        model_limit = get_context_limit(llm_config.model)
        ratio = min(float(self._agent.settings.compact_threshold), 0.5)
        return max(1, int(model_limit * ratio))

    def _model_for(self, thread_id: str) -> str:
        """Best-effort model id for image-token sizing; '' if unavailable."""
        try:
            return self._agent._get_llm_config_for_thread(thread_id).model or ""
        except Exception:  # noqa: BLE001 - sizing falls back to a flat estimate
            return ""

    @staticmethod
    def _estimate_messages_tokens(messages: List[Any], model: str = "") -> int:
        total = 0
        for msg in messages:
            total += _estimate_content_tokens(
                getattr(msg, "content", ""), model, _message_image_dims(msg)
            )
        return total

    @staticmethod
    def _count_user_turns(messages: List[Any]) -> int:
        turns = 0
        for msg in messages:
            if not isinstance(msg, HumanMessage):
                continue
            if getattr(msg, "additional_kwargs", {}).get("internal"):
                continue
            turns += 1
        return turns

    @staticmethod
    def _state_messages(state: Any) -> List[Any]:
        values = getattr(state, "values", {}) or {}
        messages = values.get("messages", [])
        return messages if isinstance(messages, list) else []

    @staticmethod
    def _ai_message_has_text(msg: Any) -> bool:
        """True if an AIMessage carries visible reply text.

        Tool-call-only and thinking-only assistant steps have no user-visible
        text, so they are intermediate steps rather than replies.
        """
        content = getattr(msg, "content", None)
        if isinstance(content, str):
            return bool(content.strip())
        if isinstance(content, list):
            for block in content:
                if isinstance(block, str):
                    if block.strip():
                        return True
                elif isinstance(block, dict):
                    if block.get("type") == "text" and str(block.get("text") or "").strip():
                        return True
            return False
        return bool(content)

    @staticmethod
    def _count_conversational_messages(messages: List[Any]) -> int:
        """Count user-visible conversation messages in a message list.

        Counts real user turns plus assistant replies that produced visible
        text. Excludes tool-call and tool-result traffic, thinking-only or
        tool-call-only assistant steps, and system-generated scaffolding
        (memory-seed openers, autonomous wake-ups, compaction prompts: anything
        flagged ``internal``). This is what the post-compaction notice reports,
        so the number reflects the conversation rather than the raw checkpoint
        object count (which counts every intermediate tool call and result).
        """
        count = 0
        for m in messages:
            kwargs = getattr(m, "additional_kwargs", None) or {}
            if kwargs.get("internal"):
                continue
            if isinstance(m, HumanMessage):
                count += 1
            elif isinstance(m, AIMessage) and CompactionManager._ai_message_has_text(m):
                count += 1
        return count

    @staticmethod
    def _state_checkpoint_id(state: Any) -> Optional[str]:
        config = getattr(state, "config", None)
        if not isinstance(config, dict):
            return None
        configurable = config.get("configurable")
        if not isinstance(configurable, dict):
            return None
        checkpoint_id = configurable.get("checkpoint_id")
        return str(checkpoint_id) if checkpoint_id else None

    @staticmethod
    def _create_rewind_marker(
        *,
        messages_before: int,
        messages_after: int,
    ) -> HumanMessage:
        from .agent import _create_human_message

        marker = _create_human_message(
            "Context overflow recovery: the active thread state was rewound "
            "to an earlier checkpoint before compaction because the full "
            "context exceeded the model window. Newer messages were flushed "
            "to conversation memory before this rewind.",
            internal=True,
            internal_type="context_rewind",
        )
        marker.id = str(_uuid.uuid4())
        marker.additional_kwargs.update({
            "messages_before_rewind": messages_before,
            "messages_after_rewind": messages_after,
            "timestamp": utc_now().isoformat(),
        })
        return marker

    # ------------------------------------------------------------------
    # Thread deletion cleanup
    # ------------------------------------------------------------------

    def clear_thread_state(self, thread_id: str) -> int:
        """No-op since compaction no longer keeps in-memory pending state.

        The retained turn lives in the checkpoint, which thread deletion drops
        with the rest of the thread. Kept as a stable hook for
        ``thread_deletion`` (which expects an int count of cleared items).
        """
        return 0
