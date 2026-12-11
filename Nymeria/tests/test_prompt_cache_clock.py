"""Tests for the prompt-cache clock (cache-aware idle compaction).

The clock answers "until when is this thread's cached prompt prefix warm"
from what responses already report: the node's call-start stamp and the
provider's per-tier cache-write split. Anything short of proof must yield
no clock, because the caller times an irreversible compaction off it.
"""

from __future__ import annotations

import time

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from nymeria.core import cost_calc
from nymeria.core.prompt_cache_clock import (
    LLM_CALL_STARTED_AT_KEY,
    CacheClock,
    derive_cache_clock,
    llm_call_started_at,
)
from nymeria.vendor.react_agent.nodes import (
    _stamp_llm_call_started,
    create_agent_node,
)

T0 = 1_800_000_000.0


def _call(
    started: float | None,
    *,
    read: int = 0,
    write_5m: int | None = None,
    write_1h: int | None = None,
    unsplit_write: int = 0,
    prompt: int = 50_000,
    model: str | None = None,
) -> AIMessage:
    """One model call as langchain-anthropic reports it.

    ``write_5m``/``write_1h`` build the per-tier split (None leaves the keys
    out entirely, the shape of a route that names no tier); ``unsplit_write``
    is a write total with no split.
    """
    details: dict = {"cache_read": read}
    if write_5m is not None or write_1h is not None:
        details["cache_creation"] = 0
        details["ephemeral_5m_input_tokens"] = write_5m or 0
        details["ephemeral_1h_input_tokens"] = write_1h or 0
    elif unsplit_write:
        details["cache_creation"] = unsplit_write
    response_metadata: dict = {}
    if started is not None:
        response_metadata[LLM_CALL_STARTED_AT_KEY] = started
    if model is not None:
        response_metadata["model_name"] = model
    return AIMessage(
        content="ok",
        usage_metadata={
            "input_tokens": prompt,
            "output_tokens": 10,
            "total_tokens": prompt + 10,
            "input_token_details": details,
        },
        response_metadata=response_metadata,
    )


# --- the window itself --------------------------------------------------------


def test_one_hour_window_compacts_six_minutes_before_expiry():
    clock = CacheClock(anchor=T0, ttl_seconds=3600)
    assert clock.expires_at == T0 + 3600
    assert clock.compact_due_at == T0 + 54 * 60


def test_five_minute_window_keeps_a_full_minute_of_margin():
    # A tenth of 300 s would be 30 s, the same as one sweep interval.
    clock = CacheClock(anchor=T0, ttl_seconds=300)
    assert clock.compact_due_at == T0 + 240


# --- proof from the usage split ------------------------------------------------


def test_one_hour_write_proves_a_one_hour_window():
    clock = derive_cache_clock([HumanMessage(content="hi"), _call(T0, write_1h=20_000)])
    assert clock == CacheClock(anchor=T0, ttl_seconds=3600)


def test_five_minute_write_proves_a_five_minute_window():
    clock = derive_cache_clock([_call(T0, write_5m=20_000)])
    assert clock == CacheClock(anchor=T0, ttl_seconds=300)


def test_anchor_is_the_last_call_start_not_the_first():
    messages = [
        _call(T0, write_1h=20_000),
        ToolMessage(content="r", tool_call_id="c1"),
        _call(T0 + 90, read=20_000, write_1h=400),
    ]
    assert derive_cache_clock(messages) == CacheClock(anchor=T0 + 90, ttl_seconds=3600)


def test_pure_read_restarts_the_tier_already_proven():
    messages = [_call(T0, write_1h=20_000), _call(T0 + 600, read=20_000)]
    assert derive_cache_clock(messages) == CacheClock(anchor=T0 + 600, ttl_seconds=3600)


def test_mixed_tiers_in_one_response_take_the_shorter():
    clock = derive_cache_clock([_call(T0, write_5m=300, write_1h=20_000)])
    assert clock is not None and clock.ttl_seconds == 300


def test_short_tier_tail_on_a_long_tier_prefix_takes_the_shorter():
    # The prefix is only as warm as its shortest-lived part.
    messages = [
        _call(T0, write_1h=20_000),
        _call(T0 + 30, read=20_000, write_5m=500),
    ]
    clock = derive_cache_clock(messages)
    assert clock == CacheClock(anchor=T0 + 30, ttl_seconds=300)


