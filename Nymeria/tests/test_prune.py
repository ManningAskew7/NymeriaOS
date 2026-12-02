"""Tests for PruneManager - the /prune command's deterministic tool-result compression."""

from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any, List

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from nymeria.core.agent_prune import (
    PRUNED_INTERNAL_TYPE,
    SKIP_BELOW_CHARS,
    SOFT_TRUNCATE_CHARS,
    PruneManager,
    _detect_status,
    _format_marker,
    build_pruned_replacements,
)


class _FakeAsyncGraph:
    """Captures aget_state / aupdate_state for assertions."""

    def __init__(self, messages: List[Any]):
        self._messages = list(messages)
        self.updates: List[dict] = []

    async def aget_state(self, config):
        return SimpleNamespace(values={"messages": list(self._messages)})

    async def aupdate_state(self, config, payload):
        self.updates.append(payload)
        by_id = {getattr(m, "id", None): m for m in payload.get("messages", [])}
        self._messages = [by_id.get(m.id, m) for m in self._messages]


def _make_manager(messages: List[Any]) -> tuple[PruneManager, _FakeAsyncGraph]:
    from nymeria.core.token_tracker import TokenTracker

    graph = _FakeAsyncGraph(messages)
    # Post-prune the manager re-estimates context occupancy through the
    # compaction estimator and stores it on the token tracker; give the fake
    # agent both so every prune test exercises that path.
    compaction = SimpleNamespace(
        _estimate_messages_tokens=lambda msgs, _model="": sum(
            len(str(getattr(m, "content", ""))) for m in msgs
        )
        // 4,
        _model_for=lambda _tid: "test-model",
    )
    from nymeria.core.thread_lock_manager import ThreadLockManager

    agent = SimpleNamespace(
        _default_async_graph=graph,
        _compaction=compaction,
        _token_tracker=TokenTracker(),
        _thread_locks=ThreadLockManager(),
    )
    mgr = PruneManager(agent)
    return mgr, graph


def _big_content(n: int = 1000) -> str:
    return "x" * n


class TestFormatMarker:
    def test_includes_size_and_status(self):
        marker = _format_marker(4523, "success")
        assert "4523" in marker
        assert "success" in marker
        assert "/prune" in marker
        assert "Call this tool again" in marker

    def test_error_status(self):
        marker = _format_marker(87, "error")
        assert "87" in marker
        assert "error" in marker


class TestDetectStatus:
    def test_status_field_error(self):
        msg = ToolMessage(content="anything", tool_call_id="tc1", status="error")
        assert _detect_status(msg, "anything") == "error"

    def test_content_error_prefix(self):
        msg = ToolMessage(content="[Error]: boom", tool_call_id="tc1")
        assert _detect_status(msg, "[Error]: boom") == "error"

    def test_success_default(self):
        msg = ToolMessage(content="ok result", tool_call_id="tc1")
        assert _detect_status(msg, "ok result") == "success"


