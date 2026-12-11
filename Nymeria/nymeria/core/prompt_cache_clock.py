"""Prompt-cache clock: until when a thread's cached prompt prefix stays warm.

Idle compaction wants to summarise a thread just before the provider drops
its cached prefix, not a guessed number of seconds after the turn. No
provider answers "is this entry still alive" without a paid request, so the
clock is derived from what every response already reports:

- WHEN: the wall-clock start of each model call, stamped on the AIMessage by
  the graph node (``LLM_CALL_STARTED_AT_KEY``). A cache entry's lifetime is
  measured from the START of the request that wrote or read it, and a read
  restarts it, so the last call's start is the anchor. Turn end is not: a
  long final generation has already spent part of the lifetime.
- HOW LONG: the cache tier the response named for what it wrote (Anthropic's
  ``ephemeral_5m_input_tokens`` / ``ephemeral_1h_input_tokens`` split). That
  is PROOF of the tier the route granted, whatever the request asked for and
  whatever a proxy in between chose (measured 2026-12-11: the CLIProxy Claude
  route writes one-hour entries with no client-side marker at all).

Anything short of proof yields no clock: a route that reports cache hits but
no tier (OpenAI-style automatic caches), a write whose tier was not named, a
call with no cache activity, a call that cannot be placed in time. The caller
then falls back to its fixed idle delay. An assumed lifetime is deliberately
never returned: a compaction is not undoable, so it is not timed off a guess.

The clock is a pure function of the thread's message list, which the
checkpoint persists, so it survives a restart with no store of its own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional

from langchain_core.messages import AIMessage

from . import cost_calc

# ``response_metadata`` key the graph node stamps on every AIMessage it
# produces: wall-clock epoch seconds at which the model call started. The
# streaming node stamps the successful attempt's start; the sync node stamps
# the earliest start across its retries (an earlier anchor only makes the
# compaction run sooner, never onto a cold cache). response_metadata is never sent back to a
# provider, so the stamp cannot disturb the cached prefix it times.
LLM_CALL_STARTED_AT_KEY = "nymeria_llm_call_started_at"

CACHE_TIER_5M_SECONDS = 300
CACHE_TIER_1H_SECONDS = 3600

# Compact this long before the entry lapses: a tenth of its lifetime, never
# under a minute. The margin has to cover the sweep's detection latency plus
# getting the summary request STARTED (that request's own read restarts the
# lifetime, so only its start has to beat the deadline). 5m: 240 s after the
# last request began; 1h: 54 minutes, the figure Claude Code ships.
_MARGIN_FRACTION = 0.1
_MIN_MARGIN_SECONDS = 60.0


@dataclass(frozen=True)
class CacheClock:
    """A proven cache window for one thread's prompt prefix."""

    # Wall-clock start of the last model call that touched the cache.
    anchor: float
    # Shortest tier the prefix is proven to sit on, in seconds.
    ttl_seconds: int

    @property
    def expires_at(self) -> float:
        """The whole prefix is warm before this instant."""
        return self.anchor + self.ttl_seconds

    @property
    def compact_due_at(self) -> float:
        """When a just-in-time compaction should start."""
        margin = max(_MIN_MARGIN_SECONDS, self.ttl_seconds * _MARGIN_FRACTION)
        return self.expires_at - margin


def llm_call_started_at(msg: Any) -> Optional[float]:
    """The node's call-start stamp on ``msg``, or None when it carries none."""
    metadata = getattr(msg, "response_metadata", None)
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(LLM_CALL_STARTED_AT_KEY)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value > 0 else None


def _answering_model(msg: Any) -> str:
    """The model id the provider reported for this response, or ""."""
    metadata = getattr(msg, "response_metadata", None)
    if not isinstance(metadata, dict):
        return ""
    return str(metadata.get("model_name") or metadata.get("model") or "")


def derive_cache_clock(messages: Iterable[Any]) -> Optional[CacheClock]:
    """Fold a thread's messages into its proven cache window, or None.

    Walks every model call in order. A call that named the tier of what it
    wrote proves it; when it also read the earlier prefix, the window is only
    as long as the SHORTER of the two tiers (the prefix is as warm as its
    shortest-lived part). A pure read restarts the tier already proven. The
    proof is dropped by a call that arrived after the window had lapsed, a
    call with no cache activity, a write whose tier was not named, a call
    with usage but no start stamp, and a call answered by a different model
    than the one before it (a cache is per model: a fallback's read says
    nothing about the primary's entry, and the reverse). Framework-built
    AIMessages (no usage, no stamp: the resume tail, notices) are not model
    calls and are skipped.

    One inference is made: a call that both reads an earlier prefix and names
    a tier for its new tail, when nothing was proven before it, is taken to
    hold the whole prefix at that tier. A provider orders longer-lived cache
    blocks first, so the tail's tier is never longer than the prefix's.
    """
    tier: Optional[int] = None
    anchor: Optional[float] = None
    model: Optional[str] = None
    for msg in messages:
        if not isinstance(msg, AIMessage):
            continue
        usage = cost_calc.parse_usage_from_message(msg, "")
        started = llm_call_started_at(msg)
        if started is None:
            if usage.prompt_tokens or usage.completion_tokens:
                # A real call that cannot be placed in time: whatever was
                # proven before it no longer says when the entry lapses.
                tier, anchor = None, None
            continue
        if tier is not None and anchor is not None and started - anchor >= tier:
            tier = None  # the entry lapsed before this call could read it
        answered_by = _answering_model(msg)
        if answered_by and model and answered_by != model:
            tier = None  # another model's cache: the proof does not carry over
        model = answered_by or model
        split = cost_calc.cache_write_tier_split(msg)
        if split is not None and (split[0] or split[1]):
            written = (
                CACHE_TIER_5M_SECONDS if split[0] else CACHE_TIER_1H_SECONDS
            )
            carried = tier is not None and usage.cached_tokens > 0
            tier = min(tier, written) if carried and tier is not None else written
        elif usage.cache_write_5m_tokens or usage.cache_write_1h_tokens:
            tier = None  # wrote, but the provider did not say at which tier
        elif usage.cached_tokens <= 0:
            tier = None  # no cache activity: nothing is known to be cached
        anchor = started
    if tier is None or anchor is None:
        return None
    return CacheClock(anchor=anchor, ttl_seconds=tier)
