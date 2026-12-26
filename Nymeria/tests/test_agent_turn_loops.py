"""Tests for the shared chat()/astream() turn-loop helpers.

Unit tests drive the helpers directly against duck-typed stub agents (the
helpers reach every collaborator via ``agent.<attr>``, so a SimpleNamespace
suffices). The integration tests at the bottom drive the REAL
``NymeriaAgent.astream`` with the stub-agent pattern from
``test_tool_reload_state.py`` to lock two behaviors at the call-site level:
the holder_kind fix (a first-pass tool reload must not corrupt the turn
source seen by DONE hooks) and the cross-user drain rejection.
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from langchain_core.messages import AIMessage

from nymeria.core.agent import NymeriaAgent
from nymeria.core.agent_turn_loops import (
    build_queued_prompt_messages,
    run_subturn_compact_loop,
    run_subturn_compact_loop_sync,
    run_tool_reload_loop,
    run_tool_reload_loop_sync,
)
from nymeria.core.pending_prompt_queue import (
    InMemoryPendingPromptQueue,
    _SENTINEL_PROMPT_ABSORBED,
    make_pending_prompt,
    notify_batch_absorbed,
    notify_batch_error,
    reset_pending_queue_for_tests,
    set_pending_queue,
)
from nymeria.core.token_tracker import TokenTracker


class _RecMailbox:
    """Duck-typed FanoutMailbox recorder."""

    def __init__(self):
        self.events = []
        self.closed = False

    def put(self, evt):
        self.events.append(evt)

    def close(self):
        self.closed = True


class _FakeSyncGraph:
    def __init__(self, messages=None, on_invoke=None):
        self.messages = messages if messages is not None else []
        self.invocations = []
        self.on_invoke = on_invoke

    def invoke(self, input_state, config=None):
        self.invocations.append((input_state, config))
        if self.on_invoke is not None:
            self.on_invoke()
        return {"messages": self.messages}


class _FakeStreamProcessor:
    def __init__(self, events=None):
        self.events = events if events is not None else [{"type": "response", "content": "ok"}]
        self.drives = []

    async def drive(self, graph_obj, input_state):
        self.drives.append((graph_obj, input_state))
        for evt in self.events:
            yield evt


def _reload_agent(*, sync=True, reload_again=False) -> Any:
    """Stub agent for the reload-loop helpers."""
    agent = SimpleNamespace()
    agent.MAX_TOOL_RELOADS_PER_TURN = 3
    agent._pending_tool_reload = {}
    agent._turn_reload_count = {}
    agent.invalidated = []
    agent.invalidate_thread_config_cache = agent.invalidated.append
    agent._create_tool_reload_resume_message = lambda info: {"resume": info["new_tools"]}

    def _rearm():
        if reload_again:
            agent._pending_tool_reload["t1"] = {"new_tools": ["again"]}

    if sync:
        agent.built_graphs = []

        def _get_graph(user_id, thread_id=None):
            g = _FakeSyncGraph(messages=[f"m{len(agent.built_graphs)}"], on_invoke=_rearm)
            agent.built_graphs.append(g)
            return g

        agent._get_graph_for_user = _get_graph
    else:
        agent.built_graphs = []

        def _get_async_graph(user_id, thread_id=None):
            g = SimpleNamespace(name=f"g{len(agent.built_graphs)}")
            agent.built_graphs.append(g)
            _rearm()
            return g

        agent._get_async_graph_for_user = _get_async_graph
    return agent


# ---------------------------------------------------------------------------
# run_tool_reload_loop_sync
# ---------------------------------------------------------------------------


def test_sync_reload_loop_noop_when_nothing_pending():
    agent = _reload_agent()
    graph = object()
    out_graph, messages = run_tool_reload_loop_sync(
        agent, graph=graph, thread_id="t1", user_id="u1",
        config={}, context_label="tool reload",
    )
    assert out_graph is graph
    assert messages is None
    assert agent._turn_reload_count == {}


def test_sync_reload_loop_single_reload_rebuilds_and_resumes():
    agent = _reload_agent()
    agent._pending_tool_reload["t1"] = {"new_tools": ["hello"]}
    out_graph, messages = run_tool_reload_loop_sync(
        agent, graph=object(), thread_id="t1", user_id="u1",
        config={"c": 1}, context_label="tool reload",
    )
    assert len(agent.built_graphs) == 1
    assert out_graph is agent.built_graphs[0]
    assert messages == ["m0"]
    assert agent._turn_reload_count["t1"] == 1
    assert agent.invalidated == ["t1"]
    # The resume message rides an invoke on the fresh graph with the config.
    state, config = agent.built_graphs[0].invocations[0]
    assert state == {"messages": [{"resume": ["hello"]}]}
    assert config == {"c": 1}


def test_sync_reload_loop_respects_cap():
    agent = _reload_agent(reload_again=True)
    agent._pending_tool_reload["t1"] = {"new_tools": ["first"]}
    out_graph, messages = run_tool_reload_loop_sync(
        agent, graph=object(), thread_id="t1", user_id="u1",
        config={}, context_label="tool reload",
    )
    assert agent._turn_reload_count["t1"] == 3
    assert len(agent.built_graphs) == 3
    # The re-armed 4th request is left pending (the call site pops residuals).
    assert "t1" in agent._pending_tool_reload
    assert out_graph is agent.built_graphs[-1]
    assert messages == ["m2"]


# ---------------------------------------------------------------------------
# run_tool_reload_loop (async)
# ---------------------------------------------------------------------------


def _collect_reload_events(agent, *, pending_batch, abort=False):
    async def _run():
        abort_event = threading.Event()
        if abort:
            abort_event.set()
        sink = []
        sp: Any = _FakeStreamProcessor()
        events = []
        async for evt in run_tool_reload_loop(
            agent,
            stream_processor=sp,
            thread_id="t1",
            user_id="u1",
            abort_event=abort_event,
            pending_batch=pending_batch,
            context_label="tool reload",
            graph_sink=sink,
        ):
            events.append(evt)
        return events, sink, sp

    return asyncio.run(_run())


def test_async_reload_loop_yields_reload_event_then_stream():
    agent = _reload_agent(sync=False)
    agent._pending_tool_reload["t1"] = {
        "new_tools": ["hello"],
        "ttl": "1h",
        "ttl_seconds": 3600,
        "source": "skill_kit",
        "skill_name": "kit",
        "reason": "why",
    }
    events, sink, sp = _collect_reload_events(agent, pending_batch=None)
    assert [e["type"] for e in events] == ["tool_reload", "response"]
    assert events[0]["ttl_seconds"] == 3600
    assert events[0]["source"] == "skill_kit"
    assert events[0]["skill_name"] == "kit"
    assert sink == [agent.built_graphs[0]]
    # Resume drive targeted the fresh graph with the resume message.
    graph_obj, state = sp.drives[0]
    assert graph_obj is agent.built_graphs[0]
    assert state == {"messages": [{"resume": ["hello"]}]}


def test_async_reload_loop_fans_out_to_batch_mailboxes():
    agent = _reload_agent(sync=False)
    agent._pending_tool_reload["t1"] = {"new_tools": ["hello"]}
    mailbox: Any = _RecMailbox()
    prompt = make_pending_prompt(
        message="hi", source="user", source_id=None, source_label="u",
        user_id="u1", is_autonomous=False, fanout_mailbox=mailbox,
    )
    events, sink, sp = _collect_reload_events(agent, pending_batch=[prompt])
    # The mailbox mirrors the reload event AND the resumed stream events.
    assert [e["type"] for e in mailbox.events] == ["tool_reload", "response"]
    assert [e["type"] for e in events] == ["tool_reload", "response"]


def test_async_reload_loop_breaks_on_abort():
    agent = _reload_agent(sync=False)
    agent._pending_tool_reload["t1"] = {"new_tools": ["hello"]}
    events, sink, sp = _collect_reload_events(agent, pending_batch=None, abort=True)
    assert events == []
    assert sink == []
    assert "t1" in agent._pending_tool_reload  # untouched


def test_async_reload_loop_does_not_touch_caller_source_binding():
    """Regression: the first-pass loop used to rebind the caller's `source`."""
    agent = _reload_agent(sync=False)
    agent._pending_tool_reload["t1"] = {"new_tools": ["hello"], "source": "tool_search"}
    source = "ticker"  # caller-scope turn source
    events, _, _ = _collect_reload_events(agent, pending_batch=None)
    assert events[0]["source"] == "tool_search"
    assert source == "ticker"


# ---------------------------------------------------------------------------
# run_subturn_compact_loop_sync / run_subturn_compact_loop
# ---------------------------------------------------------------------------


def _fake_sp() -> Any:
    return _FakeStreamProcessor()


def _compact_agent(*, results, request=None) -> Any:
    agent = SimpleNamespace()
    agent._subturn_compact_requested = {"t1"}
    agent._compactions_this_turn = {}
    seq = list(results)
    # ``request`` is the compaction the turn asked for itself (None for a
    # threshold halt); ``focuses`` records the focus each compaction got.
    agent.request = request
    agent.focuses = []

    def _take(tid):
        taken, agent.request = agent.request, None
        return taken

    agent._take_turn_compact_request = _take

    def _do_sync(tid, uid, *, priority=None):
        agent.focuses.append(priority)
        return seq.pop(0) if seq else None

    agent._compaction = SimpleNamespace(_do_compact_sync=_do_sync)

    async def _do_auto(tid, uid, *, priority=None):
        agent.focuses.append(priority)
        return seq.pop(0) if seq else None

    agent._do_auto_compact = _do_auto
    agent.built_graphs = []

    def _get_async_graph(user_id, thread_id=None):
        g = SimpleNamespace(name=f"g{len(agent.built_graphs)}")
        agent.built_graphs.append(g)
        return g

    agent._get_async_graph_for_user = _get_async_graph
    return agent


