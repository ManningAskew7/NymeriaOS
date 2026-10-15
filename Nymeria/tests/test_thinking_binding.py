"""Preserved-thinking recovery, telemetry and notice (thinking_binding).

Owner policy (2026-10-15): a 400 about a replayed thinking block must never
wedge a thread, and the user is told when earlier reasoning could not be
reused. Error texts and the ``input_transformations`` shape below are the ones
measured through CLIProxy v8.0.29 against the Anthropic API on 2026-10-15
(the upgrade plan's canary facts F1, F3, F4).
"""

from __future__ import annotations

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from nymeria.vendor.react_agent import nodes as nodes_module
from nymeria.vendor.react_agent import thinking_binding as tb
from nymeria.vendor.react_agent.config import LLMConfig, LLMFallbackConfig
from nymeria.vendor.react_agent.nodes import create_agent_node
from nymeria.vendor.react_agent.providers import _anthropic_chat_model_class_for_config


_BINDING_400 = (
    "Error code: 400 - {'type': 'error', 'error': {'type': "
    "'invalid_request_error', 'message': 'messages.1.content.0: Invalid "
    "`signature` in `thinking` block. The block is bound to a different "
    "conversation. Remove the block, or set "
    '`thinking.block_binding.prefix_mismatch_behavior` to "drop_block". '
    "The `system` prompt differs from the one this block was created with.'}}"
)
_SIGNATURE_400 = (
    "Error code: 400 - {'type': 'error', 'error': {'type': "
    "'invalid_request_error', 'message': 'messages.1.content.0: Invalid "
    "`signature` in `thinking` block'}}"
)


_FIELD_REJECTED_400 = (
    "Error code: 400 - {'type': 'error', 'error': {'type': "
    "'invalid_request_error', 'message': 'thinking.block_binding: Extra "
    "inputs are not permitted'}}"
)
_OLD_THINKING = {"type": "thinking", "thinking": "earlier plan", "signature": "CAQSold"}


class _ApiError(RuntimeError):
    def __init__(self, status_code: int, text: str) -> None:
        super().__init__(text)
        self.status_code = status_code


@pytest.fixture(autouse=True)
def _fresh_state():
    tb._reset_for_tests()
    token = tb.THINKING_PREFIX_MISMATCH_BEHAVIOR.set(None)
    yield
    tb.THINKING_PREFIX_MISMATCH_BEHAVIOR.reset(token)
    tb._reset_for_tests()


# --- error classification -------------------------------------------------


def test_binding_400_is_recognised_and_not_a_signature_error():
    exc = _ApiError(400, _BINDING_400)
    assert nodes_module.is_thinking_binding_error(exc) is True
    assert nodes_module.is_thinking_signature_error(exc) is False
    # Its text names thinking.block_binding, but it is not a field rejection.
    assert nodes_module.is_block_binding_rejected_error(exc) is False


def test_signature_400_is_recognised_and_not_a_binding_error():
    exc = _ApiError(400, _SIGNATURE_400)
    assert nodes_module.is_thinking_signature_error(exc) is True
    assert nodes_module.is_thinking_binding_error(exc) is False
    assert nodes_module.is_block_binding_rejected_error(exc) is False


def test_block_binding_field_rejection_is_recognised():
    exc = _ApiError(400, _FIELD_REJECTED_400)
    assert nodes_module.is_block_binding_rejected_error(exc) is True
    assert nodes_module.is_thinking_binding_error(exc) is False


@pytest.mark.parametrize(
    "status,text",
    [
        (500, _BINDING_400),
        (429, _SIGNATURE_400),
        (500, _FIELD_REJECTED_400),
        (400, "Error code: 400 - messages.3: tool_use ids must be unique"),
        (400, "Error code: 400 - thinking blocks cannot be modified"),
    ],
)
def test_other_errors_are_not_thinking_errors(status, text):
    exc = _ApiError(status, text)
    assert nodes_module.is_thinking_binding_error(exc) is False
    assert nodes_module.is_thinking_signature_error(exc) is False
    assert nodes_module.is_block_binding_rejected_error(exc) is False