class TestPruneNow:
    @pytest.mark.asyncio
    async def test_rewrites_large_tool_message(self):
        big = _big_content(800)
        messages = [
            HumanMessage(content="hi", id="h1"),
            AIMessage(content="ok", id="a1"),
            ToolMessage(content=big, tool_call_id="tc1", name="gmail_search", id="t1"),
        ]
        mgr, graph = _make_manager(messages)
        result = await mgr.prune_now("thread-x")
        assert result["success"] is True
        assert result["pruned_count"] == 1
        assert result["chars_before"] == 800
        assert result["chars_after"] < 800
        assert result["chars_saved"] == 800 - result["chars_after"]

        replaced = [m for m in graph._messages if m.id == "t1"][0]
        assert "/prune" in replaced.content
        assert "800" in replaced.content
        assert replaced.tool_call_id == "tc1"
        assert replaced.name == "gmail_search"
        assert replaced.id == "t1"

    @pytest.mark.asyncio
    async def test_sets_internal_type_marker(self):
        messages = [
            ToolMessage(content=_big_content(500), tool_call_id="tc1", id="t1"),
        ]
        mgr, graph = _make_manager(messages)
        await mgr.prune_now("t")
        replaced = graph._messages[0]
        assert replaced.additional_kwargs["internal_type"] == PRUNED_INTERNAL_TYPE
        assert replaced.additional_kwargs["original_chars"] == 500
        assert replaced.additional_kwargs["original_status"] == "success"
        assert "pruned_at" in replaced.additional_kwargs

    @pytest.mark.asyncio
    async def test_skips_already_pruned(self):
        already = ToolMessage(
            content="[/prune placeholder ...]",
            tool_call_id="tc1",
            id="t1",
        )
        already.additional_kwargs["internal_type"] = PRUNED_INTERNAL_TYPE
        messages = [already]
        mgr, graph = _make_manager(messages)
        result = await mgr.prune_now("t")
        assert result["pruned_count"] == 0
        assert result["skipped_already_pruned"] == 1
        assert graph.updates == []

    @pytest.mark.asyncio
    async def test_skips_short_results(self):
        messages = [
            ToolMessage(content="x" * SKIP_BELOW_CHARS, tool_call_id="tc1", id="t1"),
            ToolMessage(content="x" * (SKIP_BELOW_CHARS + 1), tool_call_id="tc2", id="t2"),
        ]
        mgr, graph = _make_manager(messages)
        result = await mgr.prune_now("t")
        assert result["pruned_count"] == 1
        assert result["skipped_too_short"] == 1
        replaced_ids = [m.id for m in graph.updates[0]["messages"]]
        assert replaced_ids == ["t2"]

    @pytest.mark.asyncio
    async def test_detects_error_via_status_field(self):
        messages = [
            ToolMessage(
                content="x" * 500, tool_call_id="tc1", id="t1", status="error",
            ),
        ]
        mgr, graph = _make_manager(messages)
        await mgr.prune_now("t")
        replaced = graph._messages[0]
        assert replaced.additional_kwargs["original_status"] == "error"
        assert "error" in replaced.content

    @pytest.mark.asyncio
    async def test_detects_error_via_content_prefix(self):
        messages = [
            ToolMessage(content="[Error]: " + "x" * 500, tool_call_id="tc1", id="t1"),
        ]
        mgr, graph = _make_manager(messages)
        await mgr.prune_now("t")
        replaced = graph._messages[0]
        assert replaced.additional_kwargs["original_status"] == "error"

    @pytest.mark.asyncio
    async def test_empty_state(self):
        mgr, graph = _make_manager([])
        result = await mgr.prune_now("t")
        assert result["success"] is True
        assert result["pruned_count"] == 0
        assert graph.updates == []

    @pytest.mark.asyncio
    async def test_no_tool_messages(self):
        messages = [
            HumanMessage(content="hi", id="h1"),
            AIMessage(content="ok", id="a1"),
        ]
        mgr, graph = _make_manager(messages)
        result = await mgr.prune_now("t")
        assert result["success"] is True
        assert result["pruned_count"] == 0
        assert graph.updates == []

    @pytest.mark.asyncio
    async def test_idempotent_second_call(self):
        messages = [
            ToolMessage(content=_big_content(800), tool_call_id="tc1", id="t1"),
        ]
        mgr, graph = _make_manager(messages)
        first = await mgr.prune_now("t")
        assert first["pruned_count"] == 1
        second = await mgr.prune_now("t")
        assert second["pruned_count"] == 0
        assert second["skipped_already_pruned"] == 1
        assert len(graph.updates) == 1

    @pytest.mark.asyncio
    async def test_refreshes_context_occupancy_by_the_pruned_delta(self):
        """A successful prune drops the context bar immediately (repair-pass
        defect #7) by SUBTRACTING what it removed from the tracked figure,
        so the fixed prompt overhead the measurement carried stays counted
        (#260: replacing it with a messages-only estimate under-reported by
        the whole overhead until the next turn, and compaction fired late)."""
        messages = [
            ToolMessage(content=_big_content(8000), tool_call_id="tc1", id="t1"),
        ]
        mgr, graph = _make_manager(messages)
        tracker = mgr._agent._token_tracker
        estimate = mgr._agent._compaction._estimate_messages_tokens
        before = estimate(messages)  # 2,000 message tokens by the fake estimator
        tracker.set_context_estimate("t", 9_999, context_model="test-model")

        result = await mgr.prune_now("t")

        assert result["success"] is True
        after = estimate(graph._messages)
        assert 0 < after < before
        occupancy = tracker.get_usage("t").context_tokens
        assert occupancy == 9_999 - (before - after)
        assert occupancy > 9_999 - before  # the overhead (9,999 - 2,000) survived

    @pytest.mark.asyncio
    async def test_prune_occupancy_never_drops_below_the_remaining_messages(self):
        messages = [
            ToolMessage(content=_big_content(8000), tool_call_id="tc1", id="t1"),
        ]
        mgr, graph = _make_manager(messages)
        tracker = mgr._agent._token_tracker
        tracker.set_context_estimate("t", 100, context_model="test-model")

        await mgr.prune_now("t")

        after = mgr._agent._compaction._estimate_messages_tokens(graph._messages)
        assert tracker.get_usage("t").context_tokens == after

    @pytest.mark.asyncio
    async def test_prune_without_a_prior_figure_estimates_the_remaining_messages(self):
        messages = [
            ToolMessage(content=_big_content(8000), tool_call_id="tc1", id="t1"),
        ]
        mgr, graph = _make_manager(messages)
        tracker = mgr._agent._token_tracker

        await mgr.prune_now("t")

        after = mgr._agent._compaction._estimate_messages_tokens(graph._messages)
        usage = tracker.get_usage("t")
        assert usage.context_tokens == after
        assert usage.context_model == "test-model"

    @pytest.mark.asyncio
    async def test_noop_prune_keeps_existing_occupancy(self):
        """Nothing pruned = no state write = no re-estimate."""
        messages = [
            ToolMessage(content="tiny", tool_call_id="tc1", id="t1"),
        ]
        mgr, _graph = _make_manager(messages)
        tracker = mgr._agent._token_tracker
        tracker.set_context_estimate("t", 1_234)

        result = await mgr.prune_now("t")

        assert result["success"] is True
        assert tracker.get_usage("t").context_tokens == 1_234

    @pytest.mark.asyncio
    async def test_preserves_other_additional_kwargs(self):
        msg = ToolMessage(content=_big_content(500), tool_call_id="tc1", id="t1")
        msg.additional_kwargs["existing_key"] = "preserved"
        mgr, graph = _make_manager([msg])
        await mgr.prune_now("t")
        replaced = graph._messages[0]
        assert replaced.additional_kwargs["existing_key"] == "preserved"
        assert replaced.additional_kwargs["internal_type"] == PRUNED_INTERNAL_TYPE

    @pytest.mark.asyncio
    async def test_multiple_tool_messages_all_pruned(self):
        messages = [
            ToolMessage(content=_big_content(400), tool_call_id="tc1", id="t1"),
            AIMessage(content="thinking", id="a1"),
            ToolMessage(content=_big_content(900), tool_call_id="tc2", id="t2"),
            HumanMessage(content="more", id="h1"),
            ToolMessage(content=_big_content(700), tool_call_id="tc3", id="t3"),
        ]
        mgr, graph = _make_manager(messages)
        result = await mgr.prune_now("t")
        assert result["pruned_count"] == 3
        assert result["chars_before"] == 400 + 900 + 700
        replaced_ids = {m.id for m in graph.updates[0]["messages"]}
        assert replaced_ids == {"t1", "t2", "t3"}

    @pytest.mark.asyncio
    async def test_aget_state_failure_returns_error(self):
        class _BrokenGraph:
            async def aget_state(self, config):
                raise RuntimeError("db down")

        from nymeria.core.thread_lock_manager import ThreadLockManager

        agent = SimpleNamespace(_default_async_graph=_BrokenGraph(), _thread_locks=ThreadLockManager())
        mgr = PruneManager(agent)
        result = await mgr.prune_now("t")
        assert result["success"] is False
        # A failed prune still hands the thread back.
        assert not agent._thread_locks.get_lock("t").locked()
        assert "db down" in result["reason"]

    @pytest.mark.asyncio
    async def test_aupdate_state_failure_returns_error(self):
        class _BrokenGraph:
            async def aget_state(self, config):
                return SimpleNamespace(values={"messages": [
                    ToolMessage(content=_big_content(500), tool_call_id="tc1", id="t1"),
                ]})

            async def aupdate_state(self, config, payload):
                raise RuntimeError("write failed")

        from nymeria.core.thread_lock_manager import ThreadLockManager

        agent = SimpleNamespace(_default_async_graph=_BrokenGraph(), _thread_locks=ThreadLockManager())
        mgr = PruneManager(agent)
        result = await mgr.prune_now("t")
        assert result["success"] is False
        # A failed prune still hands the thread back.
        assert not agent._thread_locks.get_lock("t").locked()
        assert "write failed" in result["reason"]