def test_sync_subturn_loop_compacts_and_reinvokes():
    agent = _compact_agent(results=[{"success": True}])
    graph = _FakeSyncGraph(messages=["after-compact"])
    messages = run_subturn_compact_loop_sync(
        agent, graph=graph, thread_id="t1", user_id="u1", config={"c": 1}
    )
    assert messages == ["after-compact"]
    assert graph.invocations == [({"messages": []}, {"c": 1})]
    assert agent._compactions_this_turn["t1"] == 1
    assert "t1" not in agent._subturn_compact_requested


def test_sync_subturn_loop_breaks_on_failure_and_discards():
    agent = _compact_agent(results=[{"success": False, "reason": "small"}])
    graph = _FakeSyncGraph()
    messages = run_subturn_compact_loop_sync(
        agent, graph=graph, thread_id="t1", user_id="u1", config={}
    )
    assert messages is None
    assert graph.invocations == []
    assert agent._compactions_this_turn == {}
    assert "t1" not in agent._subturn_compact_requested


def test_async_subturn_loop_yields_events_and_redrives():
    agent = _compact_agent(
        results=[{"success": True, "messages_removed": 4, "summary": "s"}]
    )

    async def _run():
        sink = []
        sp: Any = _FakeStreamProcessor()
        events = []
        async for evt in run_subturn_compact_loop(
            agent,
            stream_processor=sp,
            thread_id="t1",
            user_id="u1",
            abort_event=threading.Event(),
            graph_sink=sink,
        ):
            events.append(evt)
        return events, sink, sp

    events, sink, sp = asyncio.run(_run())
    assert [e["type"] for e in events] == ["compacting", "compacted", "response"]
    assert events[1] == {
        "type": "compacted",
        "messages_removed": 4,
        "auto_resumed": True,
        "summary": "s",
        "subturn": True,
    }
    assert sink == [agent.built_graphs[0]]
    assert sp.drives[0] == (agent.built_graphs[0], {"messages": []})
    assert "t1" not in agent._subturn_compact_requested


def _drive_async_compact_loop(agent):
    async def _run():
        sp: Any = _FakeStreamProcessor()
        events = []
        async for evt in run_subturn_compact_loop(
            agent,
            stream_processor=sp,
            thread_id="t1",
            user_id="u1",
            abort_event=threading.Event(),
            graph_sink=[],
        ):
            events.append(evt)
        return events, sp

    return asyncio.run(_run())


def test_a_requested_compaction_carries_its_focus_and_a_threshold_one_carries_none():
    """The focus the agent wrote steers the summary; a threshold compaction
    is still called with no ``priority`` at all (its prompt is unchanged)."""
    from nymeria.core.agent_compaction import TurnCompactRequest

    asked = _compact_agent(
        results=[{"success": True}],
        request=TurnCompactRequest(resume=True, focus="next: write the tests"),
    )
    threshold = _compact_agent(results=[{"success": True}])

    _drive_async_compact_loop(asked)
    _drive_async_compact_loop(threshold)
    sync_asked = _compact_agent(
        results=[{"success": True}],
        request=TurnCompactRequest(resume=True, focus="next: write the tests"),
    )
    run_subturn_compact_loop_sync(
        sync_asked, graph=_FakeSyncGraph(), thread_id="t1", user_id="u1", config={}
    )

    assert asked.focuses == ["next: write the tests"]
    assert sync_asked.focuses == ["next: write the tests"]
    assert threshold.focuses == [None]
    # Consumed: the same request cannot compact the turn twice.
    assert asked.request is None and sync_asked.request is None
    assert asked._compactions_this_turn == {"t1": 1}


def test_a_requested_compaction_that_declines_continues_the_turn_and_says_so():
    """The turn halted only because it asked to. If the compaction then
    declines, ending there would strand the turn on unprocessed tool
    results, and carrying on silently would leave the agent believing its
    context shrank."""
    from nymeria.core.agent_compaction import TurnCompactRequest

    declined = {"success": False, "declined": True, "reason": "Not enough messages (3, need 4)"}
    agent = _compact_agent(results=[declined], request=TurnCompactRequest(resume=True))
    sync_agent = _compact_agent(results=[declined], request=TurnCompactRequest(resume=True))
    graph = _FakeSyncGraph(messages=["continued"])

    events, sp = _drive_async_compact_loop(agent)
    messages = run_subturn_compact_loop_sync(
        sync_agent, graph=graph, thread_id="t1", user_id="u1", config={}
    )

    for resume_input in (sp.drives[0][1], graph.invocations[0][0]):
        (note,) = resume_input["messages"]
        assert "the compaction you requested did not run" in note.content
        assert "Not enough messages (3, need 4)" in note.content
        assert note.additional_kwargs == {
            "internal": True,
            "internal_type": "compaction_skipped",
        }
    assert messages == ["continued"]
    # No compaction happened: no "compacted" event, nothing counted to the cap.
    assert [e["type"] for e in events] == ["compacting", "response"]
    assert agent._compactions_this_turn == {} and sync_agent._compactions_this_turn == {}


def test_a_declined_threshold_compaction_still_ends_the_loop():
    """Unchanged for the trigger the agent did not ask for: re-driving after
    a failed threshold compaction would cross the threshold again."""
    agent = _compact_agent(results=[{"success": False, "reason": "small"}])

    events, sp = _drive_async_compact_loop(agent)

    assert sp.drives == []
    assert [e["type"] for e in events] == ["compacting"]


def test_async_subturn_loop_skips_when_aborted():
    agent = _compact_agent(results=[{"success": True}])

    async def _run():
        abort_event = threading.Event()
        abort_event.set()
        events = []
        async for evt in run_subturn_compact_loop(
            agent,
            stream_processor=_fake_sp(),
            thread_id="t1",
            user_id="u1",
            abort_event=abort_event,
            graph_sink=[],
        ):
            events.append(evt)
        return events

    assert asyncio.run(_run()) == []
    # Post-loop discard still clears the flag.
    assert "t1" not in agent._subturn_compact_requested


# ---------------------------------------------------------------------------
# Batch primitives
# ---------------------------------------------------------------------------


def _prompt(**overrides):
    kwargs = dict(
        message="do it", source="user", source_id=None, source_label="u",
        user_id="u1", is_autonomous=False, fanout_mailbox=None,
    )
    kwargs.update(overrides)
    return make_pending_prompt(**kwargs)


def test_build_queued_prompt_messages_visibility_flags():
    user_p = _prompt()
    auto_p = _prompt(source="ticker", is_autonomous=True, message="wake")
    msgs = build_queued_prompt_messages([user_p, auto_p])
    assert len(msgs) == 2
    assert msgs[0].content.startswith("[Time: ")
    assert msgs[0].content.endswith("\n\ndo it")
    assert "internal" not in msgs[0].additional_kwargs
    assert msgs[1].additional_kwargs["internal"] is True
    assert msgs[1].additional_kwargs["internal_type"] == "autonomous_wakeup"
    assert msgs[1].content.endswith("\n\nwake")


def test_notify_batch_absorbed_sentinel_close_and_wake():
    mailbox = _RecMailbox()
    with_mb = _prompt(fanout_mailbox=mailbox)
    without_mb = _prompt()
    notify_batch_absorbed([with_mb, without_mb])
    assert mailbox.events == [{"type": _SENTINEL_PROMPT_ABSORBED}]
    assert mailbox.closed is True
    assert with_mb.notify_event.is_set()
    assert without_mb.notify_event.is_set()
    assert with_mb.abandoned is False


def test_notify_batch_error_without_abandoned():
    mailbox = _RecMailbox()
    p = _prompt(fanout_mailbox=mailbox)
    notify_batch_error([p], code="inject_failed", content="boom")
    assert mailbox.events == [
        {"type": "error", "code": "inject_failed", "content": "boom"}
    ]
    assert mailbox.closed is True
    assert p.notify_event.is_set()
    assert p.abandoned is False


def test_notify_batch_error_with_abandoned():
    p = _prompt()
    notify_batch_error(
        [p], code="cross_user_queue_unsupported", content="busy", abandoned=True
    )
    assert p.abandoned is True
    assert p.notify_event.is_set()


# ---------------------------------------------------------------------------
# Integration: real astream() call sites (stub-agent pattern from
# test_tool_reload_state.py)
# ---------------------------------------------------------------------------


class _FakeLockManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.abort_event = threading.Event()

    def get_lock(self, thread_id):
        return self.lock

    def get_lock_info(self, thread_id):
        return None

    def set_lock_info(self, thread_id, holder):
        return None

    def clear_lock_info(self, thread_id):
        return None

    def get_abort_event(self, thread_id):
        return self.abort_event


class _FakeAsyncGraph:
    def __init__(self, events):
        self.events = events
        self.stream_inputs = []
        self.state_updates = []

    async def astream_events(self, input_state, config=None, version=None):
        self.stream_inputs.append((input_state, config, version))
        async for event in self.events():
            yield event

    async def aget_state(self, config):
        return SimpleNamespace(values={"messages": []})

    def get_state(self, config):
        return SimpleNamespace(values={"messages": []})

    async def aupdate_state(self, config, values):
        self.state_updates.append((config, values))


