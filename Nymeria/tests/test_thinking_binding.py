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


_OPUS = "claude-opus-5-5"


def _response(entries, model=_OPUS):
    return AIMessage(
        content="ok", response_metadata={"input_transformations": entries, "model_name": model}
    )


def _ai(entries=(), *, model=_OPUS, reported=True, id="p", cls=AIMessage):
    """A stored assistant message: the API's report for its request rides in
    its response_metadata (``reported=False``: none, a pre-v8 message)."""
    metadata = {"model_name": model} if model else {}
    if reported:
        metadata["input_transformations"] = list(entries)
    return cls(content="a", id=id, response_metadata=metadata)


def _prior(entries=(), *, reported=True, model=_OPUS):
    return [HumanMessage(content="q", id="h"), _ai(entries, reported=reported, model=model)]


_ONE = [_drop("messages.1.content.0")]
_TWO = [_drop("messages.1.content.0"), _drop("messages.3.content.0")]


def test_review_accrues_only_new_paths_over_the_replayed_report():
    assert tb.review_response(_response(_TWO), "t1", history=_prior()) == 2
    # The same stale blocks are re-dropped on every later round: not news.
    assert tb.review_response(_response(_TWO), "t1", history=_prior(_TWO)) == 0
    three = [*_TWO, _drop("messages.9.content.0")]
    assert tb.review_response(_response(three), "t1", history=_prior(_TWO)) == 1
    notice = tb.take_notice("t1")
    assert notice is not None and "3 earlier reasoning blocks" in notice
    assert tb.take_notice("t1") is None
    # Compaction removed them; a later single drop is a new incident again.
    assert tb.review_response(_response([]), "t1", history=_prior(three)) == 0
    assert tb.review_response(_response(_ONE), "t1", history=_prior()) == 1
    notice = tb.take_notice("t1")
    assert notice is not None and "1 earlier reasoning block " in notice


def test_a_restart_does_not_re_announce_old_drops():
    # The baseline is persisted history, not process memory: after a deploy the
    # thread's next response re-drops the same stale blocks and that is not news.
    assert tb.review_response(_response(_TWO), "t-restart", history=_prior(_TWO)) == 0
    assert tb.take_notice("t-restart") is None


def test_an_unreported_baseline_accepts_current_drops_silently():
    # History written before the proxy forwarded thinking carries no report; the
    # CLIProxy v8 cutover must not announce reasoning v7.1.61 already stripped.
    five = [_drop(f"messages.{i}.content.0") for i in (1, 3, 5, 7, 9)]
    assert tb.review_response(_response(five), "t-cut", history=_prior(reported=False)) == 0
    assert tb.take_notice("t-cut") is None
    # From then on the stored report is the baseline and new paths are news.
    six = [*five, _drop("messages.11.content.0")]
    assert tb.review_response(_response(six), "t-cut", history=_prior(five)) == 1


def test_no_assistant_message_yet_is_an_empty_baseline():
    history = [HumanMessage(content="q", id="h")]
    assert tb.review_response(_response(_ONE), "t-new", history=history) == 1


def test_the_newest_assistant_message_by_the_model_sets_the_baseline():
    history = [
        HumanMessage(content="q", id="h"),
        _ai(_ONE, id="older"),
        HumanMessage(content="q2", id="h2"),
        _ai([], id="newer"),
        ToolMessage(content="r", tool_call_id="c", id="tm"),
    ]
    assert tb.review_response(_response(_ONE), "t-newest", history=history) == 1


def test_a_stored_stream_chunk_also_sets_the_baseline():
    history = [HumanMessage(content="q", id="h"), _ai(_ONE, id="c", cls=AIMessageChunk)]
    assert tb.review_response(_response(_ONE), "t-chunk", history=history) == 0