class TestBuildPrunedReplacements:
    """Pure function shared by /prune and dream seeding."""

    def test_full_mode_uses_placeholder(self):
        msgs = [ToolMessage(content=_big_content(1000), tool_call_id="tc1", id="t1")]
        reps, stats = build_pruned_replacements(msgs, mode="full")
        assert len(reps) == 1
        assert "/prune placeholder" in reps[0].content
        assert reps[0].additional_kwargs["prune_mode"] == "full"
        assert stats["pruned_count"] == 1

    def test_soft_mode_keeps_head_and_tags(self):
        content = ("A" * 600) + ("B" * 600)  # 1200 chars
        msgs = [ToolMessage(content=content, tool_call_id="tc1", id="t1")]
        reps, stats = build_pruned_replacements(msgs, mode="soft")
        assert len(reps) == 1
        body = reps[0].content
        # Head preserved, tail dropped.
        assert body.startswith("A" * 100)
        assert "B" not in body
        assert "truncated" in body
        # Roughly the head plus a short tag, well under the original.
        assert len(body) < SOFT_TRUNCATE_CHARS + 200
        assert reps[0].additional_kwargs["prune_mode"] == "soft"
        assert reps[0].additional_kwargs["original_chars"] == 1200
        assert stats["chars_saved"] > 0

    def test_soft_mode_skips_below_its_threshold(self):
        # 400 chars: pruned under full (>200), skipped under soft (<500).
        msgs = [ToolMessage(content=_big_content(400), tool_call_id="tc1", id="t1")]
        reps_full, sf = build_pruned_replacements(msgs, mode="full")
        reps_soft, ss = build_pruned_replacements(msgs, mode="soft")
        assert sf["pruned_count"] == 1
        assert ss["pruned_count"] == 0
        assert ss["skipped_too_short"] == 1
        assert reps_soft == []

    def test_skips_already_pruned_across_modes(self):
        already = ToolMessage(content=_big_content(1000), tool_call_id="tc1", id="t1")
        already.additional_kwargs["internal_type"] = PRUNED_INTERNAL_TYPE
        reps, stats = build_pruned_replacements([already], mode="soft")
        assert reps == []
        assert stats["skipped_already_pruned"] == 1

    def test_preserves_id_and_tool_call_id(self):
        msgs = [
            ToolMessage(content=_big_content(800), tool_call_id="tc9", name="web", id="m9")
        ]
        reps, _ = build_pruned_replacements(msgs, mode="soft")
        assert reps[0].id == "m9"
        assert reps[0].tool_call_id == "tc9"
        assert reps[0].name == "web"