def _stream_agent(thread_id) -> Any:
    agent: Any = object.__new__(NymeriaAgent)
    agent._pending_tool_reload = {}
    agent._turn_reload_count = {}
    agent._subturn_compact_requested = set()
    agent._compactions_this_turn = {}
    agent._compacting_threads = set()
    agent._memory_seeded_threads = {thread_id}
    agent._thread_locks = _FakeLockManager()
    agent.scheduler = SimpleNamespace(cancel=lambda *args, **kwargs: None)
    agent.settings = SimpleNamespace(lock_timeout=1, context_management="none")
    agent._token_tracker = TokenTracker()
    agent._get_time_context = lambda **kwargs: "[time]"
    agent._patch_dangling_tool_calls = lambda *args, **kwargs: 0
    agent.get_pending_summary = lambda thread_id: None
    agent._graph_run_config = lambda thread_id, user_id, **kwargs: {
        "configurable": {"thread_id": thread_id, "user_id": user_id}
    }
    agent._clean_tool_result_for_display = lambda result: result
    agent._tool_result_extra_events = lambda *args, **kwargs: []
    agent._index_conversation_turn = lambda **kwargs: None
    agent.invalidate_thread_config_cache = lambda thread_id: None
    agent._extract_tokens_from_response = lambda messages: (0, 0)
    agent._max_iterations_for_thread = lambda thread_id: 20
    agent._analyze_turn_safety = lambda messages, max_iterations: SimpleNamespace(
        should_stop=False
    )
    agent._get_llm_config_for_thread = lambda thread_id: None
    agent._record_turn_usage = lambda *args, **kwargs: (0, 0, False)
    agent._hook_registry_for_turn = lambda *args, **kwargs: None
    return agent


def test_astream_indexes_after_stream_end_and_lock_release():
    thread_id = "embedding-after-turn"
    agent = _stream_agent(thread_id)
    indexed = []
    loop_thread = threading.get_ident()
    release_index = threading.Event()
    index_finished = threading.Event()

    async def events():
        yield {"event": "on_chat_model_end", "data": {"output": AIMessage(content="final answer")}}

    agent._get_async_graph_for_user = lambda *args, **kwargs: _FakeAsyncGraph(events)
    def index_turn(**kwargs):
        indexed.append((threading.get_ident(), agent._thread_locks.lock.locked(), kwargs))
        try:
            if threading.get_ident() != loop_thread:
                assert release_index.wait(5), "stream waited for indexing"
        finally:
            index_finished.set()

    agent._index_conversation_turn = index_turn
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        async def collect():
            try:
                chunks = [chunk async for chunk in agent.astream(
                    "hello", thread_id=thread_id, user_id="user-a", _is_self_invoke=True,
                )]
                assert chunks == [{"type": "response", "content": "final answer"}]
                assert not agent._thread_locks.lock.locked()
                assert not index_finished.is_set(), "stream must finish before slow indexing"
            finally:
                release_index.set()
            from nymeria.core.embedding_jobs import wait_for_pending_embedding_jobs

            await wait_for_pending_embedding_jobs()

        asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()
    assert len(indexed) == 1
    worker_thread, was_locked, payload = indexed[0]
    assert worker_thread != loop_thread
    assert was_locked is False
    assert payload == {
        "user_id": "user-a", "thread_id": thread_id, "user_message": "hello",
        "ai_response": "final answer", "messages": [],
    }


def test_astream_re_emits_the_thinking_notice_as_a_trailing_chunk():
    # nodes._review_preserved_thinking attaches the notice to the final
    # answer AFTER its tokens streamed; without the trailing chunk, streaming
    # GUIs and bots never show it (only a history reload would).
    thread_id = "thinking-notice"
    agent = _stream_agent(thread_id)
    notice = "_Note: 1 earlier reasoning block could not be reused._"

    async def events():
        yield {"event": "on_chat_model_end", "data": {"output": AIMessage(content="final answer")}}
        yield {
            "event": "on_custom_event",
            "name": "thinking_reasoning_dropped",
            "data": {"model": "claude-opus-5-5", "notice": notice},
        }

    agent._get_async_graph_for_user = lambda *args, **kwargs: _FakeAsyncGraph(events)
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        async def collect():
            return [
                chunk
                async for chunk in agent.astream(
                    "hello", thread_id=thread_id, user_id="user-a", _is_self_invoke=True
                )
            ]

        chunks = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()
    responses = [c["content"] for c in chunks if c.get("type") == "response"]
    assert responses == ["final answer", f"\n\n{notice}"]


@pytest.mark.parametrize("rewound", [True, False])
def test_astream_background_index_preserves_refusal_rewind_gate(rewound):
    from nymeria.core.embedding_jobs import wait_for_pending_embedding_jobs

    thread_id = "embedding-refusal"
    agent = _stream_agent(thread_id)
    indexed = []

    async def events():
        yield {"event": "on_chat_model_end", "data": {"output": AIMessage(content="notice")}}

    agent._get_async_graph_for_user = lambda *args, **kwargs: _FakeAsyncGraph(events)
    agent._maybe_rewind_refused_turn = lambda *args: {"rewound": rewound, "content": "refusal notice"}
    agent._index_conversation_turn = lambda **kwargs: indexed.append(kwargs)
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        async def collect():
            chunks = [chunk async for chunk in agent.astream(
                "prompt", thread_id=thread_id, user_id="user-a", _is_self_invoke=True,
            )]
            await wait_for_pending_embedding_jobs()
            return chunks

        chunks = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()
    if rewound:
        assert indexed == []
        assert any(chunk["type"] == "turn_rewound" for chunk in chunks)
    else:
        assert len(indexed) == 1
        assert indexed[0]["user_message"] == "prompt"
        assert indexed[0]["ai_response"] == "notice"


def test_astream_releases_turn_when_background_submission_fails(monkeypatch, caplog):
    thread_id = "embedding-submit-error"
    agent = _stream_agent(thread_id)

    async def events():
        yield {"event": "on_chat_model_end", "data": {"output": AIMessage(content="answer delivered")}}

    def reject(*args, **kwargs):
        raise RuntimeError("executor unavailable")

    agent._get_async_graph_for_user = lambda *args, **kwargs: _FakeAsyncGraph(events)
    monkeypatch.setattr("nymeria.core.agent.schedule_embedding_job", reject)
    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    try:
        async def collect():
            return [chunk async for chunk in agent.astream(
                "hello", thread_id=thread_id, user_id="user-a", _is_self_invoke=True,
            )]

        assert asyncio.run(collect()) == [{"type": "response", "content": "answer delivered"}]
        assert not agent._thread_locks.lock.locked()
        assert not backend.is_releasing(thread_id)
        assert "Could not schedule turn indexing" in caplog.text
        assert "executor unavailable" in caplog.text
    finally:
        reset_pending_queue_for_tests()


@pytest.mark.parametrize("streaming", [False, True])
def test_turn_rejects_authorization_from_before_thread_deletion(streaming):
    from nymeria.core.thread_lock_manager import begin_thread_deletion, end_thread_deletion, get_thread_epoch

    thread_id = "deleted-admission"
    epoch = get_thread_epoch(thread_id)
    begin_thread_deletion(thread_id)
    end_thread_deletion(thread_id)
    agent = _stream_agent(thread_id)
    agent._chat_turn_local = threading.local()
    if streaming:
        async def collect():
            return [chunk async for chunk in agent.astream("stale prompt", thread_id=thread_id, _thread_epoch=epoch)]

        chunks = asyncio.run(collect())
        assert [chunk["type"] for chunk in chunks] == ["error"]
        assert chunks[0]["code"] == "thread_deleted"
        assert "Retry in a new thread" in chunks[0]["content"]
    else:
        assert "Retry in a new thread" in agent.chat("stale prompt", thread_id=thread_id, _thread_epoch=epoch)
    assert not agent._thread_locks.lock.locked()


def test_sync_stale_after_lock_rejection_does_not_fire_done_hooks(monkeypatch):
    thread_id = "sync-deleted-while-admitting"
    agent = _stream_agent(thread_id)
    agent._chat_turn_local = threading.local()
    effects = []
    agent._fire_done_observe_sync = lambda **kwargs: effects.append("done hook")
    agent._compaction = SimpleNamespace(note_turn_end=lambda *args: effects.append("turn end"))
    # Deletion wins between the entry check and lock acquisition. Keep this
    # test independent of sleeps or OS scheduling: the facade is the boundary.
    checks = iter([True, False])
    monkeypatch.setattr("nymeria.core.agent.thread_epoch_is_current", lambda *args: next(checks))
    result = agent.chat("stale prompt", thread_id=thread_id, _is_self_invoke=True)
    assert "Retry in a new thread" in result
    assert effects == []
    assert not agent._thread_locks.lock.locked()