@pytest.mark.parametrize("text", [_BINDING_400, _SIGNATURE_400, _FIELD_REJECTED_400])
def test_thinking_400s_never_switch_providers(text):
    # The node recovers these in place; a provider switch would form an
    # unreclaimable invalid_request hold first (sync helper ordering).
    assert nodes_module._is_model_switchable_llm_error(_ApiError(400, text)) is False


# --- review: drop accrual and the pending notice ---------------------------


def _drop(path: str, reason: str = tb.PREFIX_DROP_REASON) -> dict:
    return {"type": "thinking_dropped", "path": path, "reason": reason}


def _response(entries):
    return AIMessage(content="ok", response_metadata={"input_transformations": entries})


def test_review_accrues_only_growth_in_prefix_drops():
    two = [_drop("messages.1.content.0"), _drop("messages.3.content.0")]
    assert tb.review_response(_response(two), "t1") == 2
    # The same stale blocks are re-dropped on every later round: not news.
    assert tb.review_response(_response(two), "t1") == 0
    assert tb.review_response(_response([*two, _drop("messages.9.content.0")]), "t1") == 1
    notice = tb.take_notice("t1")
    assert notice is not None and "3 earlier reasoning blocks" in notice
    assert tb.take_notice("t1") is None
    # Compaction removed them; a later single drop is a new incident again.
    assert tb.review_response(_response([]), "t1") == 0
    assert tb.review_response(_response([_drop("messages.1.content.0")]), "t1") == 1
    notice = tb.take_notice("t1")
    assert notice is not None and "1 earlier reasoning block " in notice


def test_review_ignores_entries_other_than_prefix_drops():
    # Only prefix_binding_mismatch has been observed; anything else is logged.
    entries = [
        _drop("messages.1.content.0", reason="some_other_reason"),
        {"type": "thinking_mismatch_allowed", "path": "messages.3.content.0"},
    ]
    assert tb.review_response(_response(entries), "t2") == 0
    assert tb.take_notice("t2") is None


def test_review_counts_are_per_thread():
    assert tb.review_response(_response([_drop("messages.1.content.0")]), "a") == 1
    assert tb.review_response(_response([_drop("messages.1.content.0")]), "b") == 1


def test_binding_retry_notice_absorbs_the_drop_count():
    tb.record_binding_retry("t3")
    tb.review_response(_response([_drop("messages.1.content.0")]), "t3")
    notice = tb.take_notice("t3")
    assert notice is not None and "could not be reused" in notice
    assert "1 earlier reasoning block" not in notice
    assert tb.take_notice("t3") is None


def test_signature_and_drop_notices_combine():
    tb.record_signature_strip(
        "t4", [AIMessage(content=[_OLD_THINKING, {"type": "text", "text": "x"}], id="m1")]
    )
    tb.review_response(_response([_drop("messages.1.content.0")]), "t4")
    notice = tb.take_notice("t4")
    assert notice is not None and "set aside" in notice and "1 earlier reasoning block" in notice


def test_discard_clears_the_pending_notice():
    tb.record_binding_retry("t5")
    assert tb.discard_notice("t5") is True
    assert tb.take_notice("t5") is None
    assert tb.discard_notice("t5") is False


# --- notice placement ------------------------------------------------------


def test_notice_goes_after_thinking_and_before_tool_use():
    thinking = {"type": "thinking", "thinking": "plan", "signature": "CAQSabc"}
    message = AIMessage(
        content=[
            thinking,
            {"type": "text", "text": "Checking."},
            {"type": "tool_use", "id": "t", "name": "x", "input": {}},
        ],
        tool_calls=[{"id": "t", "name": "x", "args": {}}],
    )
    patched = tb.with_notice(message, "NOTE")
    types = [b["type"] for b in patched.content]
    assert types == ["thinking", "text", "text", "tool_use"]
    assert patched.content[0] == thinking  # signature untouched
    assert patched.content[2]["text"] == "NOTE"
    assert patched.tool_calls == message.tool_calls
    # A copy: the caller's original is untouched.
    assert len(message.content) == 3