def test_a_fallback_interlude_does_not_reset_the_baseline():
    # A non-binding fallback (opus-4-8) reports [] while the stale blocks are
    # still there; back on opus-5-5 the same drops are old news.
    history = [
        HumanMessage(content="q", id="h"),
        _ai(_TWO, id="primary"),
        HumanMessage(content="q2", id="h2"),
        _ai([], model="claude-opus-4-8", id="fallback"),
    ]
    assert tb.review_response(_response(_TWO), "t-fb", history=history) == 0
    assert tb.take_notice("t-fb") is None


def test_an_unreported_interlude_does_not_hide_new_drops():
    # The converse: another provider's message carries no report; the primary's
    # own last report is still the baseline, so a deploy's drops are announced.
    history = [
        HumanMessage(content="q", id="h"),
        _ai([], id="primary"),
        HumanMessage(content="q2", id="h2"),
        _ai(model="gpt-5.5", reported=False, id="other"),
    ]
    assert tb.review_response(_response(_TWO), "t-other", history=history) == 2


def test_a_synthetic_newest_message_is_skipped():
    # /code deliveries and memory seeds are AIMessages with no model or report.
    history = [
        HumanMessage(content="q", id="h"),
        _ai([], id="real"),
        _ai(model="", reported=False, id="synthetic"),
    ]
    assert tb.review_response(_response(_ONE), "t-syn", history=history) == 1


def test_no_message_by_this_model_is_an_unknown_baseline():
    history = [HumanMessage(content="q", id="h"), _ai([], model="claude-opus-4-8")]
    assert tb.review_response(_response(_ONE), "t-switch", history=history) == 0


def test_a_rewind_before_delivery_does_not_count_twice():
    # A refusal rewind or /retry re-runs from the older baseline: the same
    # blocks are re-dropped while their first accrual is still pending.
    assert tb.review_response(_response(_TWO), "t-rw", history=_prior()) == 2
    assert tb.review_response(_response(_TWO), "t-rw", history=_prior()) == 0
    notice = tb.take_notice("t-rw")
    assert notice is not None and "2 earlier reasoning blocks" in notice


def test_a_set_that_shrinks_and_grows_counts_the_new_block():
    # A re-enabled tool revalidates one block while another goes stale: the
    # count stays at 2, the news is the one new path.
    now = [_drop("messages.3.content.0"), _drop("messages.5.content.0")]
    assert tb.review_response(_response(now), "t-sg", history=_prior(_TWO)) == 1


def test_paths_are_counted_once_and_tuples_are_read():
    doubled = (*_ONE, *_ONE)
    assert tb.review_response(_response(doubled), "t-dup", history=_prior()) == 1


def test_review_ignores_entries_other_than_prefix_drops():
    # Only prefix_binding_mismatch has been observed; anything else is logged.
    entries = [
        _drop("messages.1.content.0", reason="some_other_reason"),
        {"type": "thinking_mismatch_allowed", "path": "messages.3.content.0"},
    ]
    assert tb.review_response(_response(entries), "t2", history=_prior()) == 0
    assert tb.take_notice("t2") is None


def test_pending_drops_are_per_thread():
    assert tb.review_response(_response(_ONE), "a", history=_prior()) == 1
    assert tb.review_response(_response(_ONE), "b", history=_prior()) == 1
    assert "1 earlier reasoning block " in (tb.take_notice("a") or "")
    assert "1 earlier reasoning block " in (tb.take_notice("b") or "")


def test_a_binding_retry_announces_through_its_report():
    tb.record_binding_retry("t3")
    assert tb.review_response(_response(_ONE), "t3", history=_prior()) == 1
    notice = tb.take_notice("t3")
    assert notice is not None and "1 earlier reasoning block " in notice
    assert "some of my earlier reasoning" not in notice
    assert tb.take_notice("t3") is None


def test_a_binding_retry_after_a_restart_announces_nothing_old():
    # An enforcing account: the restarted process 400s, retries drop_block and
    # the retry reports the blocks the stored history already reported.
    tb.record_binding_retry("t3r")
    assert tb.review_response(_response(_TWO), "t3r", history=_prior(_TWO)) == 0
    assert tb.take_notice("t3r") is None