def test_waiting_turn_rechecks_deletion_epoch_after_lock_acquisition():
    from nymeria.core.thread_lock_manager import begin_thread_deletion, end_thread_deletion

    thread_id = "deleted-while-waiting"
    agent = _stream_agent(thread_id)
    effects = []
    agent._fire_done_observe_sync = lambda **kwargs: effects.append("done hook")
    agent._compaction = SimpleNamespace(note_turn_end=lambda *args: effects.append("turn end"))
    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    agent._thread_locks.lock.acquire()
    backend.begin_release(thread_id)
    try:
        async def exercise():
            stream = agent.astream("waiting prompt", thread_id=thread_id, _is_self_invoke=True)
            assert (await anext(stream))["type"] == "queued"
            begin_thread_deletion(thread_id)
            end_thread_deletion(thread_id)
            agent._thread_locks.lock.release()
            backend.end_release(thread_id)
            chunks = [chunk async for chunk in stream]
            assert [chunk["type"] for chunk in chunks] == ["error"]
            assert chunks[0]["code"] == "thread_deleted"
            assert not agent._thread_locks.lock.locked()
            assert backend.size(thread_id) == 0
            assert effects == []

            async def events():
                yield {"event": "on_chat_model_end", "data": {"output": AIMessage(content="new turn")}}

            agent._get_async_graph_for_user = lambda *args, **kwargs: _FakeAsyncGraph(events)
            new_chunks = [chunk async for chunk in agent.astream(
                "fresh prompt", thread_id=thread_id, _is_self_invoke=True,
            )]
            assert new_chunks == [{"type": "response", "content": "new turn"}]
            from nymeria.core.embedding_jobs import wait_for_pending_embedding_jobs

            await wait_for_pending_embedding_jobs()

        asyncio.run(exercise())
    finally:
        if agent._thread_locks.lock.locked():
            agent._thread_locks.lock.release()
        reset_pending_queue_for_tests()


def test_astream_reload_preserves_holder_kind_for_done_hooks():
    """Regression for the `source` shadow: after a first-pass tool reload the
    DONE observe/continuation hooks must still see the real turn source, not
    the reload's source."""
    thread_id = "turn-loops-holder-kind"
    agent = _stream_agent(thread_id)

    recorded = {}

    async def _record_done(**kwargs):
        recorded.update(kwargs)

    continuation_kinds = []

    async def _no_continuation(**kwargs):
        continuation_kinds.append(kwargs.get("holder_kind"))
        return None

    agent._fire_done_observe = _record_done
    agent._maybe_done_continuation = _no_continuation

    async def initial_events():
        yield {
            "event": "on_chat_model_end",
            "data": {"output": AIMessage(content="first")},
        }
        agent._pending_tool_reload[thread_id] = {
            "new_tools": ["hello_test"],
            "ttl": "2h",
            "ttl_seconds": 7200,
            "source": "skill_kit",
            "skill_name": "hello-kit",
        }

    async def reload_events():
        yield {
            "event": "on_chat_model_end",
            "data": {"output": AIMessage(content="done")},
        }

    graphs = [_FakeAsyncGraph(initial_events), _FakeAsyncGraph(reload_events)]
    agent._get_async_graph_for_user = lambda *args, **kwargs: graphs.pop(0)

    set_pending_queue(InMemoryPendingPromptQueue())
    try:

        async def collect():
            events = []
            async for event in agent.astream(
                "hi", thread_id=thread_id, user_id="user-a", _is_self_invoke=True
            ):
                events.append(event)
            return events

        events = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    assert [e["type"] for e in events] == ["response", "tool_reload", "response"]
    assert events[1]["source"] == "skill_kit"
    # _is_self_invoke=True resolves the turn source to "ticker"; before the
    # fix these read "skill_kit" (the reload source).
    assert recorded["holder_kind"] == "ticker"
    assert continuation_kinds == ["ticker"]
    assert recorded["completed_normally"] is True


def test_astream_drain_rejects_cross_user_prompts_and_absorbs_own():
    thread_id = "turn-loops-cross-user"
    agent = _stream_agent(thread_id)

    async def _no_continuation(**kwargs):
        return None

    async def _record_done(**kwargs):
        return None

    agent._maybe_done_continuation = _no_continuation
    agent._fire_done_observe = _record_done

    async def model_events():
        yield {
            "event": "on_chat_model_end",
            "data": {"output": AIMessage(content="answer")},
        }

    graph = _FakeAsyncGraph(model_events)
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph

    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)

    cross_mailbox: Any = _RecMailbox()
    own_mailbox: Any = _RecMailbox()
    cross_prompt = _prompt(
        user_id="user-b", message="mine too", fanout_mailbox=cross_mailbox
    )
    own_prompt = _prompt(
        user_id="user-a", message="follow up", fanout_mailbox=own_mailbox
    )
    backend.enqueue(thread_id, cross_prompt)
    backend.enqueue(thread_id, own_prompt)

    try:

        async def collect():
            events = []
            async for event in agent.astream(
                "hi", thread_id=thread_id, user_id="user-a", _is_self_invoke=True
            ):
                events.append(event)
            return events

        events = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    # Cross-user prompt: error + close + abandoned + woken, never injected.
    assert cross_mailbox.events == [
        {
            "type": "error",
            "code": "cross_user_queue_unsupported",
            "content": (
                "This thread is busy with another user's turn. "
                "Retry once the current turn finishes."
            ),
        }
    ]
    assert cross_mailbox.closed is True
    assert cross_prompt.abandoned is True
    assert cross_prompt.notify_event.is_set()

    # Same-user prompt: injected, mirrored stream, absorbed sentinel.
    own_types = [e["type"] for e in own_mailbox.events]
    assert own_types[0] == "prompt_injected"
    # The inject event carries the raw prompt texts (index-parallel with
    # sources) so ANY same-thread client (cross-client queuer, live-attach
    # viewer) can render the injected user bubbles without a local copy.
    inject_evt = own_mailbox.events[0]
    assert inject_evt["sources"] == ["user"]
    assert [p["text"] for p in inject_evt["prompts"]] == ["follow up"]
    assert inject_evt["prompts"][0]["user_id"] == "user-a"
    assert own_types[-1] == _SENTINEL_PROMPT_ABSORBED
    assert "response" in own_types
    assert own_mailbox.closed is True
    assert own_prompt.abandoned is False
    assert own_prompt.notify_event.is_set()

    # The injected HumanMessage batch contains only the same-user prompt.
    assert len(graph.state_updates) == 1
    _, values = graph.state_updates[0]
    injected = values["messages"]
    assert len(injected) == 1
    assert injected[0].content.endswith("follow up")

    # The holder's own stream saw the inject + halt bookkeeping events.
    holder_types = [e["type"] for e in events]
    assert "prompt_injected" in holder_types
    assert holder_types.count("response") == 2  # first pass + re-drive


# ---------------------------------------------------------------------------
# Integration: /continue of a graceful iteration-cap halt (backlog #27) and the
# drain loop's patch-before-inject guard, driven through the REAL astream.
# ---------------------------------------------------------------------------


def _graceful_halt_tail(count: int) -> list:
    from langchain_core.messages import HumanMessage, ToolMessage

    messages: list = [HumanMessage(content="go")]
    for index in range(count):
        call_id = f"call-{index}"
        messages.append(
            AIMessage(
                content="",
                tool_calls=[{"id": call_id, "name": "lookup", "args": {"i": index}}],
            )
        )
        messages.append(ToolMessage(content=f"result {index}", tool_call_id=call_id))
    return messages


class _StatefulAsyncGraph(_FakeAsyncGraph):
    """_FakeAsyncGraph whose checkpoint state is settable per test."""

    def __init__(self, events, messages):
        super().__init__(events)
        self.messages = messages

    async def aget_state(self, config):
        return SimpleNamespace(values={"messages": self.messages})

    def get_state(self, config):
        return SimpleNamespace(values={"messages": self.messages})


def _resume_agent(thread_id: str) -> Any:
    agent = _stream_agent(thread_id)
    # The real astream passes tool_call_offset; the plain _stream_agent stub
    # predates the kwarg.
    agent._analyze_turn_safety = (
        lambda messages, max_iterations, **kwargs: SimpleNamespace(should_stop=False)
    )

    async def _no_continuation(**kwargs):
        return None

    async def _record_done(**kwargs):
        return None

    agent._maybe_done_continuation = _no_continuation
    agent._fire_done_observe = _record_done
    return agent


def test_astream_resume_invalid_tail_yields_error():
    thread_id = "turn-loops-resume-invalid"
    agent = _resume_agent(thread_id)
    agent._max_iterations_for_thread = lambda thread_id: 5

    async def model_events():
        yield {
            "event": "on_chat_model_end",
            "data": {"output": AIMessage(content="should never run")},
        }

    # A clean, completed tail: nothing to resume.
    graph = _StatefulAsyncGraph(model_events, _graceful_halt_tail(2))
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph

    async def collect():
        events = []
        async for event in agent.astream(
            "", thread_id=thread_id, user_id="user-a", _resume_halted_turn=True
        ):
            events.append(event)
        return events

    events = asyncio.run(collect())

    assert [e["type"] for e in events] == ["error"]
    assert events[0]["code"] == "resume_invalid"
    # The graph was never driven.
    assert graph.stream_inputs == []


def test_astream_resume_redrives_with_anchored_window():
    thread_id = "turn-loops-resume-ok"
    agent = _resume_agent(thread_id)
    agent._max_iterations_for_thread = lambda thread_id: 5

    async def model_events():
        yield {
            "event": "on_chat_model_end",
            "data": {"output": AIMessage(content="continued")},
        }

    # A graceful cap halt: 6 executed exchanges (> 5), ToolMessage-terminal.
    graph = _StatefulAsyncGraph(model_events, _graceful_halt_tail(6))
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph

    async def collect():
        events = []
        async for event in agent.astream(
            "", thread_id=thread_id, user_id="user-a", _resume_halted_turn=True
        ):
            events.append(event)
        return events

    events = asyncio.run(collect())
    types = [e["type"] for e in events]

    # The resume announces itself, then streams the continuation.
    assert types[0] == "turn_resumed"
    assert events[0]["tool_call_offset"] == 6
    assert "response" in types

    # The re-drive is the compaction shape: empty input, nothing injected
    # into history, and the safety window anchored via the config stamp.
    (input_state, config, _version) = graph.stream_inputs[0]
    assert input_state == {"messages": []}
    assert config["configurable"]["turn_safety_tool_call_offset"] == 6
    assert graph.state_updates == []


