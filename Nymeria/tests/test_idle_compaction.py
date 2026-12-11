"""Tests for opt-in idle compaction (backlog #28 slice B, reworked 2026-12-11).

Covers the CompactionManager pieces (turn-end stamps, the prompt-cache clock
hand-off, per-thread config resolution, the size floor in both modes, the
sweep's due-time and drop decisions, restart rehydration) and the API-side
lifecycle registration. The sweep is deliberately conservative: every drop
path leaves the thread to a later turn end, which re-stamps it.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from nymeria.core import agent_compaction as ac
from nymeria.core import checkpoint_history
from nymeria.core.agent_compaction import (
    CompactionManager,
    IdleCompactConfig,
    _IdleCandidate,
)
from nymeria.core.prompt_cache_clock import LLM_CALL_STARTED_AT_KEY, CacheClock
from nymeria.core.thread_config import ThreadLLMConfig
from nymeria.core.thread_lock_manager import ThreadLockManager

NOW = 1_800_000_000.0


def _agent(
    *,
    context_management: str = "auto_compact",
    enabled: bool = True,
    after_seconds: int = 60,
    min_mode: str = "tokens",
    min_tokens: int = 100_000,
    min_pct: int = 85,
    cache_aware: bool = False,
    thread_llm=None,
    route: tuple[str, str, str] = ("anthropic", "http://proxy:8317", "claude-x"),
) -> SimpleNamespace:
    return SimpleNamespace(
        _get_llm_config_for_thread=lambda tid: SimpleNamespace(
            provider=route[0], base_url=route[1], model=route[2]
        ),
        settings=SimpleNamespace(
            context_management=context_management,
            idle_compact_enabled=enabled,
            idle_compact_after_seconds=after_seconds,
            idle_compact_min_mode=min_mode,
            idle_compact_min_tokens=min_tokens,
            idle_compact_min_pct=min_pct,
            idle_compact_cache_aware=cache_aware,
        ),
        thread_config_manager=SimpleNamespace(
            get_config=lambda tid: (
                SimpleNamespace(llm_config=thread_llm)
                if thread_llm is not None
                else None
            )
        ),
        _thread_locks=ThreadLockManager(),
        _compacting_threads=set(),
    )


def _rk(provider: str, base_url: str, model: str):
    """The route key the manager builds for such a config."""
    return ac._route_key(
        SimpleNamespace(provider=provider, base_url=base_url, model=model)
    )


async def _until(predicate, timeout: float = 5.0) -> None:
    """Wait for ``predicate`` without betting on a fixed sleep."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition was never reached")
        await asyncio.sleep(0.005)


def _mgr(**kwargs) -> CompactionManager:
    return CompactionManager(_agent(**kwargs))


def _freeze(monkeypatch, now: float = NOW) -> None:
    """Pin the wall clock the compaction module reads."""
    monkeypatch.setattr(
        ac, "time", SimpleNamespace(time=lambda: now, monotonic=time.monotonic)
    )


def _stamp(
    mgr: CompactionManager,
    *,
    ended_at: float,
    clock: CacheClock | None = None,
    thread_id: str = "t1",
    user_id: str = "u1",
    route: tuple | None = None,
) -> _IdleCandidate:
    candidate = _IdleCandidate(
        user_id=user_id, ended_at=ended_at, clock=clock, route=route
    )
    mgr._turn_end_stamps[thread_id] = candidate
    return candidate


def _floor(mgr: CompactionManager, ready: bool | list[bool]):
    """Script the size-floor probe (a list is consumed call by call)."""
    seq = list(ready) if isinstance(ready, list) else None

    def fake(thread_id, cfg):
        if seq is not None:
            return seq.pop(0)
        return ready

    mgr._idle_floor_ready = fake


def _capture_compact(mgr: CompactionManager, *, success: bool = True):
    calls: list[tuple[str, str]] = []

    async def fake_compact_now(thread_id, user_id):
        calls.append((thread_id, user_id))
        return {"success": success, "messages_removed": 12, "reason": "too few"}

    mgr.compact_now = fake_compact_now
    return calls


def _capture_publish(mgr: CompactionManager):
    published: list[tuple[str, str, dict]] = []
    mgr._publish_idle_compacted = (
        lambda tid, uid, result: published.append((tid, uid, result))
    )
    return published


def _sweep(mgr: CompactionManager) -> tuple[int, int]:
    """Run one pass and join what it started: ``(started, compacted)``."""

    async def run() -> tuple[int, int]:
        started = await mgr.run_idle_compact_sweep()
        return started, await mgr.wait_idle_compactions()

    return asyncio.run(run())


def _ready(mgr: CompactionManager):
    """A candidate-agnostic harness: floor met, compaction captured."""
    _floor(mgr, True)
    return _capture_compact(mgr), _capture_publish(mgr)


# --- turn-end stamps --------------------------------------------------------


def test_note_turn_end_stamps_and_replaces():
    mgr = _mgr()
    mgr.note_turn_end("t1", "u1")
    first = mgr._turn_end_stamps["t1"]
    assert first.user_id == "u1"
    mgr.note_turn_end("t1", "u2")
    second = mgr._turn_end_stamps["t1"]
    assert second.user_id == "u2"
    assert second.ended_at >= first.ended_at


def test_note_turn_end_stamps_wall_clock(monkeypatch):
    # A rebuilt candidate (after a restart) must be comparable with a live one.
    _freeze(monkeypatch)
    mgr = _mgr()
    mgr.note_turn_end("t1", "u1")
    assert mgr._turn_end_stamps["t1"].ended_at == NOW


def test_note_turn_end_ignores_empty_thread_id():
    mgr = _mgr()
    mgr.note_turn_end("", "u1")
    assert mgr._turn_end_stamps == {}


def test_note_turn_end_defaults_blank_user():
    mgr = _mgr()
    mgr.note_turn_end("t1", "")
    assert mgr._turn_end_stamps["t1"].user_id == "default"


def test_clear_stamp_only_when_unchanged():
    mgr = _mgr()
    mgr.note_turn_end("t1", "u1")
    old = mgr._turn_end_stamps["t1"]
    # A newer turn end replaces the stamp: the old handle must not clear it.
    mgr.note_turn_end("t1", "u1")
    assert mgr._clear_stamp("t1", old) is False
    assert "t1" in mgr._turn_end_stamps
    assert mgr._clear_stamp("t1", mgr._turn_end_stamps["t1"]) is True
    assert "t1" not in mgr._turn_end_stamps