class TestSoftBoundaryAndEscalation:
    def test_soft_never_bloats_near_threshold(self):
        # Content just over 500 would bloat (500-char head + ~85-char tag), so
        # soft must SKIP it rather than produce a larger message.
        for n in (501, 540, 583):
            reps, stats = build_pruned_replacements(
                [ToolMessage(content="X" * n, tool_call_id="c", id="m")], mode="soft"
            )
            assert reps == [], f"n={n} should be skipped, not bloated"
            assert stats["pruned_count"] == 0
            assert stats["skipped_too_short"] == 1

    def test_soft_prunes_once_it_actually_saves(self):
        reps, stats = build_pruned_replacements(
            [ToolMessage(content="X" * 1000, tool_call_id="c", id="m")], mode="soft"
        )
        assert len(reps) == 1
        assert len(reps[0].content) < 1000
        assert stats["chars_saved"] > 0

    def test_full_escalates_soft_pruned_entry(self):
        msgs = [ToolMessage(content="Z" * 5000, tool_call_id="c", id="m")]
        soft, _ = build_pruned_replacements(msgs, mode="soft")
        assert soft[0].additional_kwargs["original_chars"] == 5000

        # /prune full should reclaim the rest of a previously soft-pruned entry.
        full, stats = build_pruned_replacements(soft, mode="full")
        assert len(full) == 1
        assert "/prune placeholder" in full[0].content
        # True original is preserved across the escalation, not the soft length.
        assert full[0].additional_kwargs["original_chars"] == 5000
        assert stats["pruned_count"] == 1

        # full -> full is then an idempotent no-op.
        again, again_stats = build_pruned_replacements(full, mode="full")
        assert again == []
        assert again_stats["skipped_already_pruned"] == 1

    def test_soft_does_not_escalate_soft(self):
        msgs = [ToolMessage(content="Z" * 5000, tool_call_id="c", id="m")]
        soft, _ = build_pruned_replacements(msgs, mode="soft")
        again, stats = build_pruned_replacements(soft, mode="soft")
        assert again == []
        assert stats["skipped_already_pruned"] == 1