def test_astream_resume_second_halt_emits_resumable_iteration_limit():
    """End-to-end pin: a resumed turn whose continuation crosses the cap
    AGAIN runs the REAL post-drive analyzer (no stub) and emits an
    iteration_limit event with resumable=True and the window-anchored count
    (the pre-resume calls must not re-fire or inflate the report)."""
    thread_id = "turn-loops-resume-second-halt"
    agent = _resume_agent(thread_id)
    # Drop the helper's analyzer stub so the class facade (the real
    # analyzer + resumable predicate + event builder) runs.
    del agent._analyze_turn_safety
    agent._max_iterations_for_thread = lambda thread_id: 5

    # A graceful cap halt to resume from: 6 executed exchanges (> 5).
    tail = _graceful_halt_tail(6)

    async def model_events():
        # The continuation executes 6 more tool batches before halting
        # gracefully again: grow the checkpoint tail in place so the
        # post-drive aget_state sees the re-crossed window (12 total).
        tail.extend(_graceful_halt_tail(6)[1:])
        yield {
            "event": "on_chat_model_end",
            "data": {"output": AIMessage(content="continued")},
        }

    graph = _StatefulAsyncGraph(model_events, tail)
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph

    async def collect():
        events = []
        async for event in agent.astream(
            "", thread_id=thread_id, user_id="user-a", _resume_halted_turn=True
        ):
            events.append(event)
        return events

    events = asyncio.run(collect())

    assert events[0]["type"] == "turn_resumed"
    assert events[0]["tool_call_offset"] == 6

    limits = [e for e in events if e["type"] == "iteration_limit"]
    assert len(limits) == 1
    limit = limits[0]
    assert limit["reason"] == "max_iterations"
    assert limit["scope"] == "main_agent"
    # Window-anchored: 12 executed calls minus the resume offset of 6.
    assert limit["tool_call_count"] == 6
    assert limit["max_iterations"] == 5
    assert limit["resumable"] is True
    # The hint names the re-drive, /continue (/resume opens another thread).
    assert "Send /continue" in limit["content"]
    assert "/resume" not in limit["content"]


def test_astream_drain_patches_dangling_before_inject():
    from nymeria.core.agent_callable_lifecycle import DANGLING_MARKER_REPEATED

    thread_id = "turn-loops-drain-patch"
    agent = _resume_agent(thread_id)

    order: list[Any] = []

    def _record_patch(graph, config, marker=None):
        order.append(("patch", marker))
        return 0

    agent._patch_dangling_tool_calls = _record_patch

    async def model_events():
        yield {
            "event": "on_chat_model_end",
            "data": {"output": AIMessage(content="answer")},
        }

    class _OrderedGraph(_FakeAsyncGraph):
        async def aupdate_state(self, config, values):
            order.append(("inject",))
            await super().aupdate_state(config, values)

    graph = _OrderedGraph(model_events)
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph

    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    backend.enqueue(thread_id, _prompt(user_id="user-a", message="follow up"))

    try:

        async def collect():
            events = []
            async for event in agent.astream(
                "hi", thread_id=thread_id, user_id="user-a"
            ):
                events.append(event)
            return events

        asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    # The drain loop patches a (potentially dangling) tail with the
    # repeated-halt marker BEFORE injecting the queued HumanMessage, so a
    # repeated-tool halt plus a queued prompt can never hand the provider a
    # tool_use without its tool_result.
    inject_at = order.index(("inject",))
    assert ("patch", DANGLING_MARKER_REPEATED) in order[:inject_at]


def test_astream_hook_seams_get_the_label_the_agent_was_shown():
    """One turn, one trigger label: injected header, PROMPT_SUBMIT ctx, run config.

    A poll-based trigger fire reaches astream as ``source="trigger"`` with no
    ``_trigger_override``. The header used to read "Scheduled TODO" (the
    is_autonomous binary) while both hook seams were handed a bare ``None``,
    so nothing downstream could tell a trigger fire from a TODO wake-up.
    """
    thread_id = "turn-loops-trigger-label"
    agent = _resume_agent(thread_id)

    # The real (pure-leaf) header builder, not the "[time]" stub, so the
    # assertion reads what the model was actually handed.
    agent._get_time_context = NymeriaAgent._get_time_context.__get__(agent)

    run_configs: list[dict] = []

    def _record_run_config(thread_id, user_id, **kwargs):
        run_configs.append(kwargs)
        return {"configurable": {"thread_id": thread_id, "user_id": user_id}}

    agent._graph_run_config = _record_run_config

    submit_labels: list[Any] = []
    submit_clients: list[Any] = []
    real_submit_ctx = NymeriaAgent._prompt_submit_context.__get__(agent)

    def _record_submit_ctx(**kwargs):
        ctx = real_submit_ctx(**kwargs)
        submit_labels.append(ctx.trigger_label)
        submit_clients.append(ctx.client)
        return ctx

    agent._prompt_submit_context = _record_submit_ctx

    async def model_events():
        yield {
            "event": "on_chat_model_end",
            "data": {"output": AIMessage(content="answer")},
        }

    graph = _FakeAsyncGraph(model_events)
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph

    set_pending_queue(InMemoryPendingPromptQueue())
    try:

        async def collect():
            async for _event in agent.astream(
                "new mail arrived",
                thread_id=thread_id,
                user_id="user-a",
                _is_self_invoke=True,
                source="trigger",
                source_id="trg-1",
                source_label="Email Watcher",
            ):
                pass

        asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    sent = graph.stream_inputs[0][0]["messages"][0].content
    trigger_line = next(
        line for line in sent.splitlines() if line.startswith("[Trigger:")
    )
    assert trigger_line == "[Trigger: Event Trigger | Client: N/A (Internal)]"

    assert submit_labels == ["Event Trigger"]
    assert submit_clients == ["internal"]
    stamped = [c for c in run_configs if "hook_trigger_label" in c]
    assert [c["hook_trigger_label"] for c in stamped] == ["Event Trigger"]
    assert [c["hook_holder_kind"] for c in stamped] == ["trigger"]
    assert [c["hook_client"] for c in stamped] == ["internal"]


@pytest.mark.parametrize("fail_checkpoint", [False, True])
def test_queued_batch_enters_one_continuation_with_distinct_source_markings(fail_checkpoint):
    from nymeria.core.agent_history import CONTEXT_PREFIX_PATTERN
    from nymeria.vendor.react_agent.nodes import route_after_tools

    thread_id = 'batch-request-markings'
    agent = _stream_agent(thread_id)
    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    first = _prompt(message='first separate request', user_id='user-a', source_label='Manning')
    second = _prompt(message='second separate request', user_id='user-a', source='callable',
                     source_label='Research Agent', is_autonomous=True)
    backend.enqueue(thread_id, first)
    backend.enqueue(thread_id, second)

    async def no_continuation(**kwargs):
        return None

    agent._maybe_done_continuation = no_continuation
    agent._fire_done_observe = no_continuation

    async def model_events():
        if len(graph.stream_inputs) == 1:
            assert route_after_tools({'messages': [AIMessage(content='tool round finished')]},
                                     {'configurable': {'thread_id': thread_id}}) == 'end'
            yield {'event': 'on_chat_model_end', 'data': {'output': AIMessage(content='initial')}}
        else:
            yield {'event': 'on_chat_model_end', 'data': {'output': AIMessage(content='both requests received')}}

    graph = _FakeAsyncGraph(model_events)
    if fail_checkpoint:
        async def fail_update(*args, **kwargs):
            raise RuntimeError("checkpoint unavailable")
        graph.aupdate_state = fail_update
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph
    try:
        async def collect():
            result = [e async for e in agent.astream('start', thread_id=thread_id, user_id='user-a', _is_self_invoke=True)]
            from nymeria.core.embedding_jobs import wait_for_pending_embedding_jobs
            await wait_for_pending_embedding_jobs()
            return result
        events = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()
    if fail_checkpoint:
        assert not any(e['type'] == 'prompt_injected' for e in events)
        assert len(graph.stream_inputs) == 1
        assert first.error_code == second.error_code == 'inject_failed'
        assert first.notify_event.is_set() and second.notify_event.is_set()
        return
    injected = next(e for e in events if e['type'] == 'prompt_injected')
    assert injected['prompt_ids'] == [first.prompt_id, second.prompt_id]
    assert [p['message_id'] for p in injected['prompts']] == [
        msg.id for msg in graph.state_updates[0][1]['messages']]
    assert all(p['message_id'] for p in injected['prompts'])
    assert [p['model_content'] for p in injected['prompts']] == [
        msg.content for msg in graph.state_updates[0][1]['messages']]
    assert len(graph.stream_inputs) == 2
    assert graph.stream_inputs[1][0] == {'messages': []}
    assert len(graph.state_updates) == 1
    messages = graph.state_updates[0][1]['messages']
    assert len(messages) == 2
    assert 'queued request 1/2 | source: Manning' in messages[0].content
    assert 'queued request 2/2 | source: Research Agent' in messages[1].content
    assert CONTEXT_PREFIX_PATTERN.sub('', messages[0].content) == 'first separate request'
    assert CONTEXT_PREFIX_PATTERN.sub('', messages[1].content) == 'second separate request'
    assert not messages[0].additional_kwargs.get('internal')
    assert messages[1].additional_kwargs['internal'] is True
    assert [e['count'] for e in events if e['type'] == 'prompt_injected'] == [2]
    assert first.notify_event.is_set() and second.notify_event.is_set()