def test_a_binding_retry_without_a_report_falls_back_to_the_generic_notice():
    tb.record_binding_retry("t3g")
    tb.review_response(AIMessage(content="ok"), "t3g", history=_prior())
    notice = tb.take_notice("t3g")
    assert notice is not None and "some of my earlier reasoning" in notice


def test_a_binding_retry_on_an_unreporting_route_announces_against_empty():
    # Direct API (or Haiku 5.5 via CLIProxy): no report until drop_block is
    # sent, so the stored history has none; the 400 itself proves the drops
    # are new.
    tb.record_binding_retry("t3u")
    assert tb.review_response(_response(_TWO), "t3u", history=_prior(reported=False)) == 2
    notice = tb.take_notice("t3u")
    assert notice is not None and "2 earlier reasoning blocks" in notice


def test_a_failed_retry_does_not_leak_its_flag_into_a_later_response():
    # The retry flag is scoped to the node call that set it: a retry that
    # raised must not make a later response that reports nothing (a
    # compaction summary, another provider) print the generic note.
    import contextvars

    contextvars.copy_context().run(tb.record_binding_retry, "t3l")
    tb.review_response(AIMessage(content="summary"), "t3l", history=_prior())
    assert tb.take_notice("t3l") is None


def test_pending_paths_from_an_older_history_do_not_hide_new_drops():
    # Compaction replaces the history (new first message), so a low index can
    # name a different block than the undelivered one with the same path.
    assert tb.review_response(_response(_TWO), "t-cmp", history=_prior()) == 2
    compacted = [HumanMessage(content="summary", id="summary"), _ai([], id="p2")]
    assert tb.review_response(_response(_ONE), "t-cmp", history=compacted) == 1
    notice = tb.take_notice("t-cmp")
    assert notice is not None and "3 earlier reasoning blocks" in notice


def test_signature_and_drop_notices_combine():
    tb.record_signature_strip(
        "t4", [AIMessage(content=[_OLD_THINKING, {"type": "text", "text": "x"}], id="m1")]
    )
    tb.review_response(_response(_ONE), "t4", history=_prior())
    notice = tb.take_notice("t4")
    assert notice is not None and "set aside" in notice and "1 earlier reasoning block" in notice


def test_discard_clears_the_pending_notice():
    tb.review_response(_response(_ONE), "t5", history=_prior())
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


def _sdk_message(**extra):
    from anthropic.types import Message

    return Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-opus-5-5",
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
            **extra,
        }
    )


@pytest.mark.parametrize("extra, expected", [({"input_transformations": []}, []), ({}, None)])
def test_an_empty_report_is_kept_and_no_report_stays_absent(extra, expected):
    # "Nothing dropped" ([]) is the next response's growth baseline; no field
    # at all means unknown. Both paths must keep the two apart.
    from anthropic.types import RawMessageStartEvent

    model = _model()
    message = _sdk_message(**extra)
    chunk, _ = model._make_message_chunk_from_anthropic_event(
        RawMessageStartEvent(type="message_start", message=message),
        stream_usage=True,
        coerce_content_to_string=False,
    )
    stored = model._format_output(message).generations[0].message.response_metadata
    for metadata in (chunk.response_metadata, stored):
        if expected is None:
            assert "input_transformations" not in metadata
        else:
            assert metadata["input_transformations"] == expected


# --- node-level recovery ----------------------------------------------------