def test_long_tier_tail_on_a_short_tier_prefix_stays_short():
    # The mirror case: the new tail landed on the one-hour tier, but the
    # prefix it extends was only ever proven for five minutes.
    messages = [
        _call(T0, write_5m=20_000),
        _call(T0 + 30, read=20_000, write_1h=500),
    ]
    clock = derive_cache_clock(messages)
    assert clock == CacheClock(anchor=T0 + 30, ttl_seconds=300)


def test_fresh_write_after_a_route_change_is_judged_alone():
    # A new model re-writes the whole prefix (nothing read): the old route's
    # tier says nothing about the new entry.
    messages = [_call(T0, write_5m=20_000), _call(T0 + 30, write_1h=20_000)]
    clock = derive_cache_clock(messages)
    assert clock == CacheClock(anchor=T0 + 30, ttl_seconds=3600)


def test_a_read_by_a_different_model_does_not_inherit_the_proof():
    # A mid-turn fallback answers on another model. A cache is per model:
    # its read hit ITS entry, whose tier nobody named, not the primary's.
    messages = [
        _call(T0, write_1h=20_000, model="claude-primary"),
        _call(T0 + 30, read=20_000, model="claude-fallback"),
    ]
    assert derive_cache_clock(messages) is None


def test_a_write_by_a_different_model_is_judged_alone():
    messages = [
        _call(T0, write_5m=20_000, model="claude-primary"),
        _call(T0 + 30, read=20_000, write_1h=500, model="claude-fallback"),
    ]
    # Not min(5m, 1h): the 5-minute proof was the other model's.
    assert derive_cache_clock(messages) == CacheClock(anchor=T0 + 30, ttl_seconds=3600)


def test_the_same_model_throughout_keeps_the_proof():
    messages = [
        _call(T0, write_1h=20_000, model="claude-primary"),
        _call(T0 + 30, read=20_000, model="claude-primary"),
    ]
    assert derive_cache_clock(messages) == CacheClock(anchor=T0 + 30, ttl_seconds=3600)


# --- no proof, no clock ---------------------------------------------------------


def test_read_with_no_tier_ever_named_is_unknown():
    # An automatic cache (OpenAI-style): hits are reported, lifetimes are not.
    assert derive_cache_clock([_call(T0, read=20_000)]) is None


def test_write_with_no_tier_named_is_unknown():
    assert derive_cache_clock([_call(T0, unsplit_write=20_000)]) is None


def test_unnamed_write_drops_an_earlier_proof():
    messages = [_call(T0, write_1h=20_000), _call(T0 + 30, read=20_000, unsplit_write=500)]
    assert derive_cache_clock(messages) is None


def test_last_call_without_cache_activity_is_unknown():
    messages = [_call(T0, write_1h=20_000), _call(T0 + 30)]
    assert derive_cache_clock(messages) is None


def test_read_after_the_window_lapsed_proves_nothing():
    # 301 s after a 5-minute write the entry is gone; a call that still
    # reports a read cannot be reading the entry this clock knew about.
    messages = [_call(T0, write_5m=20_000), _call(T0 + 301, read=20_000)]
    assert derive_cache_clock(messages) is None


def test_read_just_inside_the_window_keeps_it():
    messages = [_call(T0, write_5m=20_000), _call(T0 + 299, read=20_000)]
    assert derive_cache_clock(messages) == CacheClock(anchor=T0 + 299, ttl_seconds=300)


def test_real_call_without_a_start_stamp_is_unknown():
    # A message from before the stamp shipped: usage, but no time to anchor on.
    assert derive_cache_clock([_call(None, write_1h=20_000)]) is None


def test_unstamped_call_drops_an_earlier_proof():
    messages = [_call(T0, write_1h=20_000), _call(None, read=20_000)]
    assert derive_cache_clock(messages) is None


def test_framework_built_messages_are_not_model_calls():
    # The resume tail's synthetic memory_read AIMessage and notices carry
    # neither usage nor a stamp; they must not erase a proven window.
    synthetic = AIMessage(content="", tool_calls=[{"name": "memory_read", "args": {}, "id": "m1"}])
    messages = [_call(T0, write_1h=20_000), synthetic, ToolMessage(content="m", tool_call_id="m1")]
    assert derive_cache_clock(messages) == CacheClock(anchor=T0, ttl_seconds=3600)