@pytest.mark.parametrize('source', ['user', 'ticker'])
def test_astream_queuer_receives_id_and_withdrawn_instead_of_absorbed(source):
    thread_id = 'withdraw-real-queuer'
    agent = _stream_agent(thread_id)
    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    lock = agent._thread_locks.lock
    lock.acquire()
    try:
        async def exercise():
            stream = agent.astream('withdraw before next round', thread_id=thread_id,
                user_id='alice', source=source, _is_self_invoke=source != 'user')
            try:
                assert (await anext(stream))['type'] == 'queued'
                receipt = await anext(stream)
                assert receipt['type'] == 'prompt_queued'
                assert receipt['queue_thread_id'] == thread_id
                assert backend.withdraw(thread_id, receipt['prompt_id'])
                events = [event async for event in stream]
                assert events == [{'type': 'error', 'code': 'withdrawn', 'content': 'Queued prompt withdrawn.'}]
                assert backend.drain(thread_id) == []
                assert lock.locked()
                assert not agent._thread_locks.abort_event.is_set()
            finally:
                await stream.aclose()
        asyncio.run(exercise())
    finally:
        lock.release()
        reset_pending_queue_for_tests()


def test_sync_chat_queuer_reports_withdrawal_without_reading_an_unrelated_answer():
    thread_id = 'sync-withdrawal'
    agent = _stream_agent(thread_id)
    agent._chat_turn_local = threading.local()
    agent._get_graph_for_user = lambda *args, **kwargs: pytest.fail('withdrawn request read a response')
    backend = InMemoryPendingPromptQueue()
    enqueue = backend.enqueue
    def enqueue_then_withdraw(thread, prompt):
        position = enqueue(thread, prompt)
        assert backend.withdraw(thread, prompt.prompt_id)
        return position
    backend.enqueue = enqueue_then_withdraw
    set_pending_queue(backend)
    agent._thread_locks.lock.acquire()
    try:
        assert agent.chat('withdraw me', thread_id=thread_id, user_id='user-a') == 'Queued prompt withdrawn.'
        assert backend.drain(thread_id) == []
    finally:
        agent._thread_locks.lock.release()
        reset_pending_queue_for_tests()


# ---------------------------------------------------------------------------
# A sub-turn compaction halt can be raised by ANY drive, the queued-prompt
# re-drives included. Unserviced, it ends the turn on tool results the model
# never saw (2026-11-23: a callable thread went quiet mid-task and its caller
# waited on it for nothing).
# ---------------------------------------------------------------------------


class _ScriptedAsyncGraph(_FakeAsyncGraph):
    """One scripted run per drive; a callable in a script is a mid-stream side
    effect (here: what ``route_after_tools`` does when it halts the graph)."""

    def __init__(self, *runs):
        self.runs = [list(run) for run in runs]
        self.stream_inputs = []
        self.state_updates = []

    async def astream_events(self, input_state, config=None, version=None):
        self.stream_inputs.append((input_state, config, version))
        for event in self.runs.pop(0):
            if callable(event):
                event()
                continue
            yield event


def _answer(text: str) -> dict:
    return {"event": "on_chat_model_end", "data": {"output": AIMessage(content=text)}}


def test_async_subturn_loop_mirrors_its_events_to_the_queuers():
    agent = _compact_agent(results=[{"success": True, "messages_removed": 2, "summary": "s"}])
    mailbox: Any = _RecMailbox()
    queued = _prompt(fanout_mailbox=mailbox)

    async def _run():
        events = []
        async for evt in run_subturn_compact_loop(
            agent,
            stream_processor=_fake_sp(),
            thread_id="t1",
            user_id="u1",
            abort_event=threading.Event(),
            graph_sink=[],
            pending_batch=[queued],
        ):
            events.append(evt)
        return events

    events = asyncio.run(_run())
    assert [e["type"] for e in events] == ["compacting", "compacted", "response"]
    # The queuer watching its own prompt being answered sees the same stream.
    assert mailbox.events == events


def test_astream_services_a_compaction_halt_raised_by_a_queued_prompt_redrive():
    thread_id = "turn-loops-drain-compact"
    agent = _resume_agent(thread_id)
    compacted_threads = []

    async def _compact(tid, uid):
        compacted_threads.append(tid)
        return {"success": True, "messages_removed": 7, "summary": "so far"}

    agent._do_auto_compact = _compact

    def _halt_for_compaction():
        agent._subturn_compact_requested.add(thread_id)

    first = _ScriptedAsyncGraph(
        [_answer("first pass")],
        # The re-drive for the queued prompt crosses the trigger mid-task.
        [_answer("working on the follow up"), _halt_for_compaction],
    )
    resumed = _ScriptedAsyncGraph([_answer("finished after compaction")])
    graphs = [first, resumed]
    agent._get_async_graph_for_user = lambda *args, **kwargs: graphs.pop(0)

    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    mailbox: Any = _RecMailbox()
    backend.enqueue(
        thread_id, _prompt(user_id="user-a", message="follow up", fanout_mailbox=mailbox)
    )
    try:

        async def collect():
            return [
                event
                async for event in agent.astream("hi", thread_id=thread_id, user_id="user-a")
            ]

        events = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    # The halt was serviced: compacted once, then the model got its pending call.
    assert compacted_threads == [thread_id]
    assert len(resumed.stream_inputs) == 1
    assert resumed.stream_inputs[0][0] == {"messages": []}
    assert [e["content"] for e in events if e["type"] == "response"] == [
        "first pass",
        "working on the follow up",
        "finished after compaction",
    ]
    types = [e["type"] for e in events]
    assert types.index("compacting") < types.index("compacted")
    compacted = next(e for e in events if e["type"] == "compacted")
    assert compacted["subturn"] is True and compacted["messages_removed"] == 7
    # The queuer's own stream carries the compaction and the continuation,
    # and only then the absorbed sentinel.
    queuer_types = [e["type"] for e in mailbox.events]
    assert queuer_types == [
        "prompt_injected",
        "response",
        "compacting",
        "compacted",
        "response",
        _SENTINEL_PROMPT_ABSORBED,
    ]
    assert mailbox.events[4]["content"] == "finished after compaction"


def test_warn_if_turn_stranded_fires_only_on_an_unstopped_tool_tail(caplog):
    from langchain_core.messages import HumanMessage, ToolMessage

    from nymeria.core.agent_turn_loops import warn_if_turn_stranded

    tool_tail = _graceful_halt_tail(1)
    answered = tool_tail + [AIMessage(content="done")]
    with caplog.at_level("WARNING", logger="nymeria.core.agent_turn_loops"):
        assert warn_if_turn_stranded(tool_tail, thread_id="t9", aborted=False, path="ASTREAM")
        assert "t9" in caplog.text and "never saw" in caplog.text
        caplog.clear()
        # A stopped turn legitimately ends on (patched-in) tool results.
        assert not warn_if_turn_stranded(tool_tail, thread_id="t9", aborted=True, path="ASTREAM")
        assert not warn_if_turn_stranded(answered, thread_id="t9", aborted=False, path="ASTREAM")
        assert not warn_if_turn_stranded([], thread_id="t9", aborted=False, path="ASTREAM")
        assert not warn_if_turn_stranded(
            [HumanMessage(content="hi")], thread_id="t9", aborted=False, path="ASTREAM"
        )
        assert caplog.text == ""
    assert isinstance(tool_tail[-1], ToolMessage)


def test_astream_logs_a_turn_that_ends_on_unprocessed_tool_results(caplog):
    thread_id = "turn-loops-stranded"
    agent = _resume_agent(thread_id)

    async def model_events():
        yield _answer("calling a tool")

    # The checkpoint ends on tool results: some halt was never re-driven.
    graph = _StatefulAsyncGraph(model_events, _graceful_halt_tail(2))
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph
    set_pending_queue(InMemoryPendingPromptQueue())
    try:

        async def collect():
            return [e async for e in agent.astream("hi", thread_id=thread_id, user_id="user-a")]

        with caplog.at_level("WARNING", logger="nymeria.core.agent_turn_loops"):
            asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()
    assert f"Thread {thread_id}: turn ended with tool results the model never saw" in caplog.text


class _ScriptedSyncGraph:
    """Sync twin of _ScriptedAsyncGraph: one ``(messages, side_effect)`` per invoke."""

    def __init__(self, *runs):
        self.runs = list(runs)
        self.invocations = []
        self.state_updates = []

    def invoke(self, input_state, config=None):
        self.invocations.append(input_state)
        messages, side_effect = self.runs.pop(0)
        if side_effect is not None:
            side_effect()
        return {"messages": messages}

    def update_state(self, config, values):
        self.state_updates.append(values)

    def get_state(self, config):
        return SimpleNamespace(values={"messages": []})


