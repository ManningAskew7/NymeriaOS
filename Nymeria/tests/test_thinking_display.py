"""Thinking display mode: "summarized" (default) versus "updates".

On the Claude models that write progress updates, a note written for the user
between tool calls comes back as a thinking block holding a summary. Under
``thinking.display: "summarized"`` it cannot be told from reasoning; under
``"updates"`` reasoning blocks arrive empty and any thinking block with text
IS such a note. These tests follow one note from the request, through the
stamp the provider leaves on the response, to the live stream, the stored
history and the chat-app consumer.
"""

from __future__ import annotations

import asyncio
import json
import warnings
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage

from nymeria.core.agent_history import format_conversation_history
from nymeria.triggers.sse_consumer import UPDATE_NOTE_LABEL, dispatch_event
from nymeria.vendor.react_agent.cliproxy import CLIPROXY_ANTHROPIC_BETA_HEADER
from nymeria.vendor.react_agent.config import LLMConfig
from nymeria.vendor.react_agent.providers import (
    THINKING_DISPLAY_UPDATES_BETA,
    create_llm,
    resolve_thinking_display,
    thinking_display_updates_supported,
)

from test_agent_streaming import _collect_processor_events  # type: ignore[import-not-found]

CLIPROXY_URL = "http://cli-proxy-api:8317"


def _llm(**overrides: Any) -> Any:
    values: Dict[str, Any] = dict(
        provider="anthropic",
        model="claude-fable-5-2",
        api_key="test-key",
        temperature=None,
    )
    values.update(overrides)
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="Parameters .* should be specified explicitly",
            category=UserWarning,
        )
        return create_llm(LLMConfig(**values))


def _beta_header(llm: Any) -> str:
    headers = llm.default_headers or {}
    return next((v for k, v in headers.items() if k.lower() == "anthropic-beta"), "")


# --- the request -----------------------------------------------------------------


def test_updates_on_the_anthropic_api_sends_the_display_value_and_its_beta():
    llm = _llm(thinking_display="updates")

    payload = llm._get_request_payload([HumanMessage("hi")])

    assert payload["thinking"] == {"type": "adaptive", "display": "updates"}
    assert THINKING_DISPLAY_UPDATES_BETA in payload["betas"]


def test_updates_through_cliproxy_rides_the_beta_header_beside_the_existing_betas():
    llm = _llm(thinking_display="updates", base_url=CLIPROXY_URL)

    assert llm.thinking == {"type": "adaptive", "display": "updates"}
    assert _beta_header(llm) == (
        CLIPROXY_ANTHROPIC_BETA_HEADER + "," + THINKING_DISPLAY_UPDATES_BETA
    )
    # The proxy route never takes the payload beta: it would move the request
    # onto the SDK's beta endpoint, which is not the measured path.
    assert not llm.betas


@pytest.mark.parametrize("requested", [None, "", "summarized", "SUMMARIZED", "bogus"])
def test_summarized_requests_are_unchanged(requested):
    direct = _llm(thinking_display=requested)
    proxied = _llm(thinking_display=requested, base_url=CLIPROXY_URL)

    assert direct.thinking == {"type": "adaptive", "display": "summarized"}
    assert not direct.betas
    assert "betas" not in direct._get_request_payload([HumanMessage("hi")])
    assert proxied.thinking == {"type": "adaptive", "display": "summarized"}
    assert _beta_header(proxied) == CLIPROXY_ANTHROPIC_BETA_HEADER


@pytest.mark.parametrize("requested", [None, "updates"])
@pytest.mark.parametrize(
    ("model", "kind"),
    [
        ("claude-opus-4-6", "adaptive"),
        ("claude-sonnet-4-6", "adaptive"),
        ("claude-opus-4-5-20251101", "enabled"),
        ("claude-haiku-4-5-20251001", "enabled"),
    ],
)
def test_cliproxy_always_gets_a_display_value_so_it_does_not_redact(
    model, kind, requested
):
    # The proxy adds the redact-thinking beta to any thinking request that
    # names no display, and every thinking block then comes back blank.
    llm = _llm(
        model=model,
        base_url=CLIPROXY_URL,
        extended_thinking=True,
        reasoning_effort="medium",
        thinking_display=requested,
    )

    sent = llm._get_request_payload([HumanMessage("hi")])["thinking"]
    assert sent["type"] == kind
    assert sent["display"] == "summarized"
    # The beta that only "updates" needs stays off a model that has no updates.
    assert _beta_header(llm) == CLIPROXY_ANTHROPIC_BETA_HEADER


@pytest.mark.parametrize("base_url", [None, "https://gateway.example/anthropic"])
@pytest.mark.parametrize("model", ["claude-opus-4-6", "claude-haiku-4-5-20251001"])
def test_older_models_send_no_display_value_off_the_proxy(model, base_url):
    # They show summaries by default, and a gateway that does not know the
    # field may reject the whole request.
    llm = _llm(
        model=model, base_url=base_url, extended_thinking=True, reasoning_effort="medium"
    )

    assert "display" not in llm._get_request_payload([HumanMessage("hi")])["thinking"]