@pytest.mark.parametrize("content,expected", [("Done.", "Done.\n\nNOTE"), ("", "NOTE")])
def test_notice_on_string_content(content, expected):
    assert tb.with_notice(AIMessage(content=content), "NOTE").content == expected


# --- request payload override (providers) ---------------------------------


def _payload(base_url, behaviour):
    from langchain_anthropic import ChatAnthropic

    config = LLMConfig(provider="anthropic", model="claude-opus-5-5", base_url=base_url)
    cls = _anthropic_chat_model_class_for_config(ChatAnthropic, config)
    kwargs = {
        "model": "claude-opus-5-5",
        "api_key": "sk-test",
        "thinking": {"type": "adaptive", "display": "summarized"},
        "max_tokens": 1024,
    }
    if base_url:
        kwargs["anthropic_api_url"] = base_url
    llm = cls(**kwargs)
    token = tb.THINKING_PREFIX_MISMATCH_BEHAVIOR.set(behaviour)
    try:
        return llm._get_request_payload([HumanMessage(content="hi")])
    finally:
        tb.THINKING_PREFIX_MISMATCH_BEHAVIOR.reset(token)


def test_payload_unchanged_when_no_behaviour_requested():
    payload = _payload(None, None)
    assert "block_binding" not in payload["thinking"]
    assert tb.THINKING_BINDING_BETA not in (payload.get("betas") or [])


def test_direct_route_adds_block_binding_and_beta():
    payload = _payload(None, "drop_block")
    assert payload["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    assert payload["thinking"]["display"] == "summarized"
    assert tb.THINKING_BINDING_BETA in payload["betas"]


def test_cliproxy_route_adds_block_binding_without_caller_beta():
    payload = _payload("http://cli-proxy-api:8317", "drop_block")
    assert payload["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "drop_block"}
    # The proxy computes the beta list itself (measured: v8 adds the binding
    # beta whenever block_binding is present).
    assert tb.THINKING_BINDING_BETA not in (payload.get("betas") or [])


# --- input_transformations capture (providers) ---------------------------


def _model():
    from langchain_anthropic import ChatAnthropic

    config = LLMConfig(
        provider="anthropic", model="claude-opus-5-5", base_url="http://cli-proxy-api:8317"
    )
    cls = _anthropic_chat_model_class_for_config(ChatAnthropic, config)
    return cls(
        model="claude-opus-5-5", api_key="sk-test", anthropic_api_url="http://cli-proxy-api:8317"
    )


_ENTRIES = [
    {
        "type": "thinking_dropped",
        "path": "messages.1.content.0",
        "reason": "prefix_binding_mismatch",
    }
]


def test_stream_message_start_lifts_input_transformations():
    from anthropic.types import Message, RawMessageStartEvent

    message = Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 0},
            "input_transformations": _ENTRIES,
        }
    )
    event = RawMessageStartEvent(type="message_start", message=message)
    chunk, _ = _model()._make_message_chunk_from_anthropic_event(
        event, stream_usage=True, coerce_content_to_string=False
    )
    assert chunk.response_metadata["input_transformations"] == _ENTRIES


def test_non_stream_output_lifts_input_transformations():
    from anthropic.types import Message

    message = Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
            "input_transformations": _ENTRIES,
        }
    )
    result = _model()._format_output(message)
    assert result.generations[0].message.response_metadata["input_transformations"] == _ENTRIES


# --- node-level recovery ----------------------------------------------------


def _history():
    return [
        HumanMessage(content="do the task", id="h1"),
        AIMessage(
            content=[_OLD_THINKING, {"type": "tool_use", "id": "call1", "name": "x", "input": {}}],
            tool_calls=[{"id": "call1", "name": "x", "args": {}}],
            id="a1",
        ),
        ToolMessage(content="result", tool_call_id="call1", id="t1"),
    ]