def test_chat_services_a_compaction_halt_raised_by_a_queued_prompt_reinvoke():
    thread_id = "turn-loops-sync-drain-compact"
    agent = _resume_agent(thread_id)
    agent._chat_turn_local = threading.local()
    agent._count_current_turn_tool_calls = lambda messages: 0
    agent._maybe_done_continuation_sync = lambda **kwargs: None
    agent._fire_done_observe_sync = lambda **kwargs: None
    agent._unreplied_request_reminder = lambda thread_id, user_id: None
    compacted_threads = []
    clock_refreshes = []

    def _compact(tid, uid):
        compacted_threads.append(tid)
        return {"success": True}

    agent._compaction = SimpleNamespace(
        _do_compact_sync=_compact,
        check_and_compact_sync=lambda *args, **kwargs: None,
        note_turn_end=lambda *args, **kwargs: None,
        refresh_cache_clock=lambda tid, msgs: clock_refreshes.append(
            (tid, [m.content for m in msgs])
        ),
    )

    def _halt_for_compaction():
        agent._subturn_compact_requested.add(thread_id)

    graph = _ScriptedSyncGraph(
        ([AIMessage(content="first pass")], None),
        # The re-invoke for the queued prompt crosses the trigger mid-task.
        (_graceful_halt_tail(1), _halt_for_compaction),
        ([AIMessage(content="finished after compaction")], None),
    )
    agent._get_graph_for_user = lambda *args, **kwargs: graph
    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    backend.enqueue(thread_id, _prompt(user_id="user-a", message="follow up"))
    try:
        answer = agent.chat("hi", thread_id=thread_id, user_id="user-a")
    finally:
        reset_pending_queue_for_tests()

    assert compacted_threads == [thread_id]
    assert graph.invocations[-1] == {"messages": []}
    assert len(graph.invocations) == 3
    assert answer == "finished after compaction"
    # The usage record ran after the FIRST drive; the model was called twice
    # more. The idle-compaction cache window is re-read once, from the
    # message list the last drive returned.
    assert clock_refreshes == [(thread_id, ["finished after compaction"])]


def test_chat_services_a_compaction_halt_raised_by_the_turn_end_reminder_reinvoke():
    """The incident's exact shape, on the sync path: the callee is re-driven by
    the turn-end ``[Unreplied request]`` reminder, and THAT drive crosses the
    compaction trigger."""
    thread_id = "turn-loops-sync-reminder-compact"
    agent = _resume_agent(thread_id)
    agent._chat_turn_local = threading.local()
    agent._count_current_turn_tool_calls = lambda messages: 0
    agent._maybe_done_continuation_sync = lambda **kwargs: None
    agent._fire_done_observe_sync = lambda **kwargs: None
    reminders = [
        _prompt(user_id="user-a", message="[Unreplied request] ...", source="request_reminder", is_autonomous=True)
    ]
    agent._unreplied_request_reminder = (
        lambda thread_id, user_id: reminders.pop(0) if reminders else None
    )
    compacted_threads = []

    def _compact(tid, uid):
        compacted_threads.append(tid)
        return {"success": True}

    agent._compaction = SimpleNamespace(
        _do_compact_sync=_compact,
        check_and_compact_sync=lambda *args, **kwargs: None,
        note_turn_end=lambda *args, **kwargs: None,
        refresh_cache_clock=lambda *args, **kwargs: None,
    )

    def _halt_for_compaction():
        agent._subturn_compact_requested.add(thread_id)

    graph = _ScriptedSyncGraph(
        ([AIMessage(content="work done, no reply sent")], None),
        (_graceful_halt_tail(1), _halt_for_compaction),
        ([AIMessage(content="replied after compaction")], None),
    )
    agent._get_graph_for_user = lambda *args, **kwargs: graph
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        answer = agent.chat("hi", thread_id=thread_id, user_id="user-a")
    finally:
        reset_pending_queue_for_tests()

    assert compacted_threads == [thread_id]
    assert len(graph.invocations) == 3 and graph.invocations[-1] == {"messages": []}
    assert answer == "replied after compaction"


def test_astream_adopts_the_resumed_graph_after_a_drain_loop_compaction():
    """A prompt queued while the post-compaction continuation runs is injected
    into the graph that continuation ran on, not the pre-compaction one."""
    thread_id = "turn-loops-drain-compact-adopt"
    agent = _resume_agent(thread_id)

    async def _compact(tid, uid):
        return {"success": True}

    agent._do_auto_compact = _compact
    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)

    def _halt_for_compaction():
        agent._subturn_compact_requested.add(thread_id)

    def _queue_another():
        backend.enqueue(thread_id, _prompt(user_id="user-a", message="one more thing"))

    first = _ScriptedAsyncGraph(
        [_answer("first pass")],
        [_answer("working on the follow up"), _halt_for_compaction],
    )
    resumed = _ScriptedAsyncGraph(
        [_answer("finished after compaction"), _queue_another],
        [_answer("and the other thing")],
    )
    graphs = [first, resumed]
    agent._get_async_graph_for_user = lambda *args, **kwargs: graphs.pop(0)
    backend.enqueue(thread_id, _prompt(user_id="user-a", message="follow up"))
    try:

        async def collect():
            return [e async for e in agent.astream("hi", thread_id=thread_id, user_id="user-a")]

        events = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    assert [e["content"] for e in events if e["type"] == "response"][-1] == "and the other thing"
    assert len(first.state_updates) == 1  # only the first queued prompt
    assert len(resumed.state_updates) == 1
    assert resumed.state_updates[0][1]["messages"][0].content.endswith("one more thing")


def test_astream_a_failed_continuation_releases_the_batch_as_absorbed_not_inject_failed():
    """The batch is in history before the compaction loop runs. A failure in
    there is the turn's: reported as inject_failed it would make a
    must-deliver sender (a thread reply, a bash completion) deliver twice."""
    thread_id = "turn-loops-drain-compact-raise"
    agent = _resume_agent(thread_id)

    async def _compact(tid, uid):
        raise RuntimeError("summarizer exploded")

    agent._do_auto_compact = _compact

    def _halt_for_compaction():
        agent._subturn_compact_requested.add(thread_id)

    graph = _ScriptedAsyncGraph(
        [_answer("first pass")],
        [_answer("working on the follow up"), _halt_for_compaction],
    )
    agent._get_async_graph_for_user = lambda *args, **kwargs: graph
    backend = InMemoryPendingPromptQueue()
    set_pending_queue(backend)
    mailbox: Any = _RecMailbox()
    queued = _prompt(user_id="user-a", message="follow up", fanout_mailbox=mailbox)
    backend.enqueue(thread_id, queued)
    try:

        async def collect():
            return [e async for e in agent.astream("hi", thread_id=thread_id, user_id="user-a")]

        events = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    assert queued.error_code is None
    assert queued.notify_event.is_set()
    assert mailbox.events[-1] == {"type": _SENTINEL_PROMPT_ABSORBED}
    assert not any(e.get("code") == "inject_failed" for e in mailbox.events)
    # The turn itself reports the failure.
    errors = [e for e in events if e["type"] == "error"]
    assert errors and "summarizer exploded" in errors[-1]["content"]


def _sync_chat_agent(thread_id: str, compact=None) -> Any:
    agent = _resume_agent(thread_id)
    agent._chat_turn_local = threading.local()
    agent._count_current_turn_tool_calls = lambda messages: 0
    agent._maybe_done_continuation_sync = lambda **kwargs: None
    agent._fire_done_observe_sync = lambda **kwargs: None
    agent._unreplied_request_reminder = lambda thread_id, user_id: None
    agent._compaction = SimpleNamespace(
        _do_compact_sync=compact or (lambda tid, uid: {"success": True}),
        check_and_compact_sync=lambda *args, **kwargs: None,
        note_turn_end=lambda *args, **kwargs: None,
        refresh_cache_clock=lambda *args, **kwargs: None,
    )
    return agent


def test_chat_logs_a_turn_stranded_by_its_last_reinvoke(caplog):
    """The sync tripwire watches the LAST loop that can re-invoke: here the
    turn-end reminder's drive ends on tool results and nothing re-drives it."""
    thread_id = "turn-loops-sync-stranded"
    agent = _sync_chat_agent(thread_id)
    reminders = [_prompt(user_id="user-a", message="[Unreplied request] ...", is_autonomous=True)]
    agent._unreplied_request_reminder = (
        lambda thread_id, user_id: reminders.pop(0) if reminders else None
    )
    graph = _ScriptedSyncGraph(
        ([AIMessage(content="work done, no reply sent")], None),
        (_graceful_halt_tail(1), None),  # a halt nobody services
    )
    agent._get_graph_for_user = lambda *args, **kwargs: graph
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        with caplog.at_level("WARNING", logger="nymeria.core.agent_turn_loops"):
            agent.chat("hi", thread_id=thread_id, user_id="user-a")
    finally:
        reset_pending_queue_for_tests()
    assert f"[CHAT] Thread {thread_id}: turn ended with tool results the model never saw" in caplog.text


@pytest.mark.parametrize("path", ["astream", "chat"])
def test_a_safety_halt_is_not_reported_as_a_stranded_turn(path, caplog):
    """An iteration-cap halt also ends on tool results, and reports itself."""
    thread_id = f"turn-loops-safety-not-stranded-{path}"
    agent = _sync_chat_agent(thread_id)
    agent._analyze_turn_safety = lambda messages, max_iterations, **kwargs: SimpleNamespace(
        should_stop=True, reason="max_iterations", tool_call_count=6, max_iterations=5
    )
    agent._turn_safety_event = lambda safety, resumable: {"type": "iteration_limit"}
    agent._turn_safety_content = lambda safety, resumable: "limit reached"
    agent._is_resumable_halt = lambda messages, max_iterations: True
    tail = _graceful_halt_tail(6)

    async def model_events():
        yield _answer("calling tools")

    agent._get_async_graph_for_user = lambda *a, **k: _StatefulAsyncGraph(model_events, tail)
    agent._get_graph_for_user = lambda *a, **k: _ScriptedSyncGraph((tail, None))
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        with caplog.at_level("WARNING", logger="nymeria.core.agent_turn_loops"):
            if path == "astream":

                async def collect():
                    return [e async for e in agent.astream("hi", thread_id=thread_id, user_id="user-a")]

                asyncio.run(collect())
            else:
                agent.chat("hi", thread_id=thread_id, user_id="user-a")
    finally:
        reset_pending_queue_for_tests()
    assert "never saw" not in caplog.text