class TestPruneSoftMode:
    @pytest.mark.asyncio
    async def test_prune_now_soft_truncates(self):
        msgs = [ToolMessage(content=("Z" * 1200), tool_call_id="tc1", id="t1")]
        mgr, graph = _make_manager(msgs)
        result = await mgr.prune_now("t", mode="soft")
        assert result["success"] is True
        assert result["pruned_count"] == 1
        replaced = graph._messages[0]
        assert replaced.content.startswith("Z" * 100)
        assert "truncated" in replaced.content
        assert replaced.additional_kwargs["prune_mode"] == "soft"

    @pytest.mark.asyncio
    async def test_prune_now_rejects_unknown_mode(self):
        mgr, graph = _make_manager(
            [ToolMessage(content=_big_content(800), tool_call_id="tc1", id="t1")]
        )
        result = await mgr.prune_now("t", mode="medium")
        assert result["success"] is False
        assert "mode" in result["reason"].lower()
        assert graph.updates == []


# -- The memory baseline survives /prune ---------------------------------------
#
# A fresh thread is seeded with a memory_read exchange (global + thread memory),
# and compaction rebuilds the thread around the same exchange. Those reads are
# the agent's memory baseline, not ordinary tool output: pruning them leaves
# "call this tool again" where the notepad was, and nothing prompts the agent to.


def _seed(internal_type: str, *, size: int = 900) -> list:
    from nymeria.core.agent_memory_seed import build_memory_exchange

    return build_memory_exchange(
        opener_internal_type=internal_type,
        opener_text="[Session start]",
        global_text="G" * size,
        thread_text="T" * size,
        team_text="M" * size,
        trailing_text="Memory loaded.",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["full", "soft"])
@pytest.mark.parametrize("internal_type", ["memory_init", "memory_seed_marker"])
async def test_prune_leaves_the_seeded_memory_reads_whole(internal_type, mode):
    seed = _seed(internal_type)
    ordinary = ToolMessage(content=_big_content(900), tool_call_id="tc-web", name="web_fetch", id="web")
    messages = [*seed, HumanMessage(content="go", id="h1"), AIMessage(content="", id="a1"), ordinary]
    mgr, graph = _make_manager(messages)

    result = await mgr.prune_now("t", mode=mode)

    assert result["success"] is True
    assert result["pruned_count"] == 1
    assert result["skipped_memory_seed"] == 3
    by_id = {m.id: m for m in graph._messages}
    for original in seed:
        assert by_id[original.id].content == original.content
    assert by_id["web"].content != ordinary.content


@pytest.mark.asyncio
async def test_an_ordinary_memory_read_is_still_prunable():
    """Only the SEED is protected: a memory_read the agent made itself mid
    conversation is ordinary tool output."""
    seed = _seed("memory_init")
    later_call = AIMessage(
        content="",
        id="a-mem",
        tool_calls=[{"id": "tc-mem", "name": "memory_read", "args": {"scope": "thread"}, "type": "tool_call"}],
    )
    later_read = ToolMessage(content="N" * 900, tool_call_id="tc-mem", name="memory_read", id="mem")
    mgr, graph = _make_manager([*seed, HumanMessage(content="go", id="h1"), later_call, later_read])

    result = await mgr.prune_now("t")

    assert result["pruned_count"] == 1
    assert [m for m in graph._messages if m.id == "mem"][0].content != later_read.content