def test_effort_off_through_cliproxy_still_sends_no_thinking():
    llm = _llm(
        model="claude-opus-4-6",
        base_url=CLIPROXY_URL,
        extended_thinking=True,
        reasoning_effort="off",
    )

    assert "thinking" not in llm._get_request_payload([HumanMessage("hi")])


@pytest.mark.parametrize(
    "model",
    ["claude-opus-4-8", "claude-opus-5", "claude-haiku-5-5", "claude-mythos-5"],
)
def test_a_model_without_progress_updates_stays_on_summarized(model):
    # The value would change nothing the user could see, and an unrecognised
    # value or beta fails the whole request.
    llm = _llm(
        model=model,
        thinking_display="updates",
        base_url=CLIPROXY_URL,
        extended_thinking=True,
    )

    assert llm.thinking == {"type": "adaptive", "display": "summarized"}
    assert THINKING_DISPLAY_UPDATES_BETA not in _beta_header(llm)
    assert not llm.betas


def test_an_unmeasured_gateway_stays_on_summarized():
    llm = _llm(thinking_display="updates", base_url="https://gateway.example/anthropic")

    assert llm.thinking == {"type": "adaptive", "display": "summarized"}
    assert not llm.betas
    assert THINKING_DISPLAY_UPDATES_BETA not in _beta_header(llm)


@pytest.mark.parametrize(
    ("provider", "model", "base_url", "expected"),
    [
        ("anthropic", "claude-fable-5-2", None, True),
        ("anthropic", "claude-sonnet-5-5", "https://api.anthropic.com", True),
        ("anthropic", "claude-opus-5-5", CLIPROXY_URL, True),
        ("anthropic", "claude-fable-5-2", "http://127.0.0.1:8317", True),
        # A capable model on a route nobody measured.
        ("anthropic", "claude-fable-5-2", "https://litellm.internal/v1", False),
        ("openrouter", "anthropic/claude-fable-5.2", None, False),
        ("bedrock", "us.anthropic.claude-opus-5-5-v1:0", None, False),
        # The proxy URL through a factory that never sends the value: a
        # Claude model on CLIProxy's OpenAI-compatible endpoint.
        ("openai", "claude-opus-5-5", CLIPROXY_URL + "/v1", False),
        ("custom", "claude-fable-5-2", "http://127.0.0.1:8317/v1", False),
        # A supported route, a model that writes no updates.
        ("anthropic", "claude-opus-4-8", None, False),
        ("anthropic", "claude-haiku-5-5", CLIPROXY_URL, False),
        # Not Claude at all.
        ("openai", "gpt-5.5", None, False),
        ("google", "gemini-3-pro", None, False),
        ("", "", None, False),
    ],
)
def test_updates_is_supported_only_on_a_measured_route_with_a_capable_model(
    provider, model, base_url, expected
):
    assert thinking_display_updates_supported(provider, model, base_url) is expected


def test_the_resolved_display_is_what_the_factory_sends():
    config = LLMConfig(
        provider="anthropic", model="claude-fable-5-2", thinking_display="updates"
    )
    unsupported = LLMConfig(
        provider="openai", model="gpt-5.5", thinking_display="updates"
    )

    assert resolve_thinking_display(config) == "updates"
    assert resolve_thinking_display(unsupported) == "summarized"


# --- the stamp on the response ---------------------------------------------------


def _message_start_chunk(llm: Any) -> Any:
    from anthropic.types import Message, RawMessageStartEvent

    message = Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-fable-5-2",
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 0},
        }
    )
    event = RawMessageStartEvent(type="message_start", message=message)
    chunk, _ = llm._make_message_chunk_from_anthropic_event(
        event, stream_usage=True, coerce_content_to_string=False
    )
    return chunk


def test_a_response_requested_under_updates_is_stamped_on_its_opening_chunk():
    chunk = _message_start_chunk(_llm(thinking_display="updates", base_url=CLIPROXY_URL))

    assert chunk.response_metadata["thinking_display"] == "updates"


def test_a_summarized_response_carries_no_stamp():
    chunk = _message_start_chunk(_llm(base_url=CLIPROXY_URL))

    assert "thinking_display" not in chunk.response_metadata


def test_the_stamp_survives_the_merge_into_the_stored_message_and_blocks_are_untouched():
    opening = _message_start_chunk(_llm(thinking_display="updates"))
    note = {
        "type": "thinking",
        "thinking": "Found the ticket; checking the region next.",
        "signature": "sig-abc",
        "index": 0,
    }
    merged = opening + AIMessageChunk(content=[note])

    assert merged.response_metadata["thinking_display"] == "updates"
    # Passback depends on the block going back exactly as it arrived.
    assert merged.content == [note]