# --- prompt-cache clock hand-off ---------------------------------------------


def _one_hour_call(started: float) -> AIMessage:
    return AIMessage(
        content="ok",
        usage_metadata={
            "input_tokens": 150_000,
            "output_tokens": 10,
            "total_tokens": 150_010,
            "input_token_details": {
                "cache_read": 0,
                "cache_creation": 0,
                "ephemeral_5m_input_tokens": 0,
                "ephemeral_1h_input_tokens": 150_000,
            },
        },
        response_metadata={LLM_CALL_STARTED_AT_KEY: started},
    )


def test_turn_end_carries_the_clock_its_turn_proved():
    mgr = _mgr()
    mgr.note_cache_clock("t1", [HumanMessage(content="hi"), _one_hour_call(NOW)])
    mgr.note_turn_end("t1", "u1")
    assert mgr._turn_end_stamps["t1"].clock == CacheClock(anchor=NOW, ttl_seconds=3600)


def test_turn_end_carries_the_route_the_clock_was_proven_on():
    from nymeria.core.fallback_reclaim import route_key

    mgr = _mgr()
    config = SimpleNamespace(
        provider="anthropic", base_url="http://proxy:8317", model="claude-x",
        api_key="sk-one",
    )
    mgr.note_cache_clock("t1", [_one_hour_call(NOW)], config)
    mgr.note_turn_end("t1", "u1")
    route = mgr._turn_end_stamps["t1"].route
    # The shared definition: a cache is private to an account, so the same
    # URL and model under another credential is a different route.
    assert route == route_key(config)
    other_key = SimpleNamespace(**{**vars(config), "api_key": "sk-two"})
    assert route != route_key(other_key)


def test_refresh_moves_the_window_without_claiming_a_usage_record():
    # The sync driver calls the model again after its usage record (queued
    # prompts, continuations): the window must follow the last call.
    mgr = _mgr()
    mgr.note_cache_clock("t1", [_one_hour_call(NOW)])
    mgr.refresh_cache_clock("t1", [_one_hour_call(NOW), _one_hour_call(NOW + 90)])
    mgr.note_turn_end("t1", "u1")
    assert mgr._turn_end_stamps["t1"].clock == CacheClock(
        anchor=NOW + 90, ttl_seconds=3600
    )


def test_refresh_after_a_compaction_does_not_revive_the_candidate():
    # record -> compaction in the drain loop -> refresh -> turn end. Only a
    # real usage record makes a compacted thread a candidate again.
    mgr = _mgr()
    mgr.note_cache_clock("t1", [_one_hour_call(NOW)])
    mgr.note_compacted("t1")
    mgr.refresh_cache_clock("t1", [_one_hour_call(NOW + 90)])
    mgr.note_turn_end("t1", "u1")
    assert "t1" not in mgr._turn_end_stamps


def test_refresh_never_raises():
    mgr = _mgr()
    mgr._agent._get_llm_config_for_thread = lambda tid: 1 / 0
    mgr.refresh_cache_clock("t1", [_one_hour_call(NOW)])


def test_compaction_after_the_usage_record_leaves_no_candidate():
    # record usage -> post-turn auto-compaction -> turn end. The window was
    # measured on the prefix the compaction replaced.
    mgr = _mgr()
    mgr.note_cache_clock("t1", [_one_hour_call(NOW)])
    mgr.note_compacted("t1")
    mgr.note_turn_end("t1", "u1")
    assert "t1" not in mgr._turn_end_stamps


def test_compaction_drops_a_pending_candidate():
    # A manual /compact on a thread that was waiting to be idle-compacted.
    mgr = _mgr()
    mgr.note_cache_clock("t1", [_one_hour_call(NOW)])
    mgr.note_turn_end("t1", "u1")
    mgr.note_compacted("t1")
    assert "t1" not in mgr._turn_end_stamps


def test_usage_after_a_compaction_makes_the_thread_a_candidate_again():
    # A sub-turn compaction, then the turn carries on and records usage on
    # the rebuilt context: an ordinary candidate with a fresh window.
    mgr = _mgr()
    mgr.note_compacted("t1")
    mgr.note_cache_clock("t1", [_one_hour_call(NOW + 50)])
    mgr.note_turn_end("t1", "u1")
    assert mgr._turn_end_stamps["t1"].clock == CacheClock(
        anchor=NOW + 50, ttl_seconds=3600
    )


def test_turn_that_recorded_no_usage_carries_no_stale_clock():
    # An aborted turn never records usage. It must not inherit the window of
    # the turn before, whose anchor is older than the abort's own requests.
    mgr = _mgr()
    mgr.note_cache_clock("t1", [_one_hour_call(NOW)])
    mgr.note_turn_end("t1", "u1")
    mgr.note_turn_end("t1", "u1")  # the aborted turn: no note_cache_clock
    assert mgr._turn_end_stamps["t1"].clock is None


def test_unproven_turn_clears_a_waiting_clock():
    mgr = _mgr()
    mgr.note_cache_clock("t1", [_one_hour_call(NOW)])
    mgr.note_cache_clock("t1", [AIMessage(content="no usage at all")])
    mgr.note_turn_end("t1", "u1")
    assert mgr._turn_end_stamps["t1"].clock is None


def test_note_cache_clock_never_raises():
    mgr = _mgr()
    mgr.note_cache_clock("t1", None)  # type: ignore[arg-type]
    mgr.note_cache_clock("", [_one_hour_call(NOW)])
    mgr.note_cache_clock("t1", [object()])
    mgr.note_turn_end("t1", "u1")
    assert mgr._turn_end_stamps["t1"].clock is None


# --- per-thread config resolution -------------------------------------------


def test_resolve_config_global_defaults():
    mgr = _mgr(
        enabled=True, after_seconds=300, min_mode="percentage", min_tokens=50_000,
        min_pct=70, cache_aware=True,
    )
    assert mgr._resolve_idle_compact_config("t1") == IdleCompactConfig(
        enabled=True, after_seconds=300, min_mode="percentage", min_tokens=50_000,
        min_pct=70, cache_aware=True,
    )