@pytest.mark.asyncio
async def test_prune_on_a_seed_only_thread_reports_the_seed_not_an_empty_thread():
    from nymeria.core.command_service import CommandContext, CommandService

    mgr, graph = _make_manager(_seed("memory_init"))
    result = await mgr.prune_now("t")
    assert result["pruned_count"] == 0
    assert result["skipped_memory_seed"] == 3
    assert graph.updates == []

    class _Api:
        async def prune_thread(self, thread_id, mode="full"):
            return result

    ctx = CommandContext(user_id="u", thread_id="t", actor="user", surface="cli", is_admin=True)
    rendered = await CommandService().execute(ctx, "/prune", api=_Api())
    assert "no tool results found" not in rendered.markdown.lower()
    assert "memory" in rendered.markdown.lower()


# -- /prune never races a running turn -----------------------------------------


@pytest.mark.asyncio
async def test_prune_refuses_a_thread_whose_turn_lock_is_held():
    from nymeria.core.agent_prune import PRUNE_BUSY_MESSAGE

    messages = [ToolMessage(content=_big_content(900), tool_call_id="tc1", id="t1")]
    mgr, graph = _make_manager(messages)
    lock = mgr._agent._thread_locks.get_lock("busy")
    assert lock.acquire(blocking=False)
    try:
        result = await mgr.prune_now("busy")
    finally:
        lock.release()

    assert result == {"success": False, "busy": True, "reason": PRUNE_BUSY_MESSAGE}
    assert graph.updates == []

    # Idle again: the same prune goes through and leaves the lock free.
    result = await mgr.prune_now("busy")
    assert result["pruned_count"] == 1
    assert not lock.locked()


@pytest.mark.asyncio
async def test_a_turn_arriving_mid_prune_waits_instead_of_queueing_behind_it():
    """While the prune holds the lock the thread is 'releasing': a contender
    waits to run as the next turn rather than enqueueing for absorption by a
    holder that never drains (the clear-history contract)."""
    from nymeria.core.pending_prompt_queue import (
        PendingPrompt,
        PendingPromptQueueClosingError,
        get_pending_queue,
    )

    refused: list[bool] = []
    mgr, graph = _make_manager([ToolMessage(content=_big_content(900), tool_call_id="tc1", id="t1")])
    original_update = graph.aupdate_state

    async def contender_arrives(config, payload):
        assert mgr._agent._thread_locks.get_lock("live").locked()
        prompt = PendingPrompt(
            message="hi", source="user", source_id=None, source_label="User", user_id="u",
            enqueued_at=0.0, is_autonomous=False, fanout_mailbox=None,
            notify_event=threading.Event(), consumer_loop=None,
        )
        try:
            get_pending_queue().enqueue("live", prompt)
            refused.append(False)
        except PendingPromptQueueClosingError:
            refused.append(True)
        await original_update(config, payload)

    graph.aupdate_state = contender_arrives
    await mgr.prune_now("live")

    assert refused == [True]
    assert get_pending_queue().size("live") == 0
    assert not get_pending_queue().is_releasing("live")
    assert not mgr._agent._thread_locks.get_lock("live").locked()



@pytest.mark.asyncio
async def test_a_prune_that_removed_something_tells_clients_to_refresh_the_context_bar():
    from nymeria.core.command_service import CommandContext, CommandService

    class _Api:
        def __init__(self, pruned):
            self.pruned = pruned

        async def prune_thread(self, thread_id, mode="full"):
            return {"success": True, "pruned_count": self.pruned, "chars_saved": 900 * self.pruned}

    ctx = CommandContext(user_id="u", thread_id="t", actor="user", surface="cli", is_admin=True)
    did = await CommandService().execute(ctx, "/prune", api=_Api(1))
    assert did.data == {"state": {"thread_context_updated": True}}
    nothing = await CommandService().execute(ctx, "/prune", api=_Api(0))
    assert not (nothing.data or {}).get("state")
