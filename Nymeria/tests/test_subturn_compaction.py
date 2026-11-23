"""Tests for the sub-turn-boundary auto-compaction trigger (Phase 2b)."""

from __future__ import annotations

from types import SimpleNamespace

from langchain_core.messages import AIMessage, ToolMessage

from nymeria.core import agent_compaction as ac
from nymeria.core.agent import NymeriaAgent
from nymeria.core.agent_compaction import CompactionManager
from nymeria.vendor.react_agent import nodes as vendor_nodes


def _ai_with_input_tokens(n: int) -> AIMessage:
    return AIMessage(
        content="x",
        usage_metadata={"input_tokens": n, "output_tokens": 5, "total_tokens": n + 5},
    )


def _manager(monkeypatch, *, mode_pct=0.8, limit=100_000, context_management="auto_compact"):
    agent = SimpleNamespace(
        settings=SimpleNamespace(context_management=context_management),
        _get_llm_config_for_thread=lambda tid: SimpleNamespace(model="x"),
    )
    mgr = object.__new__(CompactionManager)
    mgr._agent = agent
    monkeypatch.setattr(ac, "get_context_limit", lambda m: limit)
    monkeypatch.setattr(
        mgr, "_resolve_threshold_config", lambda tid: ("percentage", mode_pct, 100_000)
    )
    return mgr


# --- CompactionManager.should_subturn_compact ------------------------------

def test_should_subturn_compact_token_mode_reserves_the_output_cap(monkeypatch):
    """#115 at the sub-turn site: an oversized token setting with a 50k cap
    on a 1.05M window fires at 1,000,000, not at the window edge."""
    agent = SimpleNamespace(
        settings=SimpleNamespace(context_management="auto_compact"),
        _get_llm_config_for_thread=lambda tid: SimpleNamespace(model="x", max_tokens=50_000),
    )
    mgr = object.__new__(CompactionManager)
    mgr._agent = agent
    monkeypatch.setattr(ac, "get_context_limit", lambda m: 1_050_000)
    monkeypatch.setattr(
        mgr, "_resolve_threshold_config", lambda tid: ("tokens", 0.8, 2_000_000)
    )

    assert mgr.should_subturn_compact("t1", [_ai_with_input_tokens(999_999)]) is False
    assert mgr.should_subturn_compact("t1", [_ai_with_input_tokens(1_000_000)]) is True


def test_should_subturn_compact_true_over_threshold(monkeypatch):
    mgr = _manager(monkeypatch)  # trigger = 0.8 * 100k = 80k
    msgs = [_ai_with_input_tokens(90_000), ToolMessage(content="r", tool_call_id="a")]
    assert mgr.should_subturn_compact("t1", msgs) is True


def test_should_subturn_compact_false_under_threshold(monkeypatch):
    mgr = _manager(monkeypatch)
    msgs = [_ai_with_input_tokens(50_000), ToolMessage(content="r", tool_call_id="a")]
    assert mgr.should_subturn_compact("t1", msgs) is False


def test_should_subturn_compact_false_when_not_auto_compact(monkeypatch):
    mgr = _manager(monkeypatch, context_management="none")
    msgs = [_ai_with_input_tokens(90_000)]
    assert mgr.should_subturn_compact("t1", msgs) is False


def test_should_subturn_compact_false_without_usage(monkeypatch):
    mgr = _manager(monkeypatch)
    # No AIMessage carrying usage metadata -> cannot decide -> False.
    assert mgr.should_subturn_compact("t1", [ToolMessage(content="r", tool_call_id="a")]) is False


# --- NymeriaAgent.should_halt_for_subturn_compaction -----------------------

def _agent_stub(*, decision: bool, compactions=0, context_management="auto_compact", compacting=()):
    return SimpleNamespace(
        settings=SimpleNamespace(context_management=context_management),
        MAX_COMPACTIONS_PER_TURN=NymeriaAgent.MAX_COMPACTIONS_PER_TURN,
        _compactions_this_turn={"t1": compactions} if compactions else {},
        _subturn_compact_requested=set(),
        _compacting_threads=set(compacting),
        _compaction=SimpleNamespace(should_subturn_compact=lambda tid, msgs: decision),
    )


def test_should_halt_flags_when_over_threshold():
    me = _agent_stub(decision=True)
    halted = NymeriaAgent.should_halt_for_subturn_compaction(me, "t1", [])
    assert halted is True
    assert "t1" in me._subturn_compact_requested