def test_resolve_config_thread_override_wins():
    thread_llm = ThreadLLMConfig(
        idle_compact_enabled=False,
        idle_compact_after_seconds=45,
        idle_compact_min_mode="percentage",
        idle_compact_min_tokens=2_000,
        idle_compact_min_pct=95,
        idle_compact_cache_aware=True,
    )
    mgr = _mgr(enabled=True, after_seconds=300, min_pct=70, thread_llm=thread_llm)
    assert mgr._resolve_idle_compact_config("t1") == IdleCompactConfig(
        enabled=False, after_seconds=45, min_mode="percentage", min_tokens=2_000,
        min_pct=95, cache_aware=True,
    )


def test_resolve_config_partial_override_inherits_rest():
    thread_llm = ThreadLLMConfig(idle_compact_enabled=True)
    mgr = _mgr(enabled=False, after_seconds=300, min_tokens=40_000, thread_llm=thread_llm)
    cfg = mgr._resolve_idle_compact_config("t1")
    assert (cfg.enabled, cfg.after_seconds, cfg.min_tokens) == (True, 300, 40_000)
    assert (cfg.min_mode, cfg.cache_aware) == ("tokens", False)


def test_thread_llm_config_bounds():
    ThreadLLMConfig(
        idle_compact_after_seconds=30, idle_compact_min_pct=10,
        idle_compact_min_tokens=1_000,
    )
    ThreadLLMConfig(
        idle_compact_after_seconds=3600, idle_compact_min_pct=100,
        idle_compact_min_tokens=2_000_000,
    )
    for bad in (
        {"idle_compact_after_seconds": 10},
        {"idle_compact_after_seconds": 3601},
        {"idle_compact_min_pct": 5},
        {"idle_compact_min_tokens": 999},
        {"idle_compact_min_mode": "ratio"},
    ):
        with pytest.raises(ValidationError):
            ThreadLLMConfig(**bad)


# --- size floor ---------------------------------------------------------------


def _cfg(**overrides) -> IdleCompactConfig:
    base = dict(
        enabled=True, after_seconds=60, min_mode="tokens", min_tokens=100_000,
        min_pct=85, cache_aware=False,
    )
    base.update(overrides)
    return IdleCompactConfig(**base)


def _stats(monkeypatch, tokens, trigger):
    monkeypatch.setattr(
        ac,
        "hook_context_stats",
        lambda agent, tid: {"context_tokens": tokens, "compact_trigger_tokens": trigger},
    )


def test_token_floor_is_inclusive(monkeypatch):
    mgr = _mgr()
    _stats(monkeypatch, 100_000, 400_000)
    assert mgr._idle_floor_ready("t1", _cfg(min_tokens=100_000)) is True
    assert mgr._idle_floor_ready("t1", _cfg(min_tokens=100_001)) is False


def test_token_floor_ignores_where_the_trigger_sits(monkeypatch):
    # Absolute: the same 120k thread qualifies under a 200k and a 900k trigger.
    mgr = _mgr()
    for trigger in (200_000, 900_000):
        _stats(monkeypatch, 120_000, trigger)
        assert mgr._idle_floor_ready("t1", _cfg(min_tokens=100_000)) is True


def test_token_floor_above_the_trigger_is_capped_at_it(monkeypatch):
    # A thread at the trigger compacts on its next turn anyway; a floor above
    # it must not force that compaction to happen cold.
    mgr = _mgr()
    _stats(monkeypatch, 200_000, 200_000)
    assert mgr._idle_floor_ready("t1", _cfg(min_tokens=500_000)) is True
    _stats(monkeypatch, 199_999, 200_000)
    assert mgr._idle_floor_ready("t1", _cfg(min_tokens=500_000)) is False


def test_percentage_floor_is_a_share_of_the_trigger(monkeypatch):
    mgr = _mgr()
    _stats(monkeypatch, 85_000, 100_000)
    assert mgr._idle_floor_ready("t1", _cfg(min_mode="percentage", min_pct=85)) is True
    assert mgr._idle_floor_ready("t1", _cfg(min_mode="percentage", min_pct=86)) is False


def test_each_mode_ignores_the_other_modes_value(monkeypatch):
    mgr = _mgr()
    _stats(monkeypatch, 50_000, 100_000)
    # tokens mode: 50k >= 40k passes although 50% < 85%.
    assert mgr._idle_floor_ready("t1", _cfg(min_tokens=40_000, min_pct=85)) is True
    # percentage mode: 50% < 85% fails although 50k >= 40k.
    assert (
        mgr._idle_floor_ready(
            "t1", _cfg(min_mode="percentage", min_tokens=40_000, min_pct=85)
        )
        is False
    )


def test_floor_not_ready_when_stats_unknown(monkeypatch):
    mgr = _mgr()
    _stats(monkeypatch, None, None)
    assert mgr._idle_floor_ready("t1", _cfg(min_tokens=1_000)) is False
    assert mgr._idle_floor_ready("t1", _cfg(min_mode="percentage", min_pct=10)) is False


# --- sweep: fixed delay ---------------------------------------------------------