def _anthropic_config() -> LLMConfig:
    return LLMConfig(
        provider="anthropic",
        model="claude-opus-5-5",
        stream_max_retries=0,
        stream_retry_initial_delay=0.0,
        stream_retry_max_delay=0.0,
    )


class _RecordingLLM:
    """Fails the first call(s) with a given error, then answers.

    Records, per call, the thinking-binding behaviour in force (what the
    payload hook would send) and whether the old thinking block was replayed.
    """

    def __init__(self, errors, responses=None):
        self.errors = list(errors)
        self.responses = list(responses or [])
        self.calls: list[dict] = []

    def _next(self) -> AIMessage:
        return self.responses.pop(0) if self.responses else AIMessage(content="done")

    def _record(self, messages):
        replayed = any(
            isinstance(m, AIMessage)
            and isinstance(m.content, list)
            and any(isinstance(b, dict) and b.get("type") == "thinking" for b in m.content)
            for m in messages
        )
        self.calls.append(
            {"behaviour": tb.THINKING_PREFIX_MISMATCH_BEHAVIOR.get(), "replayed_thinking": replayed}
        )
        if self.errors:
            raise self.errors.pop(0)

    def invoke(self, messages, **kwargs):
        self._record(messages)
        return self._next()

    async def astream(self, messages, **kwargs):
        self._record(messages)
        message = self._next()
        yield AIMessageChunk(
            content=message.content,
            response_metadata=dict(message.response_metadata),
            tool_call_chunks=[
                {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
                for i, tc in enumerate(message.tool_calls)
            ],
        )


@pytest.fixture()
def events(monkeypatch):
    captured: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        nodes_module,
        "dispatch_custom_event",
        lambda name, payload, config=None: captured.append((name, payload)),
    )

    async def _acapture(name, payload, config=None):
        captured.append((name, payload))

    monkeypatch.setattr(nodes_module, "adispatch_custom_event", _acapture)

    async def _noop_warm(llm_config, candidate_index):
        return None

    monkeypatch.setattr(nodes_module, "_warm_max_output_ceiling", _noop_warm)
    monkeypatch.setattr(
        nodes_module,
        "_streaming_max_tokens_kwargs",
        lambda candidate, llm_config, candidate_index=0, cache=None: {},
    )
    return captured