def test_should_halt_false_when_under_threshold():
    me = _agent_stub(decision=False)
    halted = NymeriaAgent.should_halt_for_subturn_compaction(me, "t1", [])
    assert halted is False
    assert "t1" not in me._subturn_compact_requested


def test_should_halt_respects_per_turn_cap():
    me = _agent_stub(decision=True, compactions=NymeriaAgent.MAX_COMPACTIONS_PER_TURN)
    halted = NymeriaAgent.should_halt_for_subturn_compaction(me, "t1", [])
    assert halted is False  # cap reached -> let the continuation finish
    assert "t1" not in me._subturn_compact_requested


def test_should_halt_false_when_not_auto_compact():
    me = _agent_stub(decision=True, context_management="none")
    assert NymeriaAgent.should_halt_for_subturn_compaction(me, "t1", []) is False


def test_should_halt_false_during_compaction_turn():
    # The compaction summary turn runs on oversized context and calls tools;
    # it must be exempt or compaction would re-enter compaction (and never
    # produce a summary).
    me = _agent_stub(decision=True, compacting=("t1",))
    assert NymeriaAgent.should_halt_for_subturn_compaction(me, "t1", []) is False
    assert "t1" not in me._subturn_compact_requested


# --- route_after_tools integration -----------------------------------------

def test_route_after_tools_halts_on_compaction_flag(monkeypatch):
    flagged = {}

    def fake_should_halt(thread_id, messages):
        flagged["called"] = (thread_id, len(messages))
        return True

    fake_agent = SimpleNamespace(should_halt_for_subturn_compaction=fake_should_halt)
    monkeypatch.setattr("nymeria.core.agent.get_current_agent", lambda: fake_agent)

    state = {"messages": [
        AIMessage(content="", tool_calls=[
            {"id": "a", "name": "x", "args": {}, "type": "tool_call"},
        ]),
        ToolMessage(content="r", tool_call_id="a", name="x"),
    ]}
    config = {"configurable": {"thread_id": "t1"}}

    assert vendor_nodes.route_after_tools(state, config) == "end"
    assert flagged["called"] == ("t1", 2)


def test_route_after_tools_continues_when_not_flagged(monkeypatch):
    fake_agent = SimpleNamespace(should_halt_for_subturn_compaction=lambda *a: False)
    monkeypatch.setattr("nymeria.core.agent.get_current_agent", lambda: fake_agent)

    state = {"messages": [
        AIMessage(content="", tool_calls=[
            {"id": "a", "name": "x", "args": {}, "type": "tool_call"},
        ]),
        ToolMessage(content="r", tool_call_id="a", name="x"),
    ]}
    config = {"configurable": {"thread_id": "t1"}}

    assert vendor_nodes.route_after_tools(state, config) == "agent"


def _queued_route(monkeypatch, *, compacting):
    """route_after_tools on a thread with one prompt queued; returns (route, backend)."""
    from nymeria.core.pending_prompt_queue import (
        InMemoryPendingPromptQueue,
        make_pending_prompt,
        set_pending_queue,
    )

    fake_agent = SimpleNamespace(
        should_halt_for_subturn_compaction=lambda *a: False,
        _compacting_threads={"t1"} if compacting else set(),
        _max_iterations_for_thread=lambda thread_id: 50,
    )
    monkeypatch.setattr("nymeria.core.agent.get_current_agent", lambda: fake_agent)
    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    backend.enqueue("t1", make_pending_prompt(
        message="while you were summarizing", source="user", source_id=None,
        source_label="u", user_id="u1", is_autonomous=False, fanout_mailbox=None,
    ))
    state = {"messages": [
        AIMessage(content="Saving what matters first.", tool_calls=[
            {"id": "a", "name": "memory_add", "args": {}, "type": "tool_call"},
        ]),
        ToolMessage(content="saved", tool_call_id="a", name="memory_add"),
    ]}
    return vendor_nodes.route_after_tools(state, {"configurable": {"thread_id": "t1"}}), backend


def test_route_after_tools_never_halts_a_summary_turn_for_a_queued_prompt(monkeypatch):
    from nymeria.core.pending_prompt_queue import reset_pending_queue_for_tests

    try:
        route, backend = _queued_route(monkeypatch, compacting=True)
        # The summary turn goes on to its final answer; the prompt is deferred,
        # not lost, and no halt was recorded against the turn.
        assert route == "agent"
        assert backend.size("t1") == 1
        assert backend.consume_halt_observation("t1") == 0

        route, backend = _queued_route(monkeypatch, compacting=False)
        assert route == "end"
        assert backend.consume_halt_observation("t1") == 1
    finally:
        reset_pending_queue_for_tests()