def test_sweep_noop_when_not_auto_compact(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr(context_management="sliding_window")
    _stamp(mgr, ended_at=NOW - 10_000)
    calls, _ = _ready(mgr)
    assert _sweep(mgr) == (0, 0)
    assert calls == []
    assert "t1" in mgr._turn_end_stamps  # untouched, mode may change later


def test_sweep_disabled_clears_stamp_without_compacting(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr(enabled=False)
    _stamp(mgr, ended_at=NOW - 10_000)
    calls, _ = _ready(mgr)
    assert _sweep(mgr) == (0, 0)
    assert calls == []
    assert "t1" not in mgr._turn_end_stamps


def test_thread_override_enables_while_global_is_off(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr(enabled=False, thread_llm=ThreadLLMConfig(idle_compact_enabled=True))
    _stamp(mgr, ended_at=NOW - 10_000)
    calls, _ = _ready(mgr)
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]


def test_thread_override_disables_while_global_is_on(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr(enabled=True, thread_llm=ThreadLLMConfig(idle_compact_enabled=False))
    _stamp(mgr, ended_at=NOW - 10_000)
    calls, _ = _ready(mgr)
    assert _sweep(mgr) == (0, 0)
    assert calls == []


def test_fixed_delay_fires_at_the_delay_and_not_a_second_before(monkeypatch):
    mgr = _mgr(after_seconds=210)
    calls, published = _ready(mgr)

    _stamp(mgr, ended_at=NOW - 209)
    _freeze(monkeypatch)
    assert _sweep(mgr) == (0, 0)
    assert "t1" in mgr._turn_end_stamps  # stamp kept until due
    assert calls == []

    _stamp(mgr, ended_at=NOW - 210)
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]
    assert "t1" not in mgr._turn_end_stamps
    assert published and published[0][0] == "t1"
    assert published[0][2]["messages_removed"] == 12


def test_sweep_skips_thread_under_the_floor(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000)
    calls = _capture_compact(mgr)
    _floor(mgr, False)
    assert _sweep(mgr) == (1, 0)
    assert calls == []
    assert "t1" not in mgr._turn_end_stamps  # consumed; next turn end re-stamps


def test_sweep_defers_when_lock_is_taken(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000)
    calls, _ = _ready(mgr)
    lock = mgr._agent._thread_locks.get_lock("t1")
    assert lock.acquire(blocking=False)  # a turn holds the thread
    try:
        assert _sweep(mgr) == (1, 0)
    finally:
        lock.release()
    assert calls == []
    # The loser must not have touched the holder's queue marker.
    from nymeria.core.pending_prompt_queue import get_pending_queue

    assert get_pending_queue().is_releasing("t1") is False


def test_idle_compaction_tells_the_prompt_queue_it_will_not_drain(monkeypatch):
    # A prompt arriving while an idle summary runs must WAIT for the lock and
    # run as the next turn. Left unmarked, it is queued for a holder that
    # never absorbs it, and the desktop waits on that queue with no timeout.
    from nymeria.core.pending_prompt_queue import get_pending_queue

    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000, thread_id="t-queue")
    _floor(mgr, True)
    _capture_publish(mgr)
    seen: dict = {}

    async def fake_compact_now(thread_id, user_id):
        seen["releasing_during"] = get_pending_queue().is_releasing(thread_id)
        return {"success": True, "messages_removed": 1}

    mgr.compact_now = fake_compact_now
    assert _sweep(mgr) == (1, 1)
    assert seen == {"releasing_during": True}
    # And the marker is gone with the lock, or the NEXT turn could not queue.
    assert get_pending_queue().is_releasing("t-queue") is False
    assert mgr._agent._thread_locks.get_lock("t-queue").acquire(blocking=False)


def test_bail_out_under_the_lock_clears_the_queue_marker_too(monkeypatch):
    from nymeria.core.pending_prompt_queue import get_pending_queue

    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000, thread_id="t-bail")
    _capture_compact(mgr)
    _floor(mgr, [True, False])  # fails the re-check under the lock
    assert _sweep(mgr) == (1, 0)
    assert get_pending_queue().is_releasing("t-bail") is False


def test_idle_compaction_stands_down_for_a_manual_compact_in_flight(monkeypatch):
    # POST /threads/{id}/compact does not take the turn lock; it marks the
    # thread in ``_compacting_threads``. Two summaries at once on one thread
    # is the failure a busy guard exists for.
    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000)
    calls, _ = _ready(mgr)
    mgr._agent._compacting_threads.add("t1")
    assert _sweep(mgr) == (1, 0)
    assert calls == []
    assert mgr._agent._thread_locks.get_lock("t1").acquire(blocking=False)


def test_floor_is_rechecked_under_the_lock(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000)
    calls = _capture_compact(mgr)
    _floor(mgr, [True, False])  # passes the probe, fails under the lock
    assert _sweep(mgr) == (1, 0)
    assert calls == []
    assert mgr._agent._thread_locks.get_lock("t1").acquire(blocking=False)


def test_turn_that_ended_while_the_candidate_waited_cancels_it(monkeypatch):
    # A whole turn can run between the sweep consuming the stamp and the
    # compaction taking the lock. That turn left a NEW stamp: the thread is
    # not idle and its cache is fresh, so the old candidate must stand down.
    _freeze(monkeypatch)
    mgr = _mgr()
    old = _stamp(mgr, ended_at=NOW - 10_000)
    calls, _ = _ready(mgr)
    cfg = mgr._resolve_idle_compact_config("t1")

    async def run() -> bool:
        assert mgr._clear_stamp("t1", old)
        mgr.note_turn_end("t1", "u1")  # the racing turn ends
        return await mgr._idle_compact_one("t1", old, cfg, None)

    assert asyncio.run(run()) is False
    assert calls == []
    assert "t1" in mgr._turn_end_stamps  # the new turn's stamp rules


def test_new_turn_restarts_the_idle_clock(monkeypatch):
    mgr = _mgr(after_seconds=210)
    calls, _ = _ready(mgr)
    _stamp(mgr, ended_at=NOW - 10_000)
    _freeze(monkeypatch)
    mgr.note_turn_end("t1", "u1")  # a new turn just ended (at NOW)
    assert _sweep(mgr) == (0, 0)
    assert calls == []
    assert mgr._turn_end_stamps["t1"].ended_at == NOW


def test_sweep_releases_lock_and_info_after_compaction(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000)
    holders: list = []
    _floor(mgr, True)
    _capture_publish(mgr)

    async def fake_compact_now(thread_id, user_id):
        holders.append(mgr._agent._thread_locks.get_lock_info(thread_id)["holder"])
        return {"success": True, "messages_removed": 1}

    mgr.compact_now = fake_compact_now
    assert _sweep(mgr) == (1, 1)
    assert holders == ["idle_compact"]
    locks = mgr._agent._thread_locks
    assert locks.get_lock_info("t1") is None
    assert locks.get_lock("t1").acquire(blocking=False)


def test_failed_compaction_is_not_counted_or_published(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000)
    _floor(mgr, True)
    _capture_compact(mgr, success=False)
    published = _capture_publish(mgr)
    assert _sweep(mgr) == (1, 0)
    assert published == []