def test_thread_with_no_model_calls_has_no_clock():
    assert derive_cache_clock([]) is None
    assert derive_cache_clock([HumanMessage(content="hi")]) is None


# --- the tier split reader -------------------------------------------------------


def test_tier_split_reads_langchain_details():
    assert cost_calc.cache_write_tier_split(_call(T0, write_1h=7)) == (0, 7)
    assert cost_calc.cache_write_tier_split(_call(T0, write_5m=3, write_1h=7)) == (3, 7)


def test_tier_split_reads_the_raw_anthropic_object():
    msg = AIMessage(
        content="ok",
        response_metadata={
            "usage": {
                "cache_creation_input_tokens": 9,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": 9,
                    "ephemeral_1h_input_tokens": 0,
                },
            }
        },
    )
    assert cost_calc.cache_write_tier_split(msg) == (9, 0)


def test_tier_split_is_none_when_the_provider_named_no_tier():
    assert cost_calc.cache_write_tier_split(_call(T0, unsplit_write=500)) is None
    assert cost_calc.cache_write_tier_split(_call(T0, read=500)) is None
    assert cost_calc.cache_write_tier_split(AIMessage(content="ok")) is None


# --- the node's call-start stamp -------------------------------------------------


def test_stamp_helper_writes_wall_clock_seconds():
    msg = AIMessage(content="ok")
    _stamp_llm_call_started(msg, T0 + 0.12345)
    assert llm_call_started_at(msg) == T0 + 0.123


def test_stamp_helper_never_raises_on_odd_responses():
    _stamp_llm_call_started(None, T0)
    _stamp_llm_call_started(object(), T0)


def test_started_at_rejects_non_numbers():
    for bad in (True, "1800000000", None, 0, -5):
        msg = AIMessage(content="ok", response_metadata={LLM_CALL_STARTED_AT_KEY: bad})
        assert llm_call_started_at(msg) is None


class _FakeSyncLLM:
    def invoke(self, _messages):
        return AIMessage(content="ok")


class _FakeStreamLLM:
    async def astream(self, _messages):
        yield AIMessageChunk(content="he")
        yield AIMessageChunk(content="llo")


def _state():
    return {"messages": [HumanMessage(content="hi")]}


def test_sync_agent_node_stamps_the_call_start():
    node = create_agent_node(_FakeSyncLLM(), "system prompt")
    before = time.time()
    result = node.invoke(_state(), {"configurable": {"thread_id": "t1"}})
    after = time.time()

    started = llm_call_started_at(result["messages"][0])
    assert started is not None
    # Rounded to the millisecond, hence the tolerance.
    assert before - 0.001 <= started <= after + 0.001


@pytest.mark.asyncio
async def test_stream_agent_node_stamps_the_call_start():
    node = create_agent_node(_FakeStreamLLM(), "system prompt")
    before = time.time()
    result = await node.ainvoke(_state(), {"configurable": {"thread_id": "t1"}})
    after = time.time()

    message = result["messages"][0]
    assert message.content == "hello"
    started = llm_call_started_at(message)
    assert started is not None
    assert before - 0.001 <= started <= after + 0.001


# --- the tier on a STREAMED response ---------------------------------------
#
# The wire shapes below were captured from the Claude route on 2026-12-11.
# A streamed response names the cache tier ONLY in its opening
# ``message_start`` event; the closing ``message_delta`` repeats the totals
# without the split, and langchain-anthropic takes its usage from that
# closing event alone. Every real chat turn streams, so a reader fed only by
# langchain's usage never sees a tier on the path that matters.