def test_astream_reports_context_usage_as_each_model_call_ends(monkeypatch):
    """The turn's stream carries the thread's own occupancy figures mid-turn.

    Pins the wiring from ``astream`` through the stream processor to the
    stats module: the figure is the call's reported prompt size, measured
    against THIS thread's model window.
    """
    from nymeria.vendor.react_agent.config import LLMConfig

    thread_id = "live-usage"
    agent = _stream_agent(thread_id)
    agent._get_llm_config_for_thread = lambda thread_id: LLMConfig(
        provider="custom", model="model-a"
    )
    monkeypatch.setattr(
        "nymeria.core.agent_context_stats.get_context_limit",
        lambda model: {"model-a": 1_000}[model],
    )

    def model_end(input_tokens: int) -> dict[str, Any]:
        return {
            "event": "on_chat_model_end",
            "metadata": {"langgraph_node": "agent"},
            "data": {
                "output": AIMessage(
                    content="",
                    usage_metadata={
                        "input_tokens": input_tokens,
                        "output_tokens": 3,
                        "total_tokens": input_tokens + 3,
                    },
                )
            },
        }

    async def events():
        yield model_end(250)
        yield model_end(400)

    agent._get_async_graph_for_user = lambda *args, **kwargs: _FakeAsyncGraph(events)
    set_pending_queue(InMemoryPendingPromptQueue())
    try:

        async def collect():
            chunks = [
                chunk
                async for chunk in agent.astream(
                    "hello", thread_id=thread_id, user_id="user-a", _is_self_invoke=True
                )
            ]
            from nymeria.core.embedding_jobs import wait_for_pending_embedding_jobs

            await wait_for_pending_embedding_jobs()
            return chunks

        chunks = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    assert [chunk for chunk in chunks if chunk["type"] == "context_usage"] == [
        {
            "type": "context_usage",
            "total_tokens": tokens,
            "context_limit": 1_000,
            "usage_percentage": percent,
            "compact_trigger_tokens": None,
            "compact_threshold_mode": None,
            "context_management": "none",
            "model": "model-a",
        }
        for tokens, percent in ((250, 25.0), (400, 40.0))
    ]


# A compaction the turn asked for without `--resume` runs after the reply.


def _request_during(agent, thread_id, *, resume=False, focus="next: ship it"):
    """A side effect that files the agent's ``/compact`` mid-drive, the way
    its tool call does."""
    from nymeria.core.agent_compaction import TurnCompactRequest

    def _file() -> None:
        agent._turn_requests()[thread_id] = TurnCompactRequest(resume=resume, focus=focus)

    return _file


@pytest.mark.parametrize("resume", [False, True])
def test_astream_compacts_after_the_reply_when_the_turn_asked_to(resume):
    """`/compact` with no flag waits for the reply. A `--resume` request whose
    tool-batch boundary never came (the model answered instead) is carried
    out here too, so an acknowledged request is never dropped. The thread
    runs with automatic compaction off: the request alone decides."""
    thread_id = f"turn-loops-post-turn-compact-{resume}"
    agent = _stream_agent(thread_id)
    file_request = _request_during(agent, thread_id, resume=resume)
    compactions = []

    async def events():
        file_request()
        yield {"event": "on_chat_model_end", "data": {"output": AIMessage(content="done")}}

    async def _compact(tid, uid, *, on_started=None, priority=None):
        compactions.append((tid, uid, priority))
        return {"success": True, "messages_removed": 7, "summary": "s", "auto_resumed": True}

    agent._get_async_graph_for_user = lambda *args, **kwargs: _FakeAsyncGraph(events)
    agent._do_auto_compact = _compact
    set_pending_queue(InMemoryPendingPromptQueue())
    try:

        async def collect():
            return [
                chunk
                async for chunk in agent.astream(
                    "hello", thread_id=thread_id, user_id="user-a", _is_self_invoke=True
                )
            ]

        chunks = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    assert compactions == [(thread_id, "user-a", "next: ship it")]
    assert [c["type"] for c in chunks] == ["response", "compacted"]
    assert chunks[0]["content"] == "done"
    assert chunks[1]["messages_removed"] == 7 and chunks[1]["summary"] == "s"
    assert agent._turn_requests() == {}


def test_astream_without_a_request_does_not_compact_a_thread_with_compaction_off():
    thread_id = "turn-loops-post-turn-no-request"
    agent = _stream_agent(thread_id)
    compactions = []

    async def events():
        yield {"event": "on_chat_model_end", "data": {"output": AIMessage(content="done")}}

    async def _compact(tid, uid, *, on_started=None, priority=None):
        compactions.append(tid)
        return {"success": True}

    agent._get_async_graph_for_user = lambda *args, **kwargs: _FakeAsyncGraph(events)
    agent._do_auto_compact = _compact
    set_pending_queue(InMemoryPendingPromptQueue())
    try:

        async def collect():
            return [
                chunk
                async for chunk in agent.astream(
                    "hello", thread_id=thread_id, user_id="user-a", _is_self_invoke=True
                )
            ]

        chunks = asyncio.run(collect())
    finally:
        reset_pending_queue_for_tests()

    assert compactions == []
    assert [c["type"] for c in chunks] == ["response"]


def test_chat_compacts_after_the_reply_when_the_turn_asked_to():
    """The sync driver (bots, autonomous turns) honours the same request."""
    thread_id = "turn-loops-post-turn-compact-sync"
    compactions = []

    def _compact(tid, uid, *, priority=None):
        compactions.append((tid, uid, priority))
        return {"success": True}

    agent = _sync_chat_agent(thread_id, compact=_compact)
    graph = _ScriptedSyncGraph(
        ([AIMessage(content="done")], _request_during(agent, thread_id)),
    )
    agent._get_graph_for_user = lambda *args, **kwargs: graph
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        reply = agent.chat("hi", thread_id=thread_id, user_id="user-a")
    finally:
        reset_pending_queue_for_tests()

    assert reply == "done"
    assert compactions == [(thread_id, "user-a", "next: ship it")]
    # One drive only: the compaction came after the reply, not instead of it.
    assert len(graph.invocations) == 1
    assert agent._turn_requests() == {}


def test_chat_keeps_a_request_filed_by_the_turns_last_reinvoke():
    """The sync path can call the model again after the first reply (a
    queued prompt, a DONE continuation, the turn-end reminder). A `/compact`
    filed by that later drive was acknowledged, so it must run: the step sat
    before that loop once, and the teardown then threw the request away."""
    thread_id = "turn-loops-post-turn-compact-late"
    compactions = []

    def _compact(tid, uid, *, priority=None):
        compactions.append((tid, uid, priority))
        return {"success": True}

    agent = _sync_chat_agent(thread_id, compact=_compact)
    reminders = [_prompt(user_id="user-a", message="[Unreplied request] ...", is_autonomous=True)]
    agent._unreplied_request_reminder = (
        lambda thread_id, user_id: reminders.pop(0) if reminders else None
    )
    graph = _ScriptedSyncGraph(
        ([AIMessage(content="done")], None),
        ([AIMessage(content="replied to the request")], _request_during(agent, thread_id)),
    )
    agent._get_graph_for_user = lambda *args, **kwargs: graph
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        agent.chat("hi", thread_id=thread_id, user_id="user-a")
    finally:
        reset_pending_queue_for_tests()

    assert len(graph.invocations) == 2
    assert compactions == [(thread_id, "user-a", "next: ship it")]


def test_a_thread_is_live_for_exactly_as_long_as_its_turn_runs():
    """Only a live turn can service a compaction request, so the request
    door asks this set, not the thread lock (which a prune, a clear and an
    idle compaction hold too). A turn that fails must leave it as well."""
    thread_id = "turn-loops-live-turn"
    agent = _sync_chat_agent(thread_id)
    seen = []

    def _during() -> None:
        seen.append(thread_id in agent._live_turns())

    graph = _ScriptedSyncGraph(([AIMessage(content="done")], _during))
    agent._get_graph_for_user = lambda *args, **kwargs: graph
    set_pending_queue(InMemoryPendingPromptQueue())
    try:
        assert thread_id not in agent._live_turns()
        agent.chat("hi", thread_id=thread_id, user_id="user-a")
        assert seen == [True]
        assert thread_id not in agent._live_turns()

        def _fail() -> None:
            _request_during(agent, thread_id)()
            raise RuntimeError("provider down")

        graph.runs.append(([], _fail))
        try:
            agent.chat("again", thread_id=thread_id, user_id="user-a")
        except Exception:  # noqa: BLE001 - how the failure surfaces is not the point
            pass
    finally:
        reset_pending_queue_for_tests()

    # The failed turn's request and its live mark are both gone: nothing is
    # left for the next turn to compact unasked.
    assert thread_id not in agent._live_turns()
    assert agent._turn_requests() == {}