def test_compaction_error_does_not_break_other_candidates(monkeypatch):
    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000, thread_id="boom")
    _stamp(mgr, ended_at=NOW - 10_000, thread_id="fine")
    _floor(mgr, True)
    _capture_publish(mgr)
    done: list[str] = []

    async def fake_compact_now(thread_id, user_id):
        if thread_id == "boom":
            raise RuntimeError("summary exploded")
        done.append(thread_id)
        return {"success": True, "messages_removed": 1}

    mgr.compact_now = fake_compact_now
    assert _sweep(mgr) == (2, 1)
    assert done == ["fine"]
    assert mgr._agent._thread_locks.get_lock("boom").acquire(blocking=False)


def test_a_pass_does_not_wait_for_a_running_summary(monkeypatch):
    # A summary can run for minutes; a 5-minute cache leaves a one-minute
    # window, so a second thread must not queue behind the first.
    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000, thread_id="slow")
    _floor(mgr, True)
    _capture_publish(mgr)

    async def run() -> list[str]:
        release = asyncio.Event()
        started: list[str] = []

        async def fake_compact_now(thread_id, user_id):
            started.append(thread_id)
            if thread_id == "slow":
                await release.wait()
            return {"success": True, "messages_removed": 1}

        mgr.compact_now = fake_compact_now
        # Bounded: a pass that waited for the summary would hang right here.
        assert await asyncio.wait_for(mgr.run_idle_compact_sweep(), 5) == 1
        await _until(lambda: started == ["slow"])
        _stamp(mgr, ended_at=NOW - 10_000, thread_id="second")
        assert await mgr.run_idle_compact_sweep() == 1
        await _until(lambda: len(started) == 2)  # ran while "slow" still runs
        seen = list(started)
        release.set()
        await mgr.wait_idle_compactions()
        return seen

    assert asyncio.run(run()) == ["slow", "second"]


def test_idle_summaries_are_capped_and_the_rest_wait_their_turn(monkeypatch):
    # After a restart every restored candidate that is already due fires in
    # the same pass. Each summary is a full-context request on the thread's
    # own route; they must not all go out at once.
    _freeze(monkeypatch)
    mgr = _mgr()
    cap = ac.IDLE_COMPACT_MAX_CONCURRENT
    threads = [f"t{i}" for i in range(cap + 2)]
    for thread_id in threads:
        _stamp(mgr, ended_at=NOW - 10_000, thread_id=thread_id)
    _floor(mgr, True)
    _capture_publish(mgr)

    async def run() -> tuple[int, int]:
        release = asyncio.Event()
        running = 0
        peak = 0

        async def fake_compact_now(thread_id, user_id):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await release.wait()
            running -= 1
            return {"success": True, "messages_removed": 1}

        mgr.compact_now = fake_compact_now
        assert await mgr.run_idle_compact_sweep() == len(threads)
        await _until(lambda: running == cap)
        # Give the queued ones every chance to (wrongly) start as well.
        for _ in range(20):
            await asyncio.sleep(0.005)
        at_cap = running
        release.set()
        compacted = await mgr.wait_idle_compactions()
        assert compacted == len(threads)  # the queued ones ran once a slot freed
        return at_cap, peak

    assert asyncio.run(run()) == (cap, cap)


def test_shutdown_cancels_a_running_idle_compaction_and_frees_the_thread(monkeypatch):
    from nymeria.core.pending_prompt_queue import get_pending_queue

    _freeze(monkeypatch)
    mgr = _mgr()
    _stamp(mgr, ended_at=NOW - 10_000, thread_id="t-stop")
    _floor(mgr, True)

    async def run() -> None:
        running = asyncio.Event()

        async def fake_compact_now(thread_id, user_id):
            running.set()
            await asyncio.Event().wait()

        mgr.compact_now = fake_compact_now
        assert await mgr.run_idle_compact_sweep() == 1
        await asyncio.wait_for(running.wait(), 5)  # the summary IS in flight
        await asyncio.wait_for(mgr.shutdown_idle_compactions(), 5)
        assert mgr._idle_compact_tasks == set()

    asyncio.run(run())
    # The interrupted compaction must not leave the thread locked or marked.
    assert mgr._agent._thread_locks.get_lock("t-stop").acquire(blocking=False)
    assert get_pending_queue().is_releasing("t-stop") is False


def test_shutdown_with_nothing_running_returns_at_once():
    asyncio.run(_mgr().shutdown_idle_compactions())


# --- sweep: cache-aware timing ---------------------------------------------------


def test_cache_aware_one_hour_window_waits_past_the_fixed_delay(monkeypatch):
    # Last request began at NOW-3239: the fixed 210 s delay passed long ago,
    # but the one-hour cache is not due for another second.
    mgr = _mgr(cache_aware=True, after_seconds=210)
    calls, _ = _ready(mgr)
    clock = CacheClock(anchor=NOW - 3239, ttl_seconds=3600)
    _stamp(mgr, ended_at=NOW - 3200, clock=clock)
    _freeze(monkeypatch)
    assert _sweep(mgr) == (0, 0)
    assert calls == []
    assert "t1" in mgr._turn_end_stamps

    _freeze(monkeypatch, NOW + 1)  # 54 minutes after the last request began
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]


def test_cache_aware_five_minute_window_counts_from_the_request_start(monkeypatch):
    # The final generation ran 200 s: the turn ended 40 s ago, but the cache
    # entry is already 240 s old. Timing off the turn end would be too late.
    mgr = _mgr(cache_aware=True, after_seconds=210)
    calls, _ = _ready(mgr)
    clock = CacheClock(anchor=NOW - 240, ttl_seconds=300)
    _stamp(mgr, ended_at=NOW - 40, clock=clock)
    _freeze(monkeypatch)
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]


def test_cache_aware_five_minute_window_is_not_due_a_second_early(monkeypatch):
    mgr = _mgr(cache_aware=True, after_seconds=30)
    calls, _ = _ready(mgr)
    _stamp(mgr, ended_at=NOW - 200, clock=CacheClock(anchor=NOW - 239, ttl_seconds=300))
    _freeze(monkeypatch)
    assert _sweep(mgr) == (0, 0)  # the 30 s fixed delay passed long ago
    assert calls == []
    assert "t1" in mgr._turn_end_stamps