def _history(report=()):
    """One replayed tool round. ``report`` is what the API reported for that
    assistant message (stored in its response_metadata): ``()`` = nothing
    dropped (a v8-era thread), a list = those drops, None = no report at all
    (written before the proxy forwarded thinking)."""
    metadata = {"model_name": "claude-opus-5-5"}
    if report is not None:
        metadata["input_transformations"] = list(report)
    return [
        HumanMessage(content="do the task", id="h1"),
        AIMessage(
            content=[_OLD_THINKING, {"type": "tool_use", "id": "call1", "name": "x", "input": {}}],
            tool_calls=[{"id": "call1", "name": "x", "args": {}}],
            id="a1",
            response_metadata=metadata,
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


def _run(node, thread_id, mode, history=None, **configurable):
    # ``reasoning_passback`` is what NymeriaAgent.chat/astream stamp on a USER
    # turn; notices are delivered only there.
    state = {"messages": _history() if history is None else history}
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


_ONE_DROP = [
    {
        "type": "thinking_dropped",
        "path": "messages.1.content.0",
        "reason": "prefix_binding_mismatch",
    }
]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_returned_messages_carry_their_report_into_the_next_turn(mode, events):
    # The mechanism the baseline rests on: the node's returned message keeps
    # the API's report, so the next user turn re-dropping the same block
    # (pending already delivered) stays quiet.
    meta = {"input_transformations": _ONE_DROP, "model_name": "claude-opus-5-5"}
    llm = _RecordingLLM(
        [],
        responses=[
            AIMessage(content="first answer", response_metadata=dict(meta)),
            AIMessage(content="second answer", response_metadata=dict(meta)),
        ],
    )
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    history = _history(report=[])
    first = _run(node, f"carry-{mode}", mode, history=history)["messages"][0]
    assert "1 earlier reasoning block " in str(first.content)
    assert first.response_metadata.get("input_transformations") == _ONE_DROP
    history = [*history, first, HumanMessage(content="and next?", id="h2")]
    second = _run(node, f"carry-{mode}", mode, history=history)["messages"][0]
    assert "earlier reasoning" not in str(second.content)
    assert [n for n, _ in events if n == "thinking_reasoning_dropped"] == [
        "thinking_reasoning_dropped"
    ]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_a_tool_round_and_its_final_answer_announce_a_drop_once(mode, events):
    meta = {"input_transformations": _ONE_DROP, "model_name": "claude-opus-5-5"}
    llm = _RecordingLLM(
        [],
        responses=[
            AIMessage(
                content="checking",
                tool_calls=[{"id": "c2", "name": "x", "args": {}}],
                response_metadata=dict(meta),
            ),
            AIMessage(content="answer", response_metadata=dict(meta)),
        ],
    )
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    history = _history(report=[])
    tool_round = _run(node, f"once-{mode}", mode, history=history)["messages"][0]
    assert "earlier reasoning" not in str(tool_round.content)
    history = [*history, tool_round, ToolMessage(content="r2", tool_call_id="c2", id="t2")]
    final = _run(node, f"once-{mode}", mode, history=history)["messages"][0]
    assert "1 earlier reasoning block " in str(final.content)


def test_the_empty_report_survives_the_stream_merge():
    # Only message_start carries the report; the merged, converted message the
    # node stores must still hold [] (the next response's baseline).
    from langchain_core.messages.utils import message_chunk_to_message

    merged = (
        AIMessageChunk(
            content="", response_metadata={"input_transformations": [], "model_name": "m"}
        )
        + AIMessageChunk(content="partial ")
        + AIMessageChunk(content="answer", response_metadata={"stop_reason": "end_turn"})
    )
    stored = message_chunk_to_message(merged).response_metadata
    assert stored["input_transformations"] == [] and stored["model_name"] == "m"


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_a_restarted_process_does_not_re_announce_old_drops(mode, events):
    # The replayed assistant message already reported these two drops; a fresh
    # process (deploy-sync restarts several times a day) must stay quiet.
    two = [
        {
            "type": "thinking_dropped",
            "path": f"messages.{i}.content.0",
            "reason": "prefix_binding_mismatch",
        }
        for i in (1, 2)
    ]
    tb._reset_for_tests()
    llm = _RecordingLLM([], responses=[_dropping(2)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    message = _run(node, f"restart-{mode}", mode, history=_history(report=two))["messages"][0]
    assert "earlier reasoning" not in str(message.content)
    assert not any(name == "thinking_reasoning_dropped" for name, _ in events)


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_the_proxy_cutover_announces_nothing(mode, events):
    # History from before CLIProxy forwarded thinking has no report: the first
    # v8 response's drops are accepted silently as the baseline.
    llm = _RecordingLLM([], responses=[_dropping(3)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    message = _run(node, f"cutover-{mode}", mode, history=_history(report=None))["messages"][0]
    assert "earlier reasoning" not in str(message.content)
    assert not any(name == "thinking_reasoning_dropped" for name, _ in events)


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


# --- refusals say what the provider called them (2026-11-24) ------------------
#
# ``stop_details`` rides the closing ``message_delta`` (stream) or the message
# (non-stream); langchain-anthropic keeps only ``stop_reason``. Without the
# category, eight days of ``reasoning_extraction`` refusals read as generic
# safety refusals.

_STOP_DETAILS = {
    "type": "refusal",
    "category": "reasoning_extraction",
    "explanation": "This request was blocked.",
}


def _as_the_sdk_parses(type_, value):
    """Build an SDK object the way the client does for a live response:
    without validation, so a category newer than the installed SDK's enum
    (``reasoning_extraction`` on 0.97) arrives instead of raising."""
    from anthropic._models import construct_type

    return construct_type(value=value, type_=type_)


def test_stream_message_delta_lifts_stop_details():
    from anthropic.types import RawMessageDeltaEvent

    event = _as_the_sdk_parses(
        RawMessageDeltaEvent,
        {
            "type": "message_delta",
            "delta": {
                "stop_reason": "refusal",
                "stop_sequence": None,
                "stop_details": _STOP_DETAILS,
            },
            "usage": {"output_tokens": 0},
        },
    )
    chunk, _ = _model()._make_message_chunk_from_anthropic_event(
        event, stream_usage=True, coerce_content_to_string=False
    )
    assert chunk.response_metadata["stop_details"]["category"] == "reasoning_extraction"
    assert chunk.response_metadata["stop_reason"] == "refusal"


def test_non_stream_output_lifts_stop_details_and_omits_it_otherwise():
    from anthropic.types import Message

    refused = _model()._format_output(
        _as_the_sdk_parses(
            Message,
            {
                **_sdk_message().model_dump(),
                "content": [],
                "stop_reason": "refusal",
                "stop_details": _STOP_DETAILS,
            },
        )
    )
    metadata = refused.generations[0].message.response_metadata
    assert metadata["stop_details"]["category"] == "reasoning_extraction"
    normal = _model()._format_output(_sdk_message())
    assert "stop_details" not in normal.generations[0].message.response_metadata


class _Capture:
    """Answers each call with the next response; keeps the messages it was sent."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[list] = []

    def invoke(self, messages, **kwargs):
        self.requests.append(list(messages))
        return self.responses.pop(0)

    async def astream(self, messages, **kwargs):
        message = self.invoke(messages)
        yield AIMessageChunk(
            content=message.content, response_metadata=dict(message.response_metadata)
        )


def _refusal(text: str = "", category: str | None = "reasoning_extraction") -> AIMessage:
    metadata: dict = {"model_name": _OPUS, "stop_reason": "refusal"}
    if category:
        metadata["stop_details"] = {"type": "refusal", "category": category}
    content = [{"type": "text", "text": text}] if text else []
    return AIMessage(content=content, response_metadata=metadata)


def _opening_turn():
    return [HumanMessage(content="do the task", id="h1")]


def _refusal_events(events):
    return [payload for name, payload in events if name == "response_refused"]


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "text, category",
    [("", "reasoning_extraction"), ("I started, then", "cyber"), ("", None)],
    ids=["empty", "partial", "unstated"],
)
def test_a_refusal_event_carries_the_providers_category(mode, text, category, events, caplog):
    llm = _Capture([_refusal(text, category)])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    with caplog.at_level("WARNING"):
        _run(node, f"category-{mode}", mode, history=_opening_turn())
    refused = _refusal_events(events)
    assert len(refused) == 1
    assert refused[0]["category"] == category
    assert refused[0]["produced_output"] is bool(text)
    assert f"category={category or 'unstated'}" in caplog.text


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_a_refusal_swapped_to_the_fallback_keeps_its_category(mode, events, monkeypatch, caplog):
    monkeypatch.setattr(nodes_module, "_llm_candidate", lambda primary_llm, **kw: primary_llm)

    async def _swap(context):
        return {"action": "swap"}

    config = _anthropic_config()
    config.fallbacks = [LLMFallbackConfig(provider="anthropic", model="claude-sonnet-5-5")]
    config.fallback_decision_callback = _swap
    llm = _Capture([_refusal(), AIMessage(content="from the fallback")])
    node = create_agent_node(llm, "system prompt", config)
    with caplog.at_level("WARNING"):
        result = _run(node, f"swapped-{mode}", mode, history=_opening_turn())

    assert "from the fallback" in str(result["messages"][-1].content)
    refused = _refusal_events(events)
    assert [(p["swapped"], p["category"]) for p in refused] == [(True, "reasoning_extraction")]
    assert "empty provider refusal (category=reasoning_extraction)" in caplog.text


# --- the notice is for the reader, never for the model (2026-11-24) -----------
#
# Every ``reasoning_extraction`` refusal on Opus 5.5 was a request whose
# replayed history held one of these notices (37 of 270 such requests in
# eight days of proxy logs, 0 of 1,346 without one). Read back, it is the
# assistant talking about its own lost private reasoning.


def _thinking(signature: str) -> dict:
    return {"type": "thinking", "thinking": f"plan {signature}", "signature": signature}


def _every_notice() -> list[str]:
    return [
        tb._BINDING_RETRY_NOTICE,
        tb._SIGNATURE_STRIP_NOTICE,
        tb._prefix_drop_notice(1),
        tb._prefix_drop_notice(12),
        f"{tb._SIGNATURE_STRIP_NOTICE}\n\n{tb._prefix_drop_notice(3)}",
    ]


@pytest.mark.parametrize(
    "notice", _every_notice(), ids=["binding", "signature", "one", "many", "combined"]
)
def test_a_notice_is_removed_from_replayed_content(notice):
    answer = [_thinking("t"), {"type": "text", "text": "the answer"}]
    stored = tb.with_notice(AIMessage(content=list(answer)), notice).content
    assert stored[-1] == {"type": "text", "text": notice}
    before = [dict(block) for block in stored]
    assert tb.without_notices(stored) == (answer, 1)
    # The stored content is the caller's: only the returned copy differs.
    assert stored == before

    # A plain-text reply carries it as a last paragraph.
    stored = tb.with_notice(AIMessage(content="the answer"), notice).content
    assert tb.without_notices(stored) == ("the answer", 1)
    # Whitespace after the notice (a stream's trailing newline) changes nothing.
    assert tb.without_notices(f"the answer\n\n{notice}\n ") == ("the answer", 1)
    # A quiet completion keeps what the API produced: its thinking.
    quiet = tb.with_notice(AIMessage(content=[_thinking("t")]), notice).content
    assert tb.without_notices(quiet) == ([_thinking("t")], 1)
    # Stored history also holds replies whose answer and notice ended up in
    # ONE text block with nothing between them (4 of 31 sampled from the logs).
    merged = [_thinking("t"), {"type": "text", "text": f"the answer.{notice}", "index": 1}]
    assert tb.without_notices(merged) == (
        [_thinking("t"), {"type": "text", "text": "the answer.", "index": 1}],
        1,
    )


def _assistant_texts(messages) -> str:
    return "\n".join(str(m.content) for m in messages if m.type in ("ai", "AIMessageChunk"))


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("provider", ["anthropic", "openrouter"])
def test_the_model_is_never_sent_the_notice_the_user_was_shown(mode, provider, events):
    config = _anthropic_config()
    config.provider = provider
    llm = _Capture([_dropping(2), AIMessage(content="second answer")])
    node = create_agent_node(llm, "system prompt", config)
    history = _history()
    result = _run(node, f"reader-{provider}-{mode}", mode, history=history)

    # The user is told, and the stored message keeps saying so.
    stored = result["messages"][0]
    assert "2 earlier reasoning blocks" in str(stored.content)

    following = [*history, stored, HumanMessage(content="go on", id="h2")]
    _run(node, f"reader-{provider}-{mode}", mode, history=following)
    replayed = _assistant_texts(llm.requests[1])
    assert "answer" in replayed
    assert "reasoning" not in replayed
    # Only the outgoing copy changed: the thread still shows the note.
    assert "2 earlier reasoning blocks" in str(following[-2].content)


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_notices_already_in_a_threads_history_are_not_replayed_either(mode, events):
    # Threads that were refused before this change carry the note in stored
    # messages, some merged into the answer's own text block.
    notice = tb._prefix_drop_notice(34)
    history = [
        HumanMessage(content="first", id="h1"),
        AIMessage(
            content=[
                _thinking("a"),
                {"type": "text", "text": "Done."},
                {"type": "text", "text": notice},
            ],
            id="a1",
        ),
        HumanMessage(content="second", id="h2"),
        AIMessage(content=[_thinking("b"), {"type": "text", "text": f"All set.{notice}"}], id="a2"),
        HumanMessage(content="third", id="h3"),
    ]
    llm = _Capture([AIMessage(content="ok")])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    _run(node, f"legacy-{mode}", mode, history=history)

    sent = [m.content for m in llm.requests[0] if m.type == "ai"]
    assert sent == [
        [_thinking("a"), {"type": "text", "text": "Done."}],
        [_thinking("b"), {"type": "text", "text": "All set."}],
    ]
    assert notice in str(history[1].content) and notice in str(history[3].content)


# --- review fixes for the notice removal (2026-11-25) -------------------------


def test_only_a_trailing_notice_is_removed_and_nothing_else_is_touched():
    notice = tb._prefix_drop_notice(2)
    untouched = [
        # Quoted with more text after it (a thread discussing this very note).
        [{"type": "text", "text": f"{notice}\n\nThat is what the note said."}],
        f"The note said: {notice} Odd, isn't it?",
        # Similar words that are not the notice.
        [{"type": "text", "text": "_Note: some reasoning could not be reused._"}],
        [{"type": "text", "text": "no notice here  \n"}],
        "",
        None,
    ]
    for content in untouched:
        result, changed = tb.without_notices(content)
        assert result is content and changed == 0


def test_a_reply_that_was_only_the_notice_is_replayed_as_the_empty_turn_it_was():
    # A quiet completion after tool work stores no text; the notice attached to
    # it must not become the one thing the model reads back.
    notice = tb._prefix_drop_notice(3)
    quiet_list = tb.with_notice(AIMessage(content=[]), notice).content
    quiet_text = tb.with_notice(AIMessage(content=""), notice).content
    assert quiet_list == [{"type": "text", "text": notice}] and quiet_text == notice
    assert tb.without_notices(quiet_list) == ([], 1)
    assert tb.without_notices(quiet_text) == ("", 1)
    assert tb.without_notices([{"type": "text", "text": " \n"}, *quiet_list]) == ([], 1)


@pytest.mark.parametrize("quiet", [[], ""], ids=["blocks", "string"])
def test_a_quiet_completions_notice_never_reaches_the_wire(quiet, events):
    notice = tb._prefix_drop_notice(3)
    history = [
        HumanMessage(content="pulse", id="h1"),
        AIMessage(
            content=[_thinking("a"), {"type": "tool_use", "id": "c1", "name": "x", "input": {}}],
            tool_calls=[{"id": "c1", "name": "x", "args": {}}],
            id="a1",
        ),
        ToolMessage(content="sent", tool_call_id="c1", id="t1"),
        tb.with_notice(AIMessage(content=quiet, id="a2"), notice),
        HumanMessage(content="next", id="h2"),
    ]
    assert notice in str(history[3].content)
    llm = _Capture([AIMessage(content="ok")])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    _run(node, "quiet", "sync", history=history)
    replayed = llm.requests[0]

    assert "reasoning" not in _assistant_texts(replayed)
    # The real Anthropic wrapper turns that replay into a request with no trace
    # of the note and no empty assistant message.
    payload = _model()._get_request_payload([m for m in replayed if m.type != "system"])
    assert "private reasoning" not in json.dumps(payload["messages"])
    assert all(message["content"] for message in payload["messages"])
    # Exactly the request the same turn makes when no note was ever attached.
    plain = _Capture([AIMessage(content="ok")])
    node = create_agent_node(plain, "system prompt", _anthropic_config())
    untouched = [*history[:3], AIMessage(content=quiet, id="a2"), history[4]]
    _run(node, "quiet-plain", "sync", history=untouched)
    expected = _model()._get_request_payload([m for m in plain.requests[0] if m.type != "system"])
    assert payload["messages"] == expected["messages"]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_the_replayed_copy_keeps_everything_but_the_notice(mode, events):
    notice = tb._prefix_drop_notice(1)
    stored = AIMessage(
        content=[
            _thinking("a"),
            {"type": "text", "text": "Done."},
            {"type": "text", "text": notice},
        ],
        id="a1",
        response_metadata={"model_name": _OPUS, "id": "msg_1", "input_transformations": []},
        additional_kwargs={"kept": True},
    )
    history = [HumanMessage(content="first", id="h1"), stored, HumanMessage(content="go", id="h2")]
    llm = _Capture([AIMessage(content="ok")])
    node = create_agent_node(llm, "system prompt", _anthropic_config())
    _run(node, f"copy-{mode}", mode, history=history)
    sent = [m for m in llm.requests[0] if m.type == "ai"][0]
    assert sent is not stored
    assert sent.content == [_thinking("a"), {"type": "text", "text": "Done."}]
    assert (sent.id, sent.response_metadata, sent.additional_kwargs) == (
        "a1",
        stored.response_metadata,
        {"kept": True},
    )


def test_a_long_run_of_whitespace_costs_nothing():
    # A reply that degenerated into whitespace is stored and re-scanned on every
    # request. A pattern that may start on whitespace takes minutes here.
    import time

    notice = tb._prefix_drop_notice(2)
    cases = [
        "answer" + "\n" * 300_000 + "end",
        "answer" + " " * 300_000,
        ("_Note: nearly" + " " * 3_000) * 100,
        "answer" + "\n" * 300_000 + notice,
    ]
    started = time.perf_counter()
    results = [tb.without_notices(text) for text in cases]
    assert time.perf_counter() - started < 2.0
    assert [changed for _, changed in results] == [0, 0, 0, 1]
    assert results[3][0] == "answer"


def test_a_normal_stream_stop_carries_no_stop_details():
    from anthropic.types import RawMessageDeltaEvent

    event = _as_the_sdk_parses(
        RawMessageDeltaEvent,
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 5},
        },
    )
    chunk, _ = _model()._make_message_chunk_from_anthropic_event(
        event, stream_usage=True, coerce_content_to_string=False
    )
    assert chunk.response_metadata["stop_reason"] == "end_turn"
    assert "stop_details" not in chunk.response_metadata