def _streamed_message(start_usage: dict, delta_usage: dict) -> AIMessage:
    """What the agent node ends up with: the real converter over real SDK
    events, chunks summed the way a stream is."""
    from anthropic.types import Message, RawMessageDeltaEvent, RawMessageStartEvent
    from langchain_anthropic import ChatAnthropic

    from nymeria.vendor.react_agent.config import LLMConfig
    from nymeria.vendor.react_agent.providers import (
        _anthropic_chat_model_class_for_config,
    )

    config = LLMConfig(
        provider="anthropic", model="claude-x", base_url="http://cli-proxy-api:8317"
    )
    model = _anthropic_chat_model_class_for_config(ChatAnthropic, config)(
        model="claude-x", api_key="sk-test", anthropic_api_url="http://cli-proxy-api:8317"
    )
    start = RawMessageStartEvent(
        type="message_start",
        message=Message.model_validate(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-x",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": start_usage,
            }
        ),
    )
    delta = RawMessageDeltaEvent.model_validate(
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": delta_usage,
        }
    )
    total = None
    for event in (start, delta):
        chunk, _ = model._make_message_chunk_from_anthropic_event(
            event, stream_usage=True, coerce_content_to_string=False
        )
        total = chunk if total is None else total + chunk
    assert isinstance(total, AIMessageChunk)
    return AIMessage(
        content="ok",
        usage_metadata=total.usage_metadata,
        response_metadata=dict(total.response_metadata),
    )


_WIRE_1H_START = {
    "input_tokens": 3,
    "cache_creation_input_tokens": 15795,
    "cache_read_input_tokens": 0,
    "cache_creation": {
        "ephemeral_5m_input_tokens": 0,
        "ephemeral_1h_input_tokens": 15795,
    },
    "output_tokens": 1,
}
_WIRE_1H_DELTA = {
    "input_tokens": 3,
    "cache_creation_input_tokens": 15795,
    "cache_read_input_tokens": 0,
    "output_tokens": 4,
}


def test_a_streamed_one_hour_write_keeps_its_tier():
    msg = _streamed_message(_WIRE_1H_START, _WIRE_1H_DELTA)
    assert cost_calc.cache_write_tier_split(msg) == (0, 15795)
    usage = cost_calc.parse_usage_from_message(msg, "anthropic")
    assert (usage.cache_write_5m_tokens, usage.cache_write_1h_tokens) == (0, 15795)
    # The totals still come from the closing event, unchanged.
    assert (usage.prompt_tokens, usage.completion_tokens) == (15798, 4)


def test_a_streamed_five_minute_write_keeps_its_tier():
    start = dict(
        _WIRE_1H_START,
        cache_creation={
            "ephemeral_5m_input_tokens": 15795,
            "ephemeral_1h_input_tokens": 0,
        },
    )
    msg = _streamed_message(start, _WIRE_1H_DELTA)
    assert cost_calc.cache_write_tier_split(msg) == (15795, 0)
    usage = cost_calc.parse_usage_from_message(msg, "anthropic")
    assert (usage.cache_write_5m_tokens, usage.cache_write_1h_tokens) == (15795, 0)


def test_a_streamed_turn_yields_a_cache_clock():
    # End to end for the experimental mode: stream -> stamp -> fold.
    msg = _streamed_message(_WIRE_1H_START, _WIRE_1H_DELTA)
    msg.response_metadata[LLM_CALL_STARTED_AT_KEY] = 1_000.0
    clock = derive_cache_clock([HumanMessage(content="hi"), msg])
    assert clock == CacheClock(anchor=1_000.0, ttl_seconds=3600)


def test_a_streamed_response_that_names_no_tier_proves_none():
    # A provider (or proxy) that reports the write without the split.
    start = {k: v for k, v in _WIRE_1H_START.items() if k != "cache_creation"}
    msg = _streamed_message(start, _WIRE_1H_DELTA)
    assert "cache_creation" not in msg.response_metadata
    assert cost_calc.cache_write_tier_split(msg) is None
    usage = cost_calc.parse_usage_from_message(msg, "anthropic")
    # Unsplit writes stay in the 5m pricing bucket, as before.
    assert (usage.cache_write_5m_tokens, usage.cache_write_1h_tokens) == (15795, 0)


def test_a_streamed_pure_read_carries_no_write_tier():
    start = dict(
        _WIRE_1H_START,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=15795,
        cache_creation={"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0},
    )
    delta = dict(_WIRE_1H_DELTA, cache_creation_input_tokens=0, cache_read_input_tokens=15795)
    msg = _streamed_message(start, delta)
    assert "cache_creation" not in msg.response_metadata
    usage = cost_calc.parse_usage_from_message(msg, "anthropic")
    assert (usage.cached_tokens, usage.cache_write_5m_tokens, usage.cache_write_1h_tokens) == (
        15795, 0, 0,
    )