def _run(node, thread_id, mode, **configurable):
    # ``reasoning_passback`` is what NymeriaAgent.chat/astream stamp on a USER
    # turn; notices are delivered only there.
    state = {"messages": _history()}
    config = {"configurable": {"thread_id": thread_id, "reasoning_passback": True, **configurable}}
    if mode == "sync":
        return node.invoke(state, config)
    return asyncio.run(node.ainvoke(state, config))


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_binding_400_retries_with_drop_block_and_notices(mode, events):
    llm = _RecordingLLM([_ApiError(400, _BINDING_400)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    result = _run(node, f"bind-{mode}", mode)

    assert [c["behaviour"] for c in llm.calls] == [None, "drop_block"]
    # drop_block keeps the blocks on the wire for the API to judge.
    assert llm.calls[1]["replayed_thinking"] is True
    message = result["messages"][0]
    assert "done" in message.content and "could not be reused" in message.content
    assert any(name == "thinking_reasoning_dropped" for name, _ in events)

    # Remembered for the thread: the next call sends drop_block up front.
    llm2 = _RecordingLLM([])
    node2 = create_agent_node(llm2, "system prompt", _anthropic_config())
    _run(node2, f"bind-{mode}", mode)
    assert [c["behaviour"] for c in llm2.calls] == ["drop_block"]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_signature_400_withholds_old_thinking_and_remembers(mode, events):
    llm = _RecordingLLM([_ApiError(400, _SIGNATURE_400)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    result = _run(node, f"sig-{mode}", mode)

    assert [c["replayed_thinking"] for c in llm.calls] == [True, False]
    assert "set aside" in result["messages"][0].content

    llm2 = _RecordingLLM([])
    node2 = create_agent_node(llm2, "system prompt", _anthropic_config())
    _run(node2, f"sig-{mode}", mode)
    assert llm2.calls[0]["replayed_thinking"] is False


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_repeated_binding_400_under_drop_block_raises(mode, events):
    llm = _RecordingLLM([_ApiError(400, _BINDING_400), _ApiError(400, _BINDING_400)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    with pytest.raises(Exception, match="bound to a different conversation"):
        _run(node, f"twice-{mode}", mode)
    assert len(llm.calls) == 2


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_unrelated_400_is_not_retried_as_thinking(mode, events):
    llm = _RecordingLLM(
        [_ApiError(400, "Error code: 400 - messages.3: tool_use ids must be unique")]
    )
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    with pytest.raises(Exception, match="tool_use ids"):
        _run(node, f"other-{mode}", mode)
    assert len(llm.calls) == 1


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_entry_restores_the_behaviour_in_the_callers_context(mode, events):
    # RunnableLambda runs the node in a copied context, which would hide a
    # missing reset; the bare entry functions run in the caller's own context,
    # so this is the only place a leaked "drop_block" would show.
    tb.record_binding_retry("scoped")
    llm = _RecordingLLM([])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    state = {"messages": _history()}
    config = {"configurable": {"thread_id": "scoped"}}
    if mode == "sync":
        node.func(state, config)
    else:
        asyncio.run(_call_afunc_then_read(node, state, config))
    assert [c["behaviour"] for c in llm.calls] == ["drop_block"]
    if mode == "sync":
        assert tb.THINKING_PREFIX_MISMATCH_BEHAVIOR.get() is None
    else:
        assert _AFTER_AFUNC == [None]


_AFTER_AFUNC: list = []


async def _call_afunc_then_read(node, state, config):
    _AFTER_AFUNC.clear()
    await node.afunc(state, config)
    _AFTER_AFUNC.append(tb.THINKING_PREFIX_MISMATCH_BEHAVIOR.get())


# --- review fixes (2026-10-15 adversarial pass) -------------------------------


def _cross_route_config() -> LLMConfig:
    config = _anthropic_config()
    config.fallbacks = [
        LLMFallbackConfig(
            provider="openrouter", model="backup", base_url="https://openrouter.example/api/v1"
        )
    ]
    return config


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_binding_400_recovers_in_place_even_with_a_cross_route_fallback(mode, events, monkeypatch):
    # The sync helper classifies before the node can recover: without the
    # switchable-predicate exclusion it swapped to the backup provider (an
    # unreclaimable invalid_request hold) and never learned drop_block.
    monkeypatch.setattr(nodes_module, "_llm_candidate", lambda primary_llm, **kw: primary_llm)
    llm = _RecordingLLM([_ApiError(400, _BINDING_400)])
    node = create_agent_node(llm, "system prompt", _cross_route_config())
    result = _run(node, f"xroute-{mode}", mode)

    assert [c["behaviour"] for c in llm.calls] == [None, "drop_block"]
    assert not any(name == "provider_fallback" for name, _ in events)
    assert tb.mismatch_behavior_for(f"xroute-{mode}") == "drop_block"
    assert "could not be reused" in result["messages"][0].content


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_refused_block_binding_field_is_unlearned(mode, events):
    tb.record_binding_retry(f"field-{mode}")
    tb.take_notice(f"field-{mode}")
    llm = _RecordingLLM([_ApiError(400, _FIELD_REJECTED_400)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    result = _run(node, f"field-{mode}", mode)

    assert [c["behaviour"] for c in llm.calls] == ["drop_block", None]
    assert tb.mismatch_behavior_for(f"field-{mode}") is None
    assert result["messages"][0].content == "done"


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_two_recoveries_in_one_call(mode, events):
    # Binding 400, then a corrupted signature on the drop_block retry: both
    # are recovered within one node call (the recovery limit is 2).
    llm = _RecordingLLM([_ApiError(400, _BINDING_400), _ApiError(400, _SIGNATURE_400)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    result = _run(node, f"two-{mode}", mode)

    assert [c["behaviour"] for c in llm.calls] == [None, "drop_block", "drop_block"]
    assert [c["replayed_thinking"] for c in llm.calls] == [True, True, False]
    text = result["messages"][0].content
    assert "could not be reused" in text and "set aside" in text


_TOOL_ROUND = AIMessage(content="checking", tool_calls=[{"id": "c2", "name": "x", "args": {}}])


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_notice_waits_for_the_final_answer(mode, events):
    # A tool-call round keeps the notice pending, so sync callers (which read
    # only the last message) and the trailing stream chunk both get it once.
    llm = _RecordingLLM([_ApiError(400, _BINDING_400)], responses=[_TOOL_ROUND])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    first = _run(node, f"wait-{mode}", mode)["messages"][0]
    assert "could not be reused" not in str(first.content)
    assert first.tool_calls and first.tool_calls[0]["id"] == "c2"
    assert not any(name == "thinking_reasoning_dropped" for name, _ in events)

    final = _run(node, f"wait-{mode}", mode)["messages"][0]
    assert "could not be reused" in final.content
    assert [n for n, _ in events if n == "thinking_reasoning_dropped"] == [
        "thinking_reasoning_dropped"
    ]


def _dropping(count: int) -> AIMessage:
    entries = [
        {
            "type": "thinking_dropped",
            "path": f"messages.{i}.content.0",
            "reason": "prefix_binding_mismatch",
        }
        for i in range(1, count + 1)
    ]
    return AIMessage(content="answer", response_metadata={"input_transformations": entries})


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_silent_api_drops_reach_the_final_answer(mode, events):
    # F3: this account drops stale blocks without a 400; the response's
    # input_transformations is the only signal.
    llm = _RecordingLLM([], responses=[_dropping(2)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    message = _run(node, f"silent-{mode}", mode)["messages"][0]
    assert "2 earlier reasoning blocks" in str(message.content)
    payloads = [p for n, p in events if n == "thinking_reasoning_dropped"]
    assert len(payloads) == 1 and "2 earlier reasoning blocks" in payloads[0]["notice"]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_compaction_calls_leave_the_notice_for_the_next_user_turn(mode, events):
    llm = _RecordingLLM([], responses=[_dropping(1), AIMessage(content="next")])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    state = {"messages": _history()}
    # Compaction's summary call: no reasoning_passback stamp.
    config = {"configurable": {"thread_id": f"compact-{mode}"}}
    summary = (
        node.invoke(state, config) if mode == "sync" else asyncio.run(node.ainvoke(state, config))
    )
    assert "earlier reasoning" not in str(summary["messages"][0].content)

    later = _run(node, f"compact-{mode}", mode)["messages"][0]
    assert "1 earlier reasoning block" in str(later.content)


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_dream_turns_discard_the_notice(mode, events):
    llm = _RecordingLLM([], responses=[_dropping(1), AIMessage(content="later")])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    dream = _run(node, f"dream-{mode}", mode, hook_holder_kind="dream")["messages"][0]
    assert "earlier reasoning" not in str(dream.content)
    later = _run(node, f"dream-{mode}", mode)["messages"][0]
    assert "earlier reasoning" not in str(later.content)
    assert not any(name == "thinking_reasoning_dropped" for name, _ in events)


def test_event_is_mirrored_to_autonomous_consumers():
    from nymeria.core.event_bus import AGENT_STREAM_AUTONOMOUS_EVENT_TYPES

    assert "thinking_reasoning_dropped" in AGENT_STREAM_AUTONOMOUS_EVENT_TYPES