def test_cache_aware_skips_a_thread_whose_route_changed_while_idle(monkeypatch):
    # The user switched model during the idle hour: the window was the old
    # route's, the new route's cache is cold, a summary now pays full price.
    mgr = _mgr(cache_aware=True, route=("anthropic", "http://proxy:8317", "claude-y"))
    calls, _ = _ready(mgr)
    _stamp(
        mgr,
        ended_at=NOW - 3000,
        clock=CacheClock(anchor=NOW - 3300, ttl_seconds=3600),
        route=_rk("anthropic", "http://proxy:8317", "claude-x"),
    )
    _freeze(monkeypatch)
    assert _sweep(mgr) == (1, 0)
    assert calls == []
    assert mgr._agent._thread_locks.get_lock("t1").acquire(blocking=False)


def test_cache_aware_skips_when_only_the_endpoint_changed(monkeypatch):
    # Same provider and model behind another base URL is another cache.
    _freeze(monkeypatch)
    mgr = _mgr(cache_aware=True, route=("anthropic", "http://other:8317", "claude-x"))
    calls, _ = _ready(mgr)
    _stamp(
        mgr,
        ended_at=NOW - 3000,
        clock=CacheClock(anchor=NOW - 3300, ttl_seconds=3600),
        route=_rk("anthropic", "http://proxy:8317", "claude-x"),
    )
    assert _sweep(mgr) == (1, 0)
    assert calls == []


def test_cache_aware_compacts_when_the_route_is_unchanged(monkeypatch):
    route = ("anthropic", "http://proxy:8317", "claude-x")
    mgr = _mgr(cache_aware=True, route=route)
    calls, _ = _ready(mgr)
    _stamp(
        mgr,
        ended_at=NOW - 3000,
        clock=CacheClock(anchor=NOW - 3300, ttl_seconds=3600),
        route=_rk(*route),
    )
    _freeze(monkeypatch)
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]


def test_fixed_delay_does_not_judge_the_route(monkeypatch):
    # Nothing is known about the cache on the fixed path, so a route change
    # is no evidence either way: behave as before.
    mgr = _mgr(cache_aware=False, route=("openai", "", "gpt-x"))
    calls, _ = _ready(mgr)
    _stamp(mgr, ended_at=NOW - 10_000, route=_rk("anthropic", "", "claude-x"))
    _freeze(monkeypatch)
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]


def test_cache_aware_off_ignores_a_proven_window(monkeypatch):
    mgr = _mgr(cache_aware=False, after_seconds=210)
    calls, _ = _ready(mgr)
    _stamp(mgr, ended_at=NOW - 210, clock=CacheClock(anchor=NOW - 300, ttl_seconds=3600))
    _freeze(monkeypatch)
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]


def test_cache_aware_without_a_proven_window_uses_the_fixed_delay(monkeypatch):
    mgr = _mgr(cache_aware=True, after_seconds=210)
    calls, _ = _ready(mgr)
    _stamp(mgr, ended_at=NOW - 209, clock=None)
    _freeze(monkeypatch)
    assert _sweep(mgr) == (0, 0)

    _stamp(mgr, ended_at=NOW - 210, clock=None)
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]


def test_cache_aware_never_starts_once_the_cache_has_lapsed(monkeypatch):
    # A summary that begins after the lapse pays full price for the whole
    # context: the cost the feature exists to avoid.
    mgr = _mgr(cache_aware=True)
    calls, _ = _ready(mgr)
    _stamp(mgr, ended_at=NOW - 3700, clock=CacheClock(anchor=NOW - 3700, ttl_seconds=3600))
    _freeze(monkeypatch)
    assert _sweep(mgr) == (0, 0)
    assert calls == []
    assert "t1" not in mgr._turn_end_stamps  # dropped, not retried


def test_cache_aware_holds_a_guard_band_before_the_lapse(monkeypatch):
    mgr = _mgr(cache_aware=True)
    calls, _ = _ready(mgr)
    guard = ac.IDLE_COMPACT_EXPIRY_GUARD_SECONDS
    clock = CacheClock(anchor=NOW - 3600 + guard, ttl_seconds=3600)
    _stamp(mgr, ended_at=NOW - 3000, clock=clock)
    _freeze(monkeypatch)  # exactly at the deadline
    assert _sweep(mgr) == (0, 0)
    assert calls == []

    _stamp(mgr, ended_at=NOW - 3000, clock=clock)
    _freeze(monkeypatch, NOW - 1)  # one second inside it
    assert _sweep(mgr) == (1, 1)


def test_deadline_is_rechecked_under_the_lock(monkeypatch):
    # The floor probes run off-loop; time can pass the deadline meanwhile.
    mgr = _mgr(cache_aware=True)
    calls, _ = _ready(mgr)
    clock = CacheClock(anchor=NOW - 3300, ttl_seconds=3600)
    candidate = _stamp(mgr, ended_at=NOW - 3000, clock=clock)
    cfg = mgr._resolve_idle_compact_config("t1")
    _freeze(monkeypatch, clock.expires_at)

    async def run() -> bool:
        assert mgr._clear_stamp("t1", candidate)
        return await mgr._idle_compact_one("t1", candidate, cfg, clock.expires_at - 10)

    assert asyncio.run(run()) is False
    assert calls == []
    assert mgr._agent._thread_locks.get_lock("t1").acquire(blocking=False)


# --- restart rehydration ---------------------------------------------------------


class _Rows:
    """The checkpoint store as rehydration sees it: one recency query."""

    def __init__(self, tips: dict[str, str], floors: list[str]):
        self._tips = tips
        self._floors = floors

    def newest_checkpoints(self, floor_id: str):
        self._floors.append(floor_id)
        return list(self._tips.items())


