"""Tests for the retained-turn compaction redesign (Phase 2a).

Compaction runs the real compact turn for its memory writes + summary, then
discards the turn and rebuilds the thread to a resume opener + authentic memory
read-back (no trailing assistant message, so a {"messages": []} re-drive
resumes the agent).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage

from nymeria.core import agent_memory_seed
from nymeria.core.agent_compaction import (
    COMPACT_PROMPT,
    MAX_COMPACT_PRIORITY_CHARS,
    CompactionManager,
    SummaryOutcome,
    _normalize_priority,
)
from nymeria.core.agent_history import format_conversation_history


class _FakeCompactGraph:
    """Minimal async graph that simulates the add_messages reducer."""

    def __init__(self, messages):
        self.messages = list(messages)
        self.checkpointer = SimpleNamespace(aget_tuple=self._aget_tuple)

    async def aget_state(self, config):
        return SimpleNamespace(
            values={"messages": list(self.messages)},
            config={"configurable": {"checkpoint_id": "cp1"}},
        )

    async def aupdate_state(self, config, payload):
        msgs = payload["messages"]
        remove_ids = {m.id for m in msgs if isinstance(m, RemoveMessage)}
        keep = [m for m in self.messages if m.id not in remove_ids]
        appended = [m for m in msgs if not isinstance(m, RemoveMessage)]
        self.messages = keep + appended

    async def _aget_tuple(self, config):
        return SimpleNamespace(checkpoint={"channel_versions": {}})


def _manager_with(messages, monkeypatch, *, summary="## Active Goal\nship"):
    graph = _FakeCompactGraph(messages)
    agent = SimpleNamespace(
        _default_async_graph=graph,
        _token_tracker=SimpleNamespace(reset_after_compact=lambda *a, **k: None),
    )
    manager = CompactionManager(agent)  # type: ignore[bad-argument-type]

    async def fake_summary(thread_id, user_id, priority=None):
        return SummaryOutcome(summary=summary)

    manager._generate_summary = fake_summary  # type: ignore[method-assign]
    monkeypatch.setattr(agent_memory_seed, "read_global_memory", lambda u, t: "GLOBAL-NOW")
    monkeypatch.setattr(agent_memory_seed, "read_thread_memory", lambda u, t: "THREAD-NOW")
    monkeypatch.setattr(
        "nymeria.core.agent_compaction.prune_checkpoints_before",
        lambda *a, **k: (0, 0, 0),
    )
    return manager, graph


def test_run_compact_turn_and_prune_builds_retained_tail(monkeypatch):
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(6)]
    manager, graph = _manager_with(pre, monkeypatch, summary="## Active Goal\nship the thing")

    result = asyncio.run(
        manager._run_compact_turn_and_prune("t1", "u1", auto_resumed=True)
    )

    assert result["success"] is True
    # Counts are conversational (user turns + assistant replies), not raw
    # checkpoint objects: the 6 plain user messages count, the scaffolding-only
    # retained tail counts as 0.
    assert result["messages_before"] == 6
    assert result["messages_after"] == 0
    assert result["messages_removed"] == 6

    # State is exactly the retained tail: resume opener + read-back, no trailer.
    msgs = graph.messages
    assert len(msgs) == 4
    opener, ai_calls, tool_g, tool_t = msgs
    assert isinstance(opener, HumanMessage)
    assert opener.additional_kwargs["internal_type"] == "memory_seed_marker"
    assert opener.additional_kwargs["summary"] == "## Active Goal\nship the thing"
    assert opener.additional_kwargs["messages_removed"] == 6
    assert opener.additional_kwargs["auto_resumed"] is True
    assert "[Session resume]" in opener.content
    assert "ship the thing" in opener.content  # summary embedded inline

    assert isinstance(ai_calls, AIMessage) and ai_calls.tool_calls
    assert isinstance(tool_g, ToolMessage) and isinstance(tool_t, ToolMessage)
    assert {tool_g.content, tool_t.content} == {"GLOBAL-NOW", "THREAD-NOW"}
    # Ends on a ToolMessage (so a {"messages": []} re-drive resumes the agent).
    assert isinstance(msgs[-1], ToolMessage)
    # No dangling: tool_call ids are matched.
    assert {tc["id"] for tc in ai_calls.tool_calls} == {tool_g.tool_call_id, tool_t.tool_call_id}


def test_count_conversational_messages_excludes_tool_traffic_and_scaffolding():
    # A realistic checkpoint: user turns, an assistant tool-call step + its
    # result, assistant text replies, an autonomous wake-up + a prior
    # compaction's resume opener (both internal scaffolding), plus a
    # thinking-only assistant step. Only the 5 conversation messages count.
    msgs = [
        HumanMessage(content="hello", id="h1"),                                  # +1 user
        AIMessage(content="", id="a1", tool_calls=[                              # tool-call only
            {"id": "x", "name": "web_search", "args": {}, "type": "tool_call"},
        ]),
        ToolMessage(content="results...", tool_call_id="x", name="web_search", id="t1"),  # tool result
        AIMessage(content="Here are the results.", id="a2"),                     # +1 reply
        HumanMessage(content="thanks", id="h2"),                                 # +1 user
        HumanMessage(                                                           # autonomous wake-up
            content="[Trigger: ticker]", id="auto",
            additional_kwargs={"internal": True, "internal_type": "autonomous_wakeup"},
        ),
        AIMessage(content="Checked, nothing new.", id="a3"),                     # +1 reply
        HumanMessage(                                                           # prior resume opener
            content="[Session resume] ...", id="seed",
            additional_kwargs={"internal": True, "internal_type": "memory_seed_marker"},
        ),
        AIMessage(content=[                                                      # +1 reply (text block)
            {"type": "thinking", "thinking": "hmm"},
            {"type": "text", "text": "Done."},
        ], id="a4"),
        AIMessage(content=[                                                      # thinking only
            {"type": "thinking", "thinking": "still pondering"},
        ], id="a5"),
    ]

    assert CompactionManager._count_conversational_messages(msgs) == 5
    # The raw object count (what the buggy notice used to report) is far higher.
    assert len(msgs) == 10


def test_run_compact_turn_and_prune_counts_only_conversation(monkeypatch):
    # Mixed pre-compaction state: 4 conversation messages buried among tool
    # traffic and internal scaffolding (7 raw objects). The notice must report 4.
    pre = [
        HumanMessage(content="hello", id="h1"),
        AIMessage(content="", id="a1", tool_calls=[
            {"id": "x", "name": "web_search", "args": {}, "type": "tool_call"},
        ]),
        ToolMessage(content="results...", tool_call_id="x", name="web_search", id="t1"),
        AIMessage(content="Here are the results.", id="a2"),
        HumanMessage(content="thanks", id="h2"),
        HumanMessage(
            content="[Trigger: ticker]", id="auto",
            additional_kwargs={"internal": True, "internal_type": "autonomous_wakeup"},
        ),
        AIMessage(content="Checked, nothing new.", id="a3"),
    ]
    manager, _graph = _manager_with(pre, monkeypatch)

    result = asyncio.run(
        manager._run_compact_turn_and_prune("t1", "u1", auto_resumed=False)
    )

    assert result["success"] is True
    assert result["messages_before"] == 4
    assert result["messages_after"] == 0
    assert result["messages_removed"] == 4


def test_successful_compaction_drops_the_idle_candidate_and_its_cache_window(monkeypatch):
    # Post-turn auto-compaction runs AFTER the turn recorded its usage (and
    # with it the prompt-cache window) and BEFORE the turn-end stamp. The
    # window describes a prefix this compaction just replaced, so the turn
    # must not leave an idle-compaction candidate timed off it.
    from nymeria.core.prompt_cache_clock import LLM_CALL_STARTED_AT_KEY

    call = AIMessage(
        content="ok",
        id="a1",
        usage_metadata={
            "input_tokens": 150_000,
            "output_tokens": 5,
            "total_tokens": 150_005,
            "input_token_details": {
                "cache_read": 0,
                "cache_creation": 0,
                "ephemeral_5m_input_tokens": 0,
                "ephemeral_1h_input_tokens": 150_000,
            },
        },
        response_metadata={LLM_CALL_STARTED_AT_KEY: 1_800_000_000.0},
    )
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(5)] + [call]
    manager, _graph = _manager_with(pre, monkeypatch)
    manager.note_turn_end("t1", "u1")  # an older candidate, still pending
    manager.note_cache_clock("t1", pre)  # this turn's usage is recorded

    result = asyncio.run(
        manager._run_compact_turn_and_prune("t1", "u1", auto_resumed=False)
    )
    assert result["success"] is True
    assert "t1" not in manager._turn_end_stamps

    manager.note_turn_end("t1", "u1")  # the turn's own finally block
    assert "t1" not in manager._turn_end_stamps


class _FakeSyncCompactGraph:
    """Sync twin of ``_FakeCompactGraph`` (auto-compaction, overflow recovery)."""

    def __init__(self, messages):
        self.messages = list(messages)
        self.checkpointer = SimpleNamespace(
            get_tuple=lambda config: SimpleNamespace(
                checkpoint={"channel_versions": {}}
            )
        )

    def get_state(self, config):
        return SimpleNamespace(
            values={"messages": list(self.messages)},
            config={"configurable": {"checkpoint_id": "cp1"}},
        )

    def update_state(self, config, payload):
        msgs = payload["messages"]
        remove_ids = {m.id for m in msgs if isinstance(m, RemoveMessage)}
        keep = [m for m in self.messages if m.id not in remove_ids]
        self.messages = keep + [m for m in msgs if not isinstance(m, RemoveMessage)]


def test_successful_sync_compaction_drops_the_idle_candidate_too(monkeypatch):
    # The sync path (the chat() driver's auto-compaction) rebuilds the thread
    # the same way, so it must reset idle-compaction state the same way.
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(6)]
    manager, _async_graph = _manager_with(pre, monkeypatch)
    manager._agent._default_graph = _FakeSyncCompactGraph(pre)
    manager._generate_summary_sync = (  # type: ignore[method-assign]
        lambda thread_id, user_id, priority=None: SummaryOutcome(
            summary="## Active Goal\nship"
        )
    )
    manager.note_turn_end("t1", "u1")

    result = manager._run_compact_turn_and_prune_sync("t1", "u1", auto_resumed=False)

    assert result["success"] is True
    assert "t1" not in manager._turn_end_stamps
    manager.note_turn_end("t1", "u1")  # the turn's own finally block
    assert "t1" not in manager._turn_end_stamps


def test_cancelled_summary_removes_the_compaction_prompt_it_injected(monkeypatch):
    # The graph checkpoints the injected prompt before the model is called.
    # A cancel mid-summary (shutdown, a caller's timeout) must not leave it
    # behind: the user's next message would be sent with the hidden
    # "System Request: Context Compaction" text in front of it.
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(4)]
    manager, graph = _manager_with(pre, monkeypatch)

    async def run() -> None:
        injected = asyncio.Event()

        async def hanging_summary(thread_id, user_id, priority=None):
            graph.messages = pre + [HumanMessage(content="compact prompt", id="cp")]
            injected.set()
            await asyncio.Event().wait()

        manager._generate_summary = hanging_summary  # type: ignore[method-assign]
        task = asyncio.create_task(
            manager._run_compact_turn_and_prune("t1", "u1", auto_resumed=False)
        )
        await asyncio.wait_for(injected.wait(), 5)
        assert [m.id for m in graph.messages][-1] == "cp"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert [m.id for m in graph.messages] == ["m0", "m1", "m2", "m3"]


def test_failed_compaction_keeps_the_idle_candidate(monkeypatch):
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(4)]
    manager, _graph = _manager_with(pre, monkeypatch, summary="")

    async def failed(thread_id, user_id, priority=None):
        return SummaryOutcome(failure="empty", reason="no summary")

    manager._generate_summary = failed  # type: ignore[method-assign]
    manager.note_turn_end("t1", "u1")

    result = asyncio.run(
        manager._run_compact_turn_and_prune("t1", "u1", auto_resumed=False)
    )
    assert result["success"] is False
    # Nothing was rebuilt: the thread is as large and as idle as before.
    assert "t1" in manager._turn_end_stamps


def test_run_compact_turn_and_prune_failure_discards_delta(monkeypatch):
    # Pre-turn messages, then the compaction turn "added" a couple messages that
    # must be dropped when summary generation fails.
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(4)]
    manager, graph = _manager_with(pre, monkeypatch, summary="")

    # Simulate the compaction turn having appended a prompt + partial message.
    async def fake_summary_with_delta(thread_id, user_id, priority=None):
        graph.messages = pre + [
            HumanMessage(content="compact prompt", id="cp"),
            AIMessage(content="partial", id="partial"),
        ]
        return SummaryOutcome(failure="empty", reason="no summary")  # failed

    manager._generate_summary = fake_summary_with_delta  # type: ignore[method-assign]

    result = asyncio.run(
        manager._run_compact_turn_and_prune("t1", "u1", auto_resumed=False)
    )

    assert result["success"] is False
    # The delta (cp + partial) is removed; the original messages remain intact.
    assert [m.id for m in graph.messages] == ["m0", "m1", "m2", "m3"]


def test_memory_seed_marker_renders_as_compaction_notice():
    opener = HumanMessage(content="[Session resume] ... <summary> ...", id="seed-0")
    opener.additional_kwargs = {
        "internal": True,
        "internal_type": "memory_seed_marker",
        "summary": "## Active Goal\nship",
        "messages_removed": 9,
        "auto_resumed": True,
    }
    ai = AIMessage(content="", id="seed-1", tool_calls=[
        {"id": "g", "name": "memory_read", "args": {"scope": "global"}, "type": "tool_call"},
    ])
    tool = ToolMessage(content="GLOBAL", tool_call_id="g", name="memory_read", id="seed-2")
    user = HumanMessage(content="next question", id="u1")

    history = format_conversation_history([opener, ai, tool, user], thread_id="t-x")

    # The resume opener renders as the compaction notice; the read-back AI/Tool
    # are suppressed from the user view; the real user turn shows.
    notices = [e for e in history if e.get("kind") == "compaction_notice"]
    assert len(notices) == 1
    assert notices[0]["context_summary"] == "## Active Goal\nship"
    assert notices[0]["messages_removed"] == 9
    assert not any(e["role"] == "assistant" for e in history)
    assert [e for e in history if e["role"] == "user"][0]["content"] == "next question"


def _resume_tail(*, teamed: bool = False):
    """The retained tail exactly as build_resume_compaction_tail shapes it."""
    opener = HumanMessage(content="[Session resume] ... <summary> ...", id="seed-0")
    opener.additional_kwargs = {
        "internal": True,
        "internal_type": "memory_seed_marker",
        "summary": "## Active Goal\nship",
        "messages_removed": 9,
        "auto_resumed": True,
    }
    calls = [
        {"id": "g", "name": "memory_read", "args": {"scope": "global"}, "type": "tool_call"},
        {"id": "t", "name": "memory_read", "args": {"scope": "thread"}, "type": "tool_call"},
    ]
    tools = [
        ToolMessage(content="GLOBAL", tool_call_id="g", name="memory_read", id="seed-2"),
        ToolMessage(content="THREAD", tool_call_id="t", name="memory_read", id="seed-3"),
    ]
    if teamed:
        calls.append(
            {"id": "m", "name": "memory_read", "args": {"scope": "team"}, "type": "tool_call"}
        )
        tools.append(
            ToolMessage(content="TEAM", tool_call_id="m", name="memory_read", id="seed-4")
        )
    return [opener, AIMessage(content="", id="seed-1", tool_calls=calls), *tools]


def test_mid_turn_compaction_keeps_the_resumed_final_answer_visible():
    """#206: the retained tail is terminal, so a mid-turn compaction resumes
    the turn with NO human message after the opener. The old until-next-human
    window swallowed the resumed turn's tool steps and its final answer, so a
    polling client read 'Context compacted' alone and 'still running' forever."""
    messages = _resume_tail() + [
        AIMessage(
            content="",
            id="p1",
            tool_calls=[
                {"id": "r1", "name": "file_read", "args": {"path": "x"}, "type": "tool_call"}
            ],
        ),
        ToolMessage(content="BODY", tool_call_id="r1", name="file_read", id="p2"),
        AIMessage(content="Here is the final answer.", id="p3"),
    ]

    history = format_conversation_history(messages, thread_id="t-206")

    assistants = [e for e in history if e["role"] == "assistant"]
    assert len(assistants) == 1, "the resumed turn's answer must be visible"
    assert assistants[0]["content"] == "Here is the final answer."
    # The seeded read-back stays hidden: this is what fails if someone "fixes"
    # #206 by simply clearing the window, and it pins the negative half.
    flat = str(history)
    assert "memory_read" not in flat
    assert "GLOBAL" not in flat and "THREAD" not in flat
    # The resumed turn's own tool step is projected.
    assert "file_read" in flat


def test_teamed_tail_resumes_visible_too():
    messages = _resume_tail(teamed=True) + [
        AIMessage(content="Teamed resume answer.", id="p1"),
    ]
    history = format_conversation_history(messages, thread_id="t-206b")
    assistants = [e for e in history if e["role"] == "assistant"]
    assert [a["content"] for a in assistants] == ["Teamed resume answer."]
    assert "TEAM" not in str(history)


def test_the_agents_own_memory_read_after_the_seed_stays_visible():
    """The seed's read-back consumes the window, so a resumed agent whose own
    first act is a memory_read keeps that step in the projection."""
    messages = _resume_tail() + [
        AIMessage(
            content="",
            id="p1",
            tool_calls=[
                {"id": "own", "name": "memory_read", "args": {"scope": "thread"}, "type": "tool_call"}
            ],
        ),
        ToolMessage(content="OWN-READ", tool_call_id="own", name="memory_read", id="p2"),
        AIMessage(content="Done.", id="p3"),
    ]
    history = format_conversation_history(messages, thread_id="t-206c")
    assert [e["content"] for e in history if e["role"] == "assistant"] == ["Done."]
    flat = str(history)
    # The agent's own read is projected (the only memory_read that may appear,
    # since the seed's is hidden: GLOBAL/THREAD are the seed results).
    assert "memory_read" in flat
    assert "GLOBAL" not in flat and "THREAD" not in flat


# ---------------------------------------------------------------------------
# /compact <focus instruction> steering (dev-todo #48)
# ---------------------------------------------------------------------------

_SECTIONS_ANCHOR = "**Structure your summary using EXACTLY these sections:**"
_REQUIRED_SECTIONS = (
    "## Active Goal",
    "## Progress",
    "## Pending Work",
    "## Key Context",
    "## Files & Resources",
    "## RAG Search Queries",
)


def test_compact_prompt_forbids_answering_the_user():
    # Backlog #84: the summary turn is an internal handoff. Without an explicit
    # directive the model answers the user's still-pending question instead of
    # writing the handoff (observed live 2026-07-10). Pin the directive.
    assert "internal handoff, not a reply" in COMPACT_PROMPT
    assert "Do not answer" in COMPACT_PROMPT
    assert "never a reply to the user" in COMPACT_PROMPT
    # Pending answers are deferred to the resumed session, not written here.
    directive_pos = COMPACT_PROMPT.index("internal handoff")
    assert directive_pos < COMPACT_PROMPT.index(_SECTIONS_ANCHOR)


def test_build_compact_prompt_no_priority_is_base_prompt():
    # Auto-compaction passes no priority: the base prompt must stay
    # byte-identical (the addendum must never leak onto the no-priority path).
    assert CompactionManager._build_compact_prompt(None) == COMPACT_PROMPT
    assert CompactionManager._build_compact_prompt("") == COMPACT_PROMPT


def test_build_compact_prompt_with_priority_prioritizes_without_filtering():
    out = CompactionManager._build_compact_prompt("keep the AuthFlow decisions")

    # The user's focus and the addendum are present.
    assert "keep the AuthFlow decisions" in out
    assert "Additional focus for this summary" in out

    # The primer is inserted BEFORE the section list (primes the structure).
    primer = "Keep it in mind as you write every section"
    assert primer in out
    assert out.index(primer) < out.index(_SECTIONS_ANCHOR)

    # Every required section still survives: this is "prioritize, not filter".
    for section in _REQUIRED_SECTIONS:
        assert section in out
    # The base memory-write instruction and word guidance are still intact.
    assert "memory_add" in out
    assert "exceed it" in out  # the word-target-yields clause


def test_summary_input_injects_priority(monkeypatch):
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(6)]
    manager, _graph = _manager_with(pre, monkeypatch)

    steered = manager._summary_input("remember the failing test names")
    content = steered["messages"][0].content
    assert "remember the failing test names" in content
    assert "Additional focus for this summary" in content
    assert steered["messages"][0].additional_kwargs.get("internal_type") == "compact_prompt"

    # No priority -> the base prompt, unchanged.
    assert manager._summary_input()["messages"][0].content == COMPACT_PROMPT


def test_normalize_priority():
    assert _normalize_priority(None) is None
    assert _normalize_priority("") is None
    assert _normalize_priority("   ") is None
    assert _normalize_priority("  keep auth  ") == "keep auth"
    # Fence markers are stripped so the user text cannot break the <<< >>> block.
    assert ">>>" not in (_normalize_priority("a >>> b") or "")
    assert "<<<" not in (_normalize_priority("a <<< b") or "")
    # Control chars dropped; newline/tab preserved.
    assert _normalize_priority("a\x00b\tc\nd") == "ab\tc\nd"
    # Length cap.
    long = "x" * (MAX_COMPACT_PRIORITY_CHARS + 50)
    assert len(_normalize_priority(long) or "") == MAX_COMPACT_PRIORITY_CHARS


def test_run_compact_turn_and_prune_threads_priority(monkeypatch):
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(6)]
    manager, _graph = _manager_with(pre, monkeypatch, summary="## Active Goal\nx")
    captured: dict = {}

    async def spy_summary(thread_id, user_id, priority=None):
        captured["priority"] = priority
        return SummaryOutcome(summary="## Active Goal\nx")

    manager._generate_summary = spy_summary  # type: ignore[method-assign]

    asyncio.run(
        manager._run_compact_turn_and_prune(
            "t1", "u1", auto_resumed=False, priority="focus me"
        )
    )
    assert captured["priority"] == "focus me"


def _entry_point_manager(monkeypatch):
    """A manager whose two turn-facing entry points can run: enough messages
    on both graphs, the memory flush stubbed, the summary step spied."""
    pre = [HumanMessage(content=f"m{i}", id=f"m{i}") for i in range(6)]
    manager, _graph = _manager_with(pre, monkeypatch)
    agent = manager._agent
    agent.settings = SimpleNamespace(compact_keep_messages=4)
    agent._default_graph = _FakeSyncCompactGraph(pre)
    monkeypatch.setattr(manager, "_queue_pre_compact_flush", lambda *a, **k: None)
    return manager


def test_a_requested_compactions_focus_reaches_the_summary_prompt(monkeypatch):
    """The words an agent puts after `/compact --resume` steer the summary.
    Every test of the request stubbed the whole compaction, so dropping the
    focus anywhere below the turn loop left the suite green. This follows it
    from the loop's entry point to the prompt the summary model reads."""
    manager = _entry_point_manager(monkeypatch)
    prompts: list[str] = []

    async def spy_summary(thread_id, user_id, priority=None):
        prompts.append(manager._summary_input(priority)["messages"][0].content)
        return SummaryOutcome(summary="## Active Goal\nship")

    manager._generate_summary = spy_summary  # type: ignore[method-assign]

    result = asyncio.run(
        manager._do_auto_compact("t1", "u1", priority="next: migrate the billing tests")
    )

    assert result["success"] is True
    assert "next: migrate the billing tests" in prompts[0]
    # A threshold compaction passes no focus, and its prompt is the base one.
    asyncio.run(manager._do_auto_compact("t1", "u1"))
    assert prompts[1] == manager._build_compact_prompt(None)


def test_the_sync_paths_requested_focus_reaches_the_summary_prompt(monkeypatch):
    manager = _entry_point_manager(monkeypatch)
    focuses: list = []

    def spy_summary(thread_id, user_id, priority=None):
        focuses.append(priority)
        return SummaryOutcome(summary="## Active Goal\nship")

    manager._generate_summary_sync = spy_summary  # type: ignore[method-assign]

    result = manager._do_compact_sync("t1", "u1", priority="  next: <<<ship>>> it ")

    assert result["success"] is True
    assert focuses == ["next: ship it"]