def test_a_non_streamed_response_is_stamped_too():
    from anthropic.types import Message

    data = Message.model_validate(
        {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": "claude-fable-5-2",
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    )
    updates = _llm(thinking_display="updates")._format_output(data)
    summarized = _llm()._format_output(data)

    assert (
        updates.generations[0].message.response_metadata["thinking_display"]
        == "updates"
    )
    assert "thinking_display" not in summarized.generations[0].message.response_metadata


# --- the live stream -------------------------------------------------------------


def _stream_chunk(content: Any, **metadata: Any) -> Dict[str, Any]:
    return {
        "event": "on_chat_model_stream",
        "run_id": "model-1",
        "data": {
            "chunk": SimpleNamespace(
                tool_call_chunks=[],
                content=content,
                additional_kwargs={},
                response_metadata=metadata,
            )
        },
    }


def _thinking_events(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    chunks, _parts, _graph = _collect_processor_events(events)
    return [chunk for chunk in chunks if chunk.get("type") == "thinking"]


def test_a_note_streamed_under_updates_reaches_clients_marked_as_an_update():
    events = _thinking_events([
        {"event": "on_chat_model_start", "run_id": "model-1"},
        _stream_chunk([], thinking_display="updates"),
        # A reasoning block: empty under "updates", so clients learn that the
        # model is thinking, unmarked, and get no text to show.
        _stream_chunk([{"type": "thinking", "thinking": "", "index": 0}]),
        _stream_chunk([{"type": "thinking", "thinking": "Found the ticket; ", "index": 1}]),
        _stream_chunk([{"type": "thinking", "thinking": "region next.", "index": 1}]),
        {
            "event": "on_chat_model_end",
            "run_id": "model-1",
            "data": {"output": AIMessage(content="")},
        },
    ])

    assert events == [
        {"type": "thinking", "content": ""},
        {"type": "thinking", "content": "Found the ticket; ", "update": True},
        {"type": "thinking", "content": "region next.", "update": True},
    ]


def test_summarized_thinking_streams_exactly_as_before():
    events = _thinking_events([
        {"event": "on_chat_model_start", "run_id": "model-1"},
        _stream_chunk([]),
        _stream_chunk([{"type": "thinking", "thinking": "weighing options", "index": 0}]),
    ])

    assert events == [{"type": "thinking", "content": "weighing options"}]


def test_the_mark_ends_with_the_call_that_asked_for_updates():
    # A fallback can move the next call of the same turn to another model,
    # whose thinking blocks are reasoning.
    events = _thinking_events([
        {"event": "on_chat_model_start", "run_id": "model-1"},
        _stream_chunk([], thinking_display="updates"),
        _stream_chunk([{"type": "thinking", "thinking": "a note", "index": 0}]),
        {
            "event": "on_chat_model_end",
            "run_id": "model-1",
            "data": {"output": AIMessage(content="")},
        },
        {"event": "on_chat_model_start", "run_id": "model-2"},
        _stream_chunk([]),
        _stream_chunk([{"type": "thinking", "thinking": "reasoning", "index": 0}]),
    ])

    assert events == [
        {"type": "thinking", "content": "a note", "update": True},
        {"type": "thinking", "content": "reasoning"},
    ]


# --- history ---------------------------------------------------------------------


def _steps(messages: List[Any]) -> List[Dict[str, Any]]:
    history = format_conversation_history(
        messages,
        thread_id="t",
        timestamp_map={},
        clean_tool_result=lambda value: value,
        extract_workspace_artifacts=lambda _value: [],
    )
    return history[1]["steps"]


def _tool_round(*, stamped: bool) -> List[Any]:
    metadata = {"thinking_display": "updates"} if stamped else {}
    return [
        HumanMessage(content="Run the check", id="u1"),
        AIMessage(
            content=[
                {"type": "thinking", "thinking": "", "signature": "sig-reasoning"},
                {
                    "type": "thinking",
                    "thinking": "Found the ticket; checking the region next.",
                    "signature": "sig-note",
                },
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "lookup_region",
                    "input": {"ticket": "T-1"},
                },
            ],
            tool_calls=[
                {"id": "toolu_1", "name": "lookup_region", "args": {"ticket": "T-1"}}
            ],
            response_metadata=metadata,
            id="a1",
        ),
        ToolMessage(content="eu-west", tool_call_id="toolu_1"),
        AIMessage(content="Region is eu-west.", id="a2"),
    ]


def test_a_reloaded_thread_shows_the_note_as_an_update_and_nothing_for_empty_reasoning():
    steps = _steps(_tool_round(stamped=True))

    assert steps[0] == {
        "type": "thinking",
        "content": "Found the ticket; checking the region next.",
        "update": True,
    }
    assert [step["type"] for step in steps] == ["thinking", "tool_call", "response"]


def test_a_reloaded_summarized_thread_shows_thinking_as_before():
    steps = _steps(_tool_round(stamped=False))

    assert steps[0] == {
        "type": "thinking",
        "content": "Found the ticket; checking the region next.",
    }


def test_an_update_on_a_message_with_no_tool_call_is_marked_too():
    # The interrupted-response placeholder arrives this way: a lone thinking
    # block on a message that stops without calling a tool.
    steps = _steps([
        HumanMessage(content="Hi", id="u1"),
        AIMessage(
            content=[
                {
                    "type": "thinking",
                    "thinking": "This part of the response was interrupted.",
                    "signature": "sig",
                },
                {"type": "text", "text": "Partial answer."},
            ],
            response_metadata={"thinking_display": "updates"},
            id="a1",
        ),
    ])

    assert steps == [
        {
            "type": "thinking",
            "content": "This part of the response was interrupted.",
            "update": True,
        },
        {"type": "response", "content": "Partial answer."},
    ]


def test_a_note_in_the_final_message_after_a_tool_call_reloads_as_an_update():
    messages = _tool_round(stamped=True)[:3] + [
        AIMessage(
            content=[
                {"type": "thinking", "thinking": "Region confirmed.", "signature": "s"},
                {"type": "text", "text": "Region is eu-west."},
            ],
            response_metadata={"thinking_display": "updates"},
            id="a2",
        ),
    ]

    steps = _steps(messages)

    assert steps[-2:] == [
        {"type": "thinking", "content": "Region confirmed.", "update": True},
        {"type": "response", "content": "Region is eu-west."},
    ]


def _history_entry(messages: List[Any]) -> Dict[str, Any]:
    return format_conversation_history(
        messages,
        thread_id="t",
        timestamp_map={},
        clean_tool_result=lambda value: value,
        extract_workspace_artifacts=lambda _value: [],
    )[1]


def test_the_legacy_reasoning_field_leaves_updates_out():
    # ``intermediate_content`` is the turn's reasoning; a note is not reasoning.
    assert _history_entry(_tool_round(stamped=True))["intermediate_content"] is None
    assert _history_entry(_tool_round(stamped=False))["intermediate_content"] == (
        "Found the ticket; checking the region next."
    )


def test_a_stamped_message_goes_back_to_the_api_with_its_thinking_blocks_untouched():
    # Passback: the model only sees the full note it wrote if the block (and
    # its signature) returns exactly as it came. The stamp is Nymeria's own
    # bookkeeping and must not leak into the request.
    llm = _llm(thinking_display="updates")
    stored = _tool_round(stamped=True)[:3]

    payload = llm._get_request_payload(stored)

    assistant = payload["messages"][1]
    assert assistant["role"] == "assistant"
    assert assistant["content"][:2] == [
        {"type": "thinking", "thinking": "", "signature": "sig-reasoning"},
        {
            "type": "thinking",
            "thinking": "Found the ticket; checking the region next.",
            "signature": "sig-note",
        },
    ]
    assert "thinking_display" not in json.dumps(payload["messages"])
    assert payload["thinking"]["display"] == "updates"


# --- chat apps -------------------------------------------------------------------


class _ChatHandler:
    """What a bot does with a stream: text chunks, and a typing signal."""

    def __init__(self) -> None:
        self.text: List[str] = []
        self.typing = 0
        self.tool_calls = 0

    async def flush_text(self, final: bool = False) -> None: ...

    async def on_thinking(self) -> None:
        self.typing += 1

    async def on_response_chunk(self, content: str) -> None:
        self.text.append(content)

    async def on_tool_call(self, name: str, args: Any, call_id: str, count: int) -> None:
        self.tool_calls += 1

    async def on_done(self, *args: Any, **kwargs: Any) -> None: ...


def _dispatch_all(events: List[Dict[str, Any]]) -> _ChatHandler:
    handler = _ChatHandler()

    async def run() -> None:
        count = 0
        for event in events:
            count = await dispatch_event(event, handler, count)

    asyncio.run(run())
    return handler


def _update(content: str) -> Dict[str, Any]:
    return {"type": "thinking", "content": content, "update": True}


def _tool_call(call_id: str) -> Dict[str, Any]:
    return {"type": "tool_call", "name": "lookup", "arguments": {}, "id": call_id}


def test_a_chat_app_receives_an_update_as_text_labelled_once_as_a_summary():
    handler = _dispatch_all([_update("Found the ticket; "), _update("region next.")])

    assert "".join(handler.text) == (
        UPDATE_NOTE_LABEL + "Found the ticket; region next."
    )
    assert "summary" in UPDATE_NOTE_LABEL.lower()
    # It is delivered, not treated as reasoning to drop.
    assert handler.typing == 0


def test_each_note_of_a_turn_gets_its_own_label():
    handler = _dispatch_all([
        _update("First note."),
        {"type": "tool_call_delta"},
        _tool_call("c1"),
        _update("Second note."),
    ])

    # Two paragraphs: a bot that hides tool calls keeps both in one message.
    assert "".join(handler.text) == (
        UPDATE_NOTE_LABEL + "First note.\n\n" + UPDATE_NOTE_LABEL + "Second note."
    )
    assert handler.tool_calls == 1


def test_the_reply_after_a_note_and_a_tool_call_is_not_read_as_part_of_the_summary():
    # Discord with tool calls hidden: note, tool call and answer are one message.
    handler = _dispatch_all([
        _update("Checking the logs."),
        _tool_call("c1"),
        {"type": "response", "content": "The logs show "},
        {"type": "response", "content": "a timeout."},
    ])

    assert "".join(handler.text) == (
        UPDATE_NOTE_LABEL + "Checking the logs.\n\nThe logs show a timeout."
    )
    # The break rides on the reply's first chunk. Sent alone it would reach a
    # bot that has already flushed the note as a whitespace-only message.
    assert all(chunk.strip() for chunk in handler.text)


def test_a_note_after_the_models_own_text_starts_its_own_paragraph():
    handler = _dispatch_all([
        {"type": "response", "content": "Starting."},
        _update("Ticket in "),
        _update("hand."),
    ])

    assert "".join(handler.text) == (
        "Starting.\n\n" + UPDATE_NOTE_LABEL + "Ticket in hand."
    )


def test_a_new_turn_on_the_same_handler_starts_without_a_leading_blank_line():
    handler = _dispatch_all([
        _update("A note."),
        {"type": "done"},
        {"type": "turn_started"},
        {"type": "response", "content": "Next answer."},
    ])

    assert handler.text == [UPDATE_NOTE_LABEL + "A note.", "Next answer."]


def test_a_chat_app_shows_the_unsupported_notice_as_the_replys_opening_paragraph():
    # The backend says it once per thread and model, on whichever surface
    # runs the turn: a bot that dropped it would use that once up unseen.
    # No flush of its own: ending the first message early costs Telegram its
    # Stop button for the turn.
    class Recording(_ChatHandler):
        async def flush_text(self, final: bool = False) -> None:
            self.text.append("<flush>")

    handler = Recording()
    sentence = "Updates are not supported for claude-fable-5-2, continuing in summarized reasoning mode."

    async def run() -> None:
        count = 0
        for event in (
            {"type": "thinking_display_unsupported", "model": "claude-fable-5-2", "content": sentence},
            {"type": "response", "content": "Hi."},
        ):
            count = await dispatch_event(event, handler, count)

    asyncio.run(run())

    assert handler.text == [sentence + "\n\n", "Hi."]


def test_the_models_own_text_after_a_note_starts_a_new_paragraph():
    handler = _dispatch_all([
        _update("A note."),
        {"type": "response", "content": "Final answer."},
        {"type": "response", "content": " More."},
    ])

    assert "".join(handler.text) == (
        UPDATE_NOTE_LABEL + "A note.\n\nFinal answer. More."
    )


def test_reasoning_is_still_dropped_on_chat_apps():
    handler = _dispatch_all([
        {"type": "thinking", "content": "private reasoning"},
        {"type": "thinking", "content": "", "update": True},
    ])

    assert handler.text == []
    assert handler.typing == 1


def test_a_plain_text_note_between_tool_calls_reaches_a_chat_app_unlabelled():
    # The "summarized" mode case the 200-character prompt cap produces: the
    # note is ordinary text and is delivered as the model wrote it.
    handler = _dispatch_all([
        {"type": "response", "content": "Checking the region next."},
        _tool_call("c1"),
    ])

    assert handler.text == ["Checking the region next."]


# --- the setting and the thread override -----------------------------------------


class _Settings:
    llm_provider = "anthropic"
    llm_model = "claude-fable-5-2"
    llm_fallback_models = ""
    llm_temperature = 1.0
    llm_max_tokens = None
    llm_top_p = None
    llm_top_k = None
    llm_frequency_penalty = None
    llm_presence_penalty = None
    llm_reasoning_effort = None
    llm_extended_thinking = False
    llm_thinking_display = "summarized"
    llm_use_model_defaults = False
    llm_base_url = None
    llm_context_length = None
    llm_ollama_num_ctx = None
    llm_provider_route = None
    openai_api_mode = None
    llm_stream_max_retries = 2
    llm_stream_retry_initial_delay = 1.0
    llm_stream_retry_max_delay = 8.0
    llm_fallback_hold_seconds = 7200
    anthropic_api_key = "anthropic-key"
    anthropic_direct_api_key = "anthropic-direct-key"

    def get_api_key_for_provider(self) -> str:
        return "generic-provider-key"


def _resolved_display(*, global_display: str, thread_display: Any = "absent") -> Any:
    from nymeria.core.agent import NymeriaAgent
    from nymeria.core.thread_config import ThreadConfig, ThreadLLMConfig

    with patch.object(NymeriaAgent, "__init__", lambda self: None):
        agent = NymeriaAgent()
    settings = _Settings()
    settings.llm_thinking_display = global_display
    agent.settings = settings
    manager = MagicMock()
    manager.get_config.return_value = (
        None
        if thread_display == "absent"
        else ThreadConfig(
            thread_id="thread-1",
            llm_config=ThreadLLMConfig(thinking_display=thread_display),
        )
    )
    agent.thread_config_manager = manager
    return agent._get_llm_config_for_thread("thread-1").thinking_display


def test_a_thread_override_wins_over_the_global_setting():
    assert _resolved_display(global_display="summarized", thread_display="updates") == "updates"
    assert _resolved_display(global_display="updates", thread_display="summarized") == "summarized"


@pytest.mark.parametrize("cleared", ["absent", None, ""])
def test_a_thread_without_an_override_inherits_the_global_setting(cleared):
    assert _resolved_display(global_display="updates", thread_display=cleared) == "updates"
    assert _resolved_display(global_display="summarized", thread_display=cleared) == "summarized"


def test_an_unknown_value_in_a_stored_thread_config_reads_as_inherit():
    from nymeria.core.thread_config import ThreadLLMConfig

    assert ThreadLLMConfig(thinking_display="verbose").thinking_display is None
    assert ThreadLLMConfig(thinking_display="UPDATES").thinking_display == "updates"


def test_the_thread_api_rejects_an_unknown_display_value():
    from pydantic import ValidationError

    from nymeria.api.schemas.thread_config import ThreadLLMConfigRequest

    assert ThreadLLMConfigRequest(thinking_display="Updates").thinking_display == "updates"
    assert ThreadLLMConfigRequest(thinking_display="").thinking_display == ""
    with pytest.raises(ValidationError):
        ThreadLLMConfigRequest(thinking_display="verbose")


# --- the one-time "not supported" notice -----------------------------------------


@pytest.fixture
def fresh_notices():
    from nymeria.core import agent_llm_config

    agent_llm_config._THINKING_DISPLAY_NOTICED.clear()
    yield
    agent_llm_config._THINKING_DISPLAY_NOTICED.clear()


def _agent_for_notice(*, provider: str, model: str, global_display: str = "updates"):
    from nymeria.core.agent import NymeriaAgent

    with patch.object(NymeriaAgent, "__init__", lambda self: None):
        agent = NymeriaAgent()
    settings = _Settings()
    settings.llm_provider = provider
    settings.llm_model = model
    settings.llm_thinking_display = global_display
    settings.openai_api_key = "openai-key"
    agent.settings = settings
    manager = MagicMock()
    manager.get_config.return_value = None
    agent.thread_config_manager = manager
    return agent


def test_a_capable_model_on_a_route_that_cannot_serve_updates_says_so_once_per_thread(
    fresh_notices,
):
    # Fable writes progress updates; OpenRouter is not a route that serves the mode.
    agent = _agent_for_notice(provider="openrouter", model="anthropic/claude-fable-5.2")

    first = agent._thinking_display_unsupported_notice("thread-1")
    again = agent._thinking_display_unsupported_notice("thread-1")
    other_thread = agent._thinking_display_unsupported_notice("thread-2")

    assert first == {
        "type": "thinking_display_unsupported",
        "model": "anthropic/claude-fable-5.2",
        "content": (
            "Updates are not supported for anthropic/claude-fable-5.2, "
            "continuing in summarized reasoning mode."
        ),
    }
    assert again is None
    assert other_thread is not None


def test_no_notice_when_updates_is_being_served(fresh_notices):
    agent = _agent_for_notice(provider="anthropic", model="claude-fable-5-2")

    assert agent._thinking_display_unsupported_notice("thread-1") is None


def test_no_notice_on_summarized(fresh_notices):
    agent = _agent_for_notice(
        provider="anthropic", model="claude-opus-4-8", global_display="summarized"
    )

    assert agent._thinking_display_unsupported_notice("thread-1") is None


def test_an_older_claude_that_folds_nothing_away_stays_silent(fresh_notices):
    # It writes no progress updates, so its notes already arrive as text.
    agent = _agent_for_notice(provider="anthropic", model="claude-opus-4-8")

    assert agent._thinking_display_unsupported_notice("thread-1") is None


def test_another_providers_thread_inheriting_updates_stays_silent(fresh_notices):
    # Nothing is withheld there: its text before a tool call arrives as written.
    agent = _agent_for_notice(provider="openai", model="gpt-5.5")

    assert agent._thinking_display_unsupported_notice("thread-1") is None


# --- what clients read to offer the control --------------------------------------


def test_the_thread_overview_reports_the_mode_whether_it_applies_and_what_is_sent():
    from nymeria.api.thread_overview import _thinking_display_fields

    assert _thinking_display_fields("updates", "anthropic", "claude-fable-5-2", None) == {
        "thinking_display": "updates",
        "thinking_display_supported": True,
        "thinking_display_effective": "updates",
    }
    assert _thinking_display_fields("updates", "openai", "gpt-5.5", None) == {
        "thinking_display": "updates",
        "thinking_display_supported": False,
        "thinking_display_effective": "summarized",
    }
    assert _thinking_display_fields(None, "anthropic", "claude-fable-5-2", CLIPROXY_URL) == {
        "thinking_display": "summarized",
        "thinking_display_supported": True,
        "thinking_display_effective": "summarized",
    }


def test_the_overview_of_a_real_thread_carries_the_three_fields():
    from nymeria.api.thread_overview import _llm_section

    agent = SimpleNamespace(
        _get_llm_config_for_thread=lambda thread_id, user_id: LLMConfig(
            provider="anthropic",
            model="claude-fable-5-2",
            base_url="https://litellm.internal/v1",
            thinking_display="updates",
        )
    )

    section = _llm_section(agent, _Settings(), "user-1", "thread-1", None)

    # Asked for, and not served on this unmeasured gateway.
    assert section["thinking_display"] == "updates"
    assert section["thinking_display_supported"] is False
    assert section["thinking_display_effective"] == "summarized"


def test_a_model_listing_says_which_models_can_serve_updates():
    from nymeria.api.routers.settings import _supports_thinking_updates

    assert _supports_thinking_updates("anthropic", "claude-sonnet-5-5") is True
    assert _supports_thinking_updates("anthropic", "claude-opus-4-8") is False
    assert _supports_thinking_updates("openai", "gpt-5.5") is False
    assert _supports_thinking_updates("openrouter", "anthropic/claude-fable-5.2") is False
    # The listing answers for the route it was fetched from.
    assert _supports_thinking_updates("anthropic", "claude-sonnet-5-5", CLIPROXY_URL) is True
    assert (
        _supports_thinking_updates(
            "anthropic", "claude-sonnet-5-5", "https://litellm.internal/v1"
        )
        is False
    )


def test_the_global_setting_is_read_as_leniently_as_the_thread_override():
    from nymeria.api.schemas.settings import ServerSettingsUpdate

    assert (
        ServerSettingsUpdate(llm_thinking_display=" Updates ").llm_thinking_display
        == "updates"
    )
    with pytest.raises(ValueError):
        ServerSettingsUpdate(llm_thinking_display="verbose")


# --- the command -----------------------------------------------------------------


def _think(api: Any, command: str, *, thread_id: str = "thread-1") -> Any:
    from nymeria.core.command_service import CommandContext, CommandService

    return asyncio.run(
        CommandService().execute(
            CommandContext(
                user_id="alice",
                thread_id=thread_id,
                actor="user",
                surface="cli",
                is_admin=True,
                supports_forms=True,
            ),
            command,
            api=api,
        )
    )


def _api(provider: str, model: str) -> Any:
    from test_command_service import _ModeledCommandApi  # type: ignore[import-not-found]

    return _ModeledCommandApi(provider, model)


def _writes(api: Any, name: str) -> List[Any]:
    return [call for call in api.calls if call[0] == name]


def test_think_display_updates_writes_this_threads_override():
    api = _api("anthropic", "claude-fable-5-2")

    result = _think(api, "/think display updates")

    assert result.success is True
    assert _writes(api, "update_thread_config") == [
        (
            "update_thread_config",
            ("thread-1",),
            {"user_id": "alice", "llm_config": {"thinking_display": "updates"}},
        )
    ]
    assert _writes(api, "update_settings") == []
    assert "updates (this thread)" in result.markdown
    assert "not supported" not in result.markdown
    assert result.data == {
        "state": {
            "thinking_display": {
                "mode": "updates",
                "effective": "updates",
                "supported": True,
            }
        }
    }


def test_think_display_updates_on_an_unsupported_model_says_so_and_keeps_summarized():
    api = _api("openai", "gpt-5.1")

    result = _think(api, "/think display updates")

    assert result.success is True
    assert (
        "Updates are not supported for gpt-5.1, "
        "continuing in summarized reasoning mode."
    ) in result.markdown
    assert result.data["state"]["thinking_display"] == {
        "mode": "updates",
        "effective": "summarized",
        "supported": False,
    }


def test_think_display_global_writes_the_default_and_leaves_the_thread_alone():
    api = _api("anthropic", "claude-sonnet-5-5")

    result = _think(api, "/think display updates global")

    assert result.success is True
    assert _writes(api, "update_settings") == [
        ("update_settings", (), {"user_id": "alice", "llm_thinking_display": "updates"})
    ]
    assert _writes(api, "update_thread_config") == []
    assert "updates (global)" in result.markdown


def test_think_display_summarized_never_warns():
    api = _api("openai", "gpt-5.1")

    result = _think(api, "/think display summarized")

    assert result.success is True
    assert "not supported" not in result.markdown
    assert _writes(api, "update_thread_config")[0][2]["llm_config"] == {
        "thinking_display": "summarized"
    }


def test_think_display_alone_shows_the_thread_and_global_modes_and_writes_nothing():
    api = _api("anthropic", "claude-fable-5-2")
    api.thread_config["llm_config"] = {"thinking_display": "updates"}

    result = _think(api, "/think display")

    assert result.success is True
    assert "Thinking display: updates" in result.markdown
    assert "This thread: updates" in result.markdown
    assert "Global: summarized" in result.markdown
    assert _writes(api, "update_thread_config") == []
    assert _writes(api, "update_settings") == []


def test_think_display_rejects_an_unknown_mode_without_writing():
    api = _api("anthropic", "claude-fable-5-2")

    result = _think(api, "/think display verbose")

    assert result.success is False
    assert _writes(api, "update_thread_config") == []
    assert _writes(api, "update_settings") == []


def test_the_effort_levels_of_think_still_dispatch_to_think():
    api = _api("anthropic", "claude-fable-5-2")

    result = _think(api, "/think high")

    assert result.success is True
    assert _writes(api, "update_thread_config")[0][2]["llm_config"] == {
        "extended_thinking": True,
        "reasoning_effort": "high",
    }


# --- the notice inside a real turn ------------------------------------------------


def _display_notices(events):
    return [e for e in events if e.get("type") == "thinking_display_unsupported"]


def test_only_an_interactive_turn_streams_the_notice_and_only_once(tmp_path, fresh_notices):
    # The real astream, driven by the fallback-reclaim suite's turn harness.
    from test_fallback_reclaim import _Turn

    turn = _Turn(
        tmp_path,
        llm_provider="openrouter",
        llm_model="anthropic/claude-fable-5.2",
        llm_thinking_display="updates",
    )
    # The harness stubs the agent's resolver seam; give it the real resolver.
    from nymeria.core.agent_llm_config import get_llm_config_for_thread

    turn.agent._get_llm_config_for_thread = lambda thread_id: get_llm_config_for_thread(
        turn.agent, thread_id
    )

    # Nobody reads an autonomous turn's notice, and it must not use up the once.
    autonomous = turn.astream(source="ticker")
    first = turn.astream()
    second = turn.astream()

    assert _display_notices(autonomous) == []
    assert [e["content"] for e in _display_notices(first)] == [
        "Updates are not supported for anthropic/claude-fable-5.2, "
        "continuing in summarized reasoning mode."
    ]
    assert _display_notices(second) == []
    # The notice opens the turn; the reply still follows it.
    kinds = [e.get("type") for e in first]
    assert kinds.index("thinking_display_unsupported") < kinds.index("response")


# --- the command: per-thread truth and clearing an override -----------------------


def test_think_display_trusts_the_threads_resolved_route_over_the_model_name():
    # A capable model on a gateway that cannot serve updates: only the
    # server's resolved route (the overview) knows.
    api = _api("anthropic", "claude-fable-5-2")

    async def get_thread_overview(thread_id: str, user_id: str | None = None) -> Dict[str, Any]:
        return {
            "llm": {
                "model": "claude-fable-5-2",
                "thinking_display": "updates",
                "thinking_display_supported": False,
                "thinking_display_effective": "summarized",
            }
        }

    api.get_thread_overview = get_thread_overview

    result = _think(api, "/think display updates")

    assert (
        "Updates are not supported for claude-fable-5-2, "
        "continuing in summarized reasoning mode."
    ) in result.markdown
    assert result.data["state"]["thinking_display"]["effective"] == "summarized"


def test_think_display_inherit_clears_this_threads_override():
    api = _api("anthropic", "claude-fable-5-2")
    api.thread_config["llm_config"] = {"thinking_display": "updates"}

    result = _think(api, "/think display inherit")

    assert result.success is True
    assert _writes(api, "update_thread_config") == [
        (
            "update_thread_config",
            ("thread-1",),
            {"user_id": "alice", "llm_config": {"thinking_display": None}},
        )
    ]
    assert _writes(api, "update_settings") == []
    assert "follows the global default (summarized)" in result.markdown


def test_think_display_inherit_is_not_a_global_mode():
    api = _api("anthropic", "claude-fable-5-2")

    result = _think(api, "/think display inherit global")

    assert result.success is False
    assert _writes(api, "update_thread_config") == []
    assert _writes(api, "update_settings") == []