def _rehydrate_harness(
    monkeypatch, tmp_path, *, threads, messages, owners=None, tracker=None,
    **agent_kwargs,
):
    """A manager whose agent exposes just what rehydration reads.

    ``threads`` maps thread_id -> seconds ago its newest checkpoint was
    written; ``messages`` maps thread_id -> the checkpointed message list;
    ``owners`` maps thread_id -> account (default: everything is u1's);
    ``tracker`` maps thread_id -> (context_tokens, total_tokens) already in
    the token tracker (default: empty, as after a restart).
    """
    _freeze(monkeypatch)
    agent = _agent(**agent_kwargs)
    owners = {thread_id: "u1" for thread_id in threads} if owners is None else owners
    agent.accounts_repo = SimpleNamespace(get_thread_owner=owners.get)
    agent.thread_metadata_manager = SimpleNamespace(
        metadata_dir=tmp_path, get_thread=lambda user_id, thread_id: None
    )
    tracker = tracker or {}
    agent._token_tracker = SimpleNamespace(
        get_usage=lambda thread_id: SimpleNamespace(
            context_tokens=tracker.get(thread_id, (0, 0))[0],
            total_tokens=tracker.get(thread_id, (0, 0))[1],
        )
    )
    read: list[str] = []

    async def aget_state(config):
        thread_id = config["configurable"]["thread_id"]
        read.append(thread_id)
        return SimpleNamespace(values={"messages": messages.get(thread_id, [])})

    agent._default_async_graph = SimpleNamespace(
        checkpointer=object(), aget_state=aget_state
    )
    rehydrated: list[str] = []
    agent._rehydrate_token_usage = rehydrated.append
    tips = {thread_id: f"tip-{thread_id}" for thread_id in threads}
    floors: list[str] = []
    monkeypatch.setattr(
        checkpoint_history, "raw_checkpoint_rows", lambda cp: _Rows(tips, floors)
    )
    monkeypatch.setattr(
        checkpoint_history,
        "uuid6_timestamp",
        lambda tip: datetime.fromtimestamp(
            NOW - threads[str(tip).removeprefix("tip-")], tz=timezone.utc
        ).isoformat(),
    )
    mgr = CompactionManager(agent)
    mgr._store_floors = floors  # type: ignore[attr-defined]
    return mgr, read, rehydrated


def test_rehydrate_restores_a_pending_cache_aware_candidate(monkeypatch, tmp_path):
    # Turn ended 20 minutes before the restart on a one-hour cache: still
    # 34 minutes from due. Without rehydration it would never compact.
    mgr, _, rehydrated = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 1200},
        messages={"t1": [_one_hour_call(NOW - 1260)]},
        cache_aware=True,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 1
    candidate = mgr._turn_end_stamps["t1"]
    assert candidate.user_id == "u1"
    assert candidate.ended_at == NOW - 1200
    assert candidate.clock == CacheClock(anchor=NOW - 1260, ttl_seconds=3600)
    assert candidate.route == _rk("anthropic", "http://proxy:8317", "claude-x")
    # The size floor reads the token tracker, which the restart emptied.
    assert rehydrated == ["t1"]

    calls, _ = _ready(mgr)
    assert _sweep(mgr) == (0, 0)  # not due yet
    _freeze(monkeypatch, NOW - 1260 + 3240)
    assert _sweep(mgr) == (1, 1)
    assert calls == [("t1", "u1")]


def test_rehydrate_does_not_restore_a_lapsed_cache(monkeypatch, tmp_path):
    mgr, _, rehydrated = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 3500},
        messages={"t1": [_one_hour_call(NOW - 3595)]},  # inside the guard band
        cache_aware=True,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    assert mgr._turn_end_stamps == {}
    assert rehydrated == []


def test_rehydrate_restores_a_fixed_delay_candidate_still_pending(monkeypatch, tmp_path):
    mgr, _, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [HumanMessage(content="hi"), AIMessage(content="yo")]},
        after_seconds=210,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 1
    assert mgr._turn_end_stamps["t1"].clock is None
    assert mgr._turn_end_stamps["t1"].ended_at == NOW - 100


def test_rehydrate_drops_a_fixed_delay_candidate_long_past_due(monkeypatch, tmp_path):
    grace = ac.IDLE_COMPACT_REHYDRATE_GRACE_SECONDS
    messages = {"t1": [HumanMessage(content="hi"), AIMessage(content="yo")]}
    mgr, _, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 210 + grace + 1}, messages=messages, after_seconds=210,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0

    mgr, _, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 210 + grace}, messages=messages, after_seconds=210,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 1


def test_rehydrate_skips_threads_older_than_the_lookback(monkeypatch, tmp_path):
    mgr, read, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"old": ac.IDLE_COMPACT_REHYDRATE_LOOKBACK_SECONDS + 1},
        messages={"old": [_one_hour_call(NOW - 100)]},
        cache_aware=True,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    assert read == []  # never paid for a checkpoint read


def test_rehydrate_skips_disabled_threads_without_reading_them(monkeypatch, tmp_path):
    mgr, read, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [_one_hour_call(NOW - 150)]},
        enabled=False,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    assert read == []  # a disabled thread's checkpoint is never decoded


def test_rehydrate_asks_the_store_for_recent_threads_only(monkeypatch, tmp_path):
    # ONE query, filtered by recency in the store: the floor it passes is the
    # id of a checkpoint written the lookback ago.
    from nymeria.core.checkpoint_history import uuid6_floor

    mgr, _, _ = _rehydrate_harness(
        monkeypatch, tmp_path, threads={}, messages={}, cache_aware=True,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    assert mgr._store_floors == [  # type: ignore[attr-defined]
        uuid6_floor(NOW - ac.IDLE_COMPACT_REHYDRATE_LOOKBACK_SECONDS)
    ]


def test_lookback_covers_the_longest_restorable_candidate():
    # A 3600 s fixed delay still inside its grace must be findable.
    assert ac.IDLE_COMPACT_REHYDRATE_LOOKBACK_SECONDS >= (
        3600 + ac.IDLE_COMPACT_REHYDRATE_GRACE_SECONDS
    )


def test_rehydrate_compacts_as_the_threads_owner(monkeypatch, tmp_path):
    mgr, _, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [_one_hour_call(NOW - 150)]},
        owners={"t1": "alice"},
        cache_aware=True,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 1
    assert mgr._turn_end_stamps["t1"].user_id == "alice"


def test_rehydrate_skips_a_thread_whose_owner_is_unknown(monkeypatch, tmp_path):
    # The compaction runs as that user (their graph, their memory files):
    # a guessed account is worse than a skipped thread.
    mgr, read, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [_one_hour_call(NOW - 150)]},
        owners={},
        cache_aware=True,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    assert read == []


def test_rehydrate_finds_the_owner_through_thread_metadata(monkeypatch, tmp_path):
    mgr, _, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [_one_hour_call(NOW - 150)]},
        owners={},
        cache_aware=True,
    )
    (tmp_path / "bob.json").write_text("{}")
    mgr._agent.thread_metadata_manager.get_thread = (
        lambda user_id, thread_id: object() if user_id == "bob" else None
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 1
    assert mgr._turn_end_stamps["t1"].user_id == "bob"


def test_rehydrate_leaves_a_thread_with_a_running_turn_alone(monkeypatch, tmp_path):
    # Its newest checkpoint is mid-turn; the turn stamps a real candidate
    # when it ends.
    mgr, read, rehydrated = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 5},
        messages={"t1": [_one_hour_call(NOW - 30)]},
        cache_aware=True,
    )
    lock = mgr._agent._thread_locks.get_lock("t1")
    assert lock.acquire(blocking=False)
    try:
        assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    finally:
        lock.release()
    assert read == [] and rehydrated == []
    assert mgr._turn_end_stamps == {}


def test_rehydrate_does_not_reseed_a_tracker_a_turn_already_wrote(monkeypatch, tmp_path):
    # Re-seeding moves the tracker's high-water index; a turn that ran since
    # boot would lose its earlier calls from its token and cost record.
    mgr, _, rehydrated = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [_one_hour_call(NOW - 150)]},
        tracker={"t1": (180_000, 400_000)},
        cache_aware=True,
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 1
    assert rehydrated == []


def test_rehydrate_yields_to_a_turn_that_ended_while_it_was_reading(monkeypatch, tmp_path):
    mgr, _, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [_one_hour_call(NOW - 150)]},
        cache_aware=True,
    )
    real = mgr._agent._default_async_graph.aget_state
    live: list = []

    async def aget_state_while_a_turn_ends(config):
        state = await real(config)
        mgr.note_turn_end("t1", "u1")  # the racing turn stamps first
        live.append(mgr._turn_end_stamps["t1"])
        return state

    mgr._agent._default_async_graph.aget_state = aget_state_while_a_turn_ends
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    assert mgr._turn_end_stamps["t1"] is live[0]  # the live stamp survived


def test_rehydrate_never_overwrites_a_live_stamp(monkeypatch, tmp_path):
    mgr, read, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [_one_hour_call(NOW - 150)]},
        cache_aware=True,
    )
    live = _stamp(mgr, ended_at=NOW - 1)
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    assert mgr._turn_end_stamps["t1"] is live
    assert read == []  # and it never paid for the checkpoint read


def test_rehydrate_noop_when_not_auto_compact(monkeypatch, tmp_path):
    mgr, read, _ = _rehydrate_harness(
        monkeypatch, tmp_path,
        threads={"t1": 100},
        messages={"t1": [_one_hour_call(NOW - 150)]},
        context_management="none",
    )
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0
    assert read == []


def test_rehydrate_survives_a_broken_scan(monkeypatch, tmp_path):
    mgr, _, _ = _rehydrate_harness(
        monkeypatch, tmp_path, threads={"t1": 100}, messages={},
    )

    def boom(checkpointer):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(checkpoint_history, "raw_checkpoint_rows", boom)
    assert asyncio.run(mgr.rehydrate_idle_candidates()) == 0


# --- event payload -----------------------------------------------------------


def test_publish_idle_compacted_payload(monkeypatch):
    events: list[dict] = []

    def fake_publish(**kwargs):
        events.append(kwargs)

    from nymeria.core import event_bus

    monkeypatch.setattr(event_bus, "publish_autonomous_event", fake_publish)
    CompactionManager._publish_idle_compacted(
        "t1", "u1", {"success": True, "messages_removed": 7}
    )
    assert len(events) == 1
    event = events[0]
    assert event["event_type"] == "compacted"
    assert event["thread_id"] == "t1"
    assert event["user_id"] == "u1"
    assert event["data"]["idle"] is True
    assert event["data"]["auto_resumed"] is False
    assert event["data"]["messages_removed"] == 7


def test_publish_idle_compacted_swallows_errors(monkeypatch):
    from nymeria.core import event_bus

    def boom(**kwargs):
        raise RuntimeError("bus down")

    monkeypatch.setattr(event_bus, "publish_autonomous_event", boom)
    # Must not raise: visibility is best-effort.
    CompactionManager._publish_idle_compacted("t1", "u1", {"success": True})


# --- API lifecycle registration ----------------------------------------------


def test_register_idle_lifecycle_wires_and_stops_cleanly():
    from fastapi import FastAPI

    from nymeria.triggers.api import _register_idle_compaction_lifecycle

    cancelled: list[bool] = []

    async def shutdown_idle_compactions():
        cancelled.append(True)

    agent = SimpleNamespace(
        _compaction=SimpleNamespace(
            shutdown_idle_compactions=shutdown_idle_compactions
        )
    )
    app = FastAPI()
    _register_idle_compaction_lifecycle(app, agent_getter=lambda: agent)

    startup = [h for h in app.router.on_startup if asyncio.iscoroutinefunction(h)]
    shutdown = [h for h in app.router.on_shutdown if asyncio.iscoroutinefunction(h)]
    assert startup and shutdown

    async def run() -> None:
        await startup[0]()
        assert hasattr(app.state, "idle_compaction_task")
        assert hasattr(app.state, "idle_compaction_stop")
        app.state.idle_compaction_stop.set()
        for handler in shutdown:
            await handler()

    asyncio.run(run())
    # Shutdown cancels in-flight summaries rather than waiting them out.
    assert cancelled == [True]


def test_first_pass_rehydrates_once_then_only_sweeps(monkeypatch):
    from fastapi import FastAPI

    from nymeria.triggers import api as api_module

    calls: list[str] = []

    async def rehydrate():
        calls.append("rehydrate")
        return 2

    async def sweep():
        calls.append("sweep")
        return 0

    agent = SimpleNamespace(
        _compaction=SimpleNamespace(
            rehydrate_idle_candidates=rehydrate,
            run_idle_compact_sweep=sweep,
        )
    )
    captured: dict = {}
    monkeypatch.setattr(
        api_module,
        "_register_periodic_task",
        lambda app, **kwargs: captured.update(kwargs),
    )
    api_module._register_idle_compaction_lifecycle(
        FastAPI(), agent_getter=lambda: agent
    )

    async def run() -> None:
        await captured["run_pass"]()
        await captured["run_pass"]()

    asyncio.run(run())
    assert calls == ["rehydrate", "sweep", "sweep"]
    assert captured["interval_seconds"] == ac.IDLE_COMPACT_SWEEP_INTERVAL_SECONDS
