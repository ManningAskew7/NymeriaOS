"""
LLM Provider Abstraction

Makes it easy to swap between different LLM providers without changing agent code.
Dispatches to: Anthropic (native ``anthropic_messages`` API), OpenAI, OpenRouter,
any of the 130+ OpenAI-chat-compatible providers registered in
``nymeria/config/llm_providers.py`` (xAI, Gemini, Groq, DeepSeek, Mistral, Azure,
Together, Fireworks, Perplexity, Ollama, LM Studio, llama.cpp, etc.), CLIProxy
(auto-detected from ``LLM_BASE_URL``), and arbitrary custom ``LLM`` objects.
"""

import asyncio
import atexit
import copy
import hashlib
import importlib
import inspect
import json
import logging
import os
import re
import threading
import weakref
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace
from importlib import metadata as importlib_metadata
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional
from urllib.parse import urlparse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import BaseTool

from .cliproxy import (
    CACHE_CONTROL_EPHEMERAL as _CACHE_CONTROL_EPHEMERAL,
    CLIPROXY_ANTHROPIC_BETA_HEADER,
    CLIPROXY_BILLING_SYSTEM_BLOCK,
    CLIPROXY_CLAUDE_USER_AGENT,
    looks_like_cliproxy_url,
)
from .config import LLMConfig
from nymeria.config.llm_providers import (
    get_llm_provider_spec,
    is_openai_compatible_provider,
    normalize_llm_provider,
    provider_default_api_mode,
    provider_requires_api_key,
    provider_supports_route,
    provider_supports_responses,
    resolve_provider_route,
    resolve_provider_api_key,
    resolve_provider_base_url,
)
from nymeria.config.local_llm import is_local_llm_base_url

try:
    from langchain_openai import ChatOpenAI as _LangChainChatOpenAI
except ImportError as exc:
    _CHAT_OPENAI_IMPORT_ERROR = exc

    class _MissingChatOpenAI:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            raise ImportError(
                "langchain-openai is required for OpenAI-compatible providers"
            ) from _CHAT_OPENAI_IMPORT_ERROR

    _LangChainChatOpenAI = _MissingChatOpenAI
else:
    _CHAT_OPENAI_IMPORT_ERROR = None

logger = logging.getLogger(__name__)


_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"
_OPENROUTER_RESPONSES_FALLBACK_EVENTS = {
    "response.reasoning_text.delta",
    "response.reasoning.delta",
    "response.content_part.delta",
}
_RESPONSES_TEXT_FALLBACK_EVENTS = {
    "response.output_text.delta",
    "response.content_part.delta",
}
_RESPONSES_REASONING_FALLBACK_EVENTS = {
    "response.reasoning_summary_text.delta",
    "response.reasoning_text.delta",
    "response.reasoning.delta",
}
_RESPONSES_CONVERTER_FALLBACK_WARNED: set[str] = set()
_UNVERIFIED_PROVIDER_WARNED: set[str] = set()
_LANGCHAIN_ANTHROPIC_PROXY_PATCH_MAX_MAJOR = 2
_LANGCHAIN_ANTHROPIC_PROXY_CONTEXT_MARKER = "context_management.model_dump"
_ANTHROPIC_DEFAULT_BASE_URL = "https://api.anthropic.com"
_OPENAI_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_ANTHROPIC_TIMEOUT_MISSING = object()


@dataclass
class _AnthropicAsyncHttpPool:
    loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop]
    client: Any


@dataclass
class _OpenAIAsyncHttpPool:
    loop_ref: weakref.ReferenceType[asyncio.AbstractEventLoop]
    client: Any


_anthropic_async_http_pool_lock = threading.RLock()
_anthropic_async_http_pools: dict[
    tuple[int, str, tuple[Any, ...], str | None],
    _AnthropicAsyncHttpPool,
] = {}
_openai_async_http_pool_lock = threading.RLock()
_openai_async_http_pools: dict[
    tuple[int, str, tuple[Any, ...], tuple[Any, ...]],
    _OpenAIAsyncHttpPool,
] = {}


def _looks_like_openrouter_base_url(base_url: Any) -> bool:
    """Return True for OpenRouter-compatible base URLs."""
    return "openrouter.ai" in str(base_url or "").lower()


def _looks_like_groq_base_url(base_url: Any) -> bool:
    """Return True for Groq OpenAI-compatible base URLs."""
    return "api.groq.com" in str(base_url or "").lower()


def _looks_like_sambanova_base_url(base_url: Any) -> bool:
    """Return True for SambaNova Cloud base URLs."""
    return "sambanova.ai" in str(base_url or "").lower()


def _looks_like_vercel_ai_gateway_base_url(base_url: Any) -> bool:
    """Return True for the Vercel AI Gateway base URL (not v0.dev)."""
    return "ai-gateway.vercel.sh" in str(base_url or "").lower()


def _looks_like_aihubmix_base_url(base_url: Any) -> bool:
    """Return True for AIHubMix gateway base URLs."""
    return "aihubmix.com" in str(base_url or "").lower()


# Reasoning-replay dispatch keys on the canonical Nymeria provider id (registry
# key), threaded onto the chat model as `nymeria_provider`. The `_looks_like_*`
# base-URL predicates are a frozen fallback for the providers wired before
# id-threading and for wrappers built without an id (e.g. a direct unit test).
# New providers go in these id maps only, never as new base-URL predicates: a
# provider id is unambiguous where a base URL is not (the Alibaba/Qwen family
# alone spans five hosts, one of which carries no `dashscope` substring at all).

# Provider ids whose chat-completions reasoning replays in OpenRouter's
# `reasoning_details` / `reasoning` shape (signature-preserving).
_OPENROUTER_STYLE_REASONING_PROVIDERS = frozenset({"openrouter", "vercel", "aihubmix"})

# Provider ids that carry prior reasoning as a flat top-level `reasoning_content`
# string, mapped to how it must be replayed:
#   "tool_calls_only": echo on tool-call turns, strip otherwise. The DeepSeek
#     thinking-mode contract, shared by Alibaba/Qwen3.5 (reasoning leaks into
#     content with </think> if omitted on a tool turn;
#     alibabacloud.com/help/en/model-studio/deep-thinking) and Baseten-served
#     thinking-by-default models (DeepSeek V4 / GPT-OSS 400 if omitted on a tool
#     turn; baseten.co/library/deepseek-v3-2). Non-tool turns must strip it
#     (deepseek-reasoner 400s; DashScope says drop it from plain history).
#   "all": echo on every assistant turn with a captured trace. Fireworks
#     (`reasoning_history="preserved"`) and Moonshot/Kimi (`thinking.keep="all"`)
#     keep reasoning across all turns once their enable-toggle is set (applied in
#     _apply_chat_reasoning_toggles).
_FLAT_REASONING_CONTENT_REPLAY_BY_PROVIDER: dict[str, str] = {
    "deepseek": "tool_calls_only",
    "alibaba": "tool_calls_only",
    "alibaba-cn": "tool_calls_only",
    "alibaba-coding-plan": "tool_calls_only",
    "alibaba-coding-plan-cn": "tool_calls_only",
    "qwen-oauth": "tool_calls_only",
    "baseten": "tool_calls_only",
    # Multi-model gateways normalize every backend to a flat reasoning_content
    # string. tool_calls_only is the never-400 default: it satisfies the
    # DeepSeek/Qwen-backed models they proxy (which require the echo on a tool
    # turn and 400 if it rides a plain turn), while "all"-style backends
    # (Kimi/GLM-5 preserved) only lose the plain-turn echo, never error. Together
    # returns reasoning as `reasoning` and LiteLLM/Novita as `reasoning_content`;
    # capture normalizes both to reasoning_content, so replay is uniform.
    "togetherai": "tool_calls_only",
    "novita-ai": "tool_calls_only",
    "litellm": "tool_calls_only",
    "fireworks-ai": "all",
    "firepass": "all",
    "moonshotai": "all",
    "moonshotai-cn": "all",
}


def _supports_openrouter_style_reasoning_replay(
    provider: Any, base_url: Any = None
) -> bool:
    """Return True for providers that accept OpenRouter-style reasoning replay.

    OpenRouter, Vercel AI Gateway, and AIHubMix all return and accept back the
    same assistant-message `reasoning_details` / `reasoning` fields (signature-
    preserving), so one chat-completions replay path serves all three. Other
    OpenAI-compatible providers reject these unknown keys, so the replay stays
    scoped to this set. Keys on the provider id first, base URL as a fallback.
    """
    if provider and str(provider) in _OPENROUTER_STYLE_REASONING_PROVIDERS:
        return True
    return (
        _looks_like_openrouter_base_url(base_url)
        or _looks_like_vercel_ai_gateway_base_url(base_url)
        or _looks_like_aihubmix_base_url(base_url)
    )


def _looks_like_deepseek_base_url(base_url: Any) -> bool:
    """Return True for DeepSeek's direct API base URL."""
    return "api.deepseek.com" in str(base_url or "").lower()


def _flat_reasoning_content_replay_mode(
    provider: Any, base_url: Any = None, model: Any = None
) -> str | None:
    """Return how to replay a flat `reasoning_content` string for a provider.

    See `_FLAT_REASONING_CONTENT_REPLAY_BY_PROVIDER` for the modes. Keys on the
    provider id first; falls back to the base-URL predicates for the providers
    wired before id-threading (DeepSeek / Fireworks / Moonshot). The model is
    the tiebreaker for CLIProxy, whose threads all carry provider "openai": a
    kimi model id there is the proxy's kimi channel, an identity chat wire to
    Moonshot. Without the echo the proxy
    FABRICATES reasoning_content on every tool-call turn: an earlier turn's
    reasoning, the turn's own visible text, or the literal string "[reasoning
    unavailable]", fed to the model as if it were its own prior thinking
    (kimi channel audit 2026-08-07, normalizeKimiToolMessageLinks). Real
    traces must ride back on every assistant turn instead.
    """
    if provider:
        mode = _FLAT_REASONING_CONTENT_REPLAY_BY_PROVIDER.get(str(provider))
        if mode is not None:
            return mode
    if (
        model
        and "kimi" in str(model).lower()
        and looks_like_cliproxy_url(str(base_url or ""))
    ):
        return "all"
    if _looks_like_deepseek_base_url(base_url):
        return "tool_calls_only"
    base = str(base_url or "").lower()
    if "fireworks.ai" in base or "moonshot.ai" in base or "moonshot.cn" in base:
        return "all"
    return None


def _stable_openrouter_responses_id(prefix: str, item: dict[str, Any], index: int) -> str:
    """Generate a deterministic OpenRouter Responses item id."""
    seed = dict(item)
    seed.pop("id", None)
    serialized = json.dumps(seed, sort_keys=True, default=str, separators=(",", ":"))
    digest = hashlib.sha256(f"{index}:{serialized}".encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _strip_inline_thinking_text(text: str) -> str:
    """Remove provider-leaked inline thinking tags from assistant text."""
    if not isinstance(text, str) or not text:
        return text
    if _THINK_OPEN not in text and _THINK_CLOSE not in text:
        return text

    response_parts: list[str] = []
    i = 0
    while i < len(text):
        open_idx = text.find(_THINK_OPEN, i)
        close_idx = text.find(_THINK_CLOSE, i)
        if close_idx != -1 and (open_idx == -1 or close_idx < open_idx):
            i = close_idx + len(_THINK_CLOSE)
            while i < len(text) and text[i].isspace():
                i += 1
            continue
        if open_idx == -1:
            response_parts.append(text[i:])
            break

        response_parts.append(text[i:open_idx])
        i = open_idx + len(_THINK_OPEN)
        close_after_open = text.find(_THINK_CLOSE, i)
        if close_after_open == -1:
            break
        i = close_after_open + len(_THINK_CLOSE)
        while i < len(text) and text[i].isspace():
            i += 1

    return "".join(response_parts)


def _strip_inline_thinking_from_responses_content(content: Any) -> Any:
    """Remove leaked inline thinking from Responses assistant message content."""
    if isinstance(content, str):
        return _strip_inline_thinking_text(content)
    if not isinstance(content, list):
        return content

    cleaned: list[Any] = []
    for part in content:
        if isinstance(part, str):
            text = _strip_inline_thinking_text(part)
            if text:
                cleaned.append(text)
            continue
        if not isinstance(part, dict):
            cleaned.append(part)
            continue

        part_type = part.get("type")
        if part_type in {"text", "output_text"}:
            text = _strip_inline_thinking_text(part.get("text", ""))
            if text:
                clean_part = dict(part)
                clean_part["text"] = text
                cleaned.append(clean_part)
        else:
            cleaned.append(part)

    return cleaned


# Model-visible on replay (the model reads prior assistant turns as its own
# words), so it is a bracketed meta-note rather than first-person prose, the
# same pattern openclaw ships as "[assistant reasoning omitted]". Never
# applied to tool-call turns.
_EMPTY_ASSISTANT_PLACEHOLDER = "[no output produced this round]"


def _assistant_wire_content_is_empty(content: Any) -> bool:
    """True when serialized assistant content carries nothing at all.

    Empty means: None, "", [], or a parts list whose every part is a
    text-ish part ("text"/"output_text") with empty text. Any non-text part
    (image, refusal, unknown) counts as substance and is left alone.
    """
    if content is None or content == "" or content == []:
        return True
    if not isinstance(content, list):
        return False
    for part in content:
        if isinstance(part, str):
            if part:
                return False
        elif isinstance(part, dict):
            if part.get("type") not in ("text", "output_text"):
                return False
            if part.get("text"):
                return False
        else:
            return False
    return True


def _pad_empty_assistant_messages(payload: dict[str, Any]) -> dict[str, Any]:
    """Give placeholder text to assistant messages that serialize to nothing.

    An assistant turn with no content and no tool calls is legal on the
    OpenAI wire but poisons some proxied upstreams on history replay:
    CLIProxy's openai->antigravity translator turns it into a Gemini model
    turn with an empty parts array, which Google 400s (INVALID_ARGUMENT),
    permanently wedging the thread (incident 2026-08-06, thread 1a1aaee2).
    The agent nodes now retry-then-annotate NEW empty rounds, but histories
    written before that guard (or by other writers) still replay; padding at
    the payload boundary neutralizes them at send time, no storage surgery.
    Runs on the FINAL payload, after the reasoning-replay branches, because
    inline-thinking stripping can itself empty a message. Tool-call turns
    are never touched: on chat-completions the tool_calls guard skips them,
    and on Responses an empty tool-call message emits no message item at
    all.
    """
    items = payload.get("messages")
    if not isinstance(items, list):
        items = payload.get("input")
    if not isinstance(items, list):
        return payload
    for item in items:
        if not isinstance(item, dict) or item.get("role") != "assistant":
            continue
        if item.get("tool_calls") or item.get("function_call"):
            continue
        if _assistant_wire_content_is_empty(item.get("content")):
            item["content"] = _EMPTY_ASSISTANT_PLACEHOLDER
    return payload


def _normalize_openrouter_responses_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Fill OpenRouter-required Responses history fields LangChain can omit."""
    payload.pop("previous_response_id", None)

    input_items = payload.get("input")
    if not isinstance(input_items, list):
        return payload

    for index, item in enumerate(input_items):
        if not isinstance(item, dict):
            continue

        item_type = item.get("type")
        if item_type == "message" and item.get("role") == "assistant":
            if "content" in item:
                item["content"] = _strip_inline_thinking_from_responses_content(
                    item.get("content")
                )
            item.setdefault("status", "completed")
            if not item.get("id"):
                item["id"] = _stable_openrouter_responses_id("msg", item, index)
        elif item_type == "function_call":
            if not item.get("id"):
                item["id"] = _stable_openrouter_responses_id("fc", item, index)
        elif item_type == "function_call_output":
            if not item.get("id"):
                item["id"] = _stable_openrouter_responses_id(
                    "fc_output", item, index
                )

    return payload


def _normalize_groq_responses_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Adapt a stock Responses payload to Groq's stateless /responses endpoint.

    Groq's Responses API is beta and stateless-only: it does not persist
    response state and documents `store` / `previous_response_id` as
    unsupported. `store` defaults to false on Groq, so dropping the explicit
    field keeps the same (stateless) behavior while avoiding an "unsupported
    parameter" rejection. Groq accepts the nested `reasoning` object (effort)
    as-is, so no reasoning rewrite is needed.
    See https://console.groq.com/docs/responses-api
    """
    payload.pop("store", None)
    payload.pop("previous_response_id", None)
    return payload


def _normalize_sambanova_responses_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Adapt a stock Responses payload to SambaNova's /responses endpoint.

    SambaNova's Responses API (GA) is stateless-only (history is replayed in
    `input`; `previous_response_id` is unsupported) and controls reasoning depth
    with a top-level `reasoning_effort` scalar rather than OpenAI's nested
    `reasoning` object (whose `summary` field is unsupported). Flatten so a
    configured reasoning effort is honored on the way out.
    See https://docs.sambanova.ai/docs/en/features/responses
    """
    payload.pop("store", None)
    payload.pop("previous_response_id", None)
    reasoning = payload.pop("reasoning", None)
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort")
        if effort:
            payload["reasoning_effort"] = effort
    return payload


def _openrouter_event_value(event: Any, key: str, default: Any = None) -> Any:
    """Read a field from OpenAI SDK event objects or raw event dictionaries."""
    if isinstance(event, dict):
        return event.get(key, default)

    value = getattr(event, key, default)
    if value is not default:
        return value

    model_extra = getattr(event, "model_extra", None)
    if isinstance(model_extra, dict):
        return model_extra.get(key, default)

    return default


def _advance_responses_content_index(
    current_index: int,
    current_output_index: int,
    current_sub_index: int,
    output_index: int,
    content_index: int | None = None,
) -> tuple[int, int, int]:
    """Mirror LangChain's Responses stream index advancement for fallback events."""
    if content_index is None:
        if current_output_index != output_index:
            current_index += 1
    else:
        if (
            current_output_index != output_index
            or current_sub_index != content_index
        ):
            current_index += 1
        current_sub_index = content_index
    current_output_index = output_index
    return current_index, current_output_index, current_sub_index


def _convert_openrouter_responses_chunk_to_generation_chunk(
    chunk: Any,
    current_index: int,
    current_output_index: int,
    current_sub_index: int,
    metadata: dict[str, Any] | None = None,
) -> tuple[int, int, int, Any | None]:
    """Convert OpenRouter-specific Responses stream events LangChain may skip."""
    event_type = _openrouter_event_value(chunk, "type")
    if event_type not in _OPENROUTER_RESPONSES_FALLBACK_EVENTS:
        return current_index, current_output_index, current_sub_index, None

    delta = _openrouter_event_value(chunk, "delta", "")
    if not delta:
        return current_index, current_output_index, current_sub_index, None

    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    output_index = _openrouter_event_value(chunk, "output_index", 0) or 0
    content_index = _openrouter_event_value(chunk, "content_index", 0) or 0

    if event_type == "response.content_part.delta":
        (
            current_index,
            current_output_index,
            current_sub_index,
        ) = _advance_responses_content_index(
            current_index,
            current_output_index,
            current_sub_index,
            output_index,
            content_index,
        )
        content = [{"type": "text", "text": delta, "index": current_index}]
        additional_kwargs: dict[str, Any] = {}
    else:
        (
            current_index,
            current_output_index,
            current_sub_index,
        ) = _advance_responses_content_index(
            current_index,
            current_output_index,
            current_sub_index,
            output_index,
        )
        reasoning_block: dict[str, Any] = {
            "type": "reasoning",
            "summary": [
                {
                    "index": _openrouter_event_value(chunk, "summary_index", 0) or 0,
                    "type": "summary_text",
                    "text": delta,
                }
            ],
            "index": current_index,
        }
        item_id = (
            _openrouter_event_value(chunk, "item_id")
            or _openrouter_event_value(chunk, "response_id")
            or _openrouter_event_value(chunk, "id")
        )
        if item_id:
            reasoning_block["id"] = item_id
        content = [reasoning_block]
        additional_kwargs = {}

    response_metadata = metadata or {}
    response_metadata["model_provider"] = "openai"

    return (
        current_index,
        current_output_index,
        current_sub_index,
        ChatGenerationChunk(
            message=AIMessageChunk(
                content=content,
                response_metadata=response_metadata,
                additional_kwargs=additional_kwargs,
            )
        ),
    )


def _warn_responses_converter_fallback(reason: str) -> None:
    """Log Responses converter fallback once per reason."""
    if reason in _RESPONSES_CONVERTER_FALLBACK_WARNED:
        return
    _RESPONSES_CONVERTER_FALLBACK_WARNED.add(reason)
    logger.warning(
        "[LLM] langchain-openai Responses stream converter unavailable or "
        "incompatible; using Nymeria's limited local fallback (%s). "
        "Text and plaintext reasoning deltas will stream, but final usage "
        "metadata may be reduced until the LangChain adapter is updated.",
        reason,
    )


def _warn_if_unverified_provider(provider: str) -> None:
    """Warn once per provider when the user picks an unverified provider.

    Providers in the ``native`` and ``gateway`` tiers have a known reasoning
    and tool-call story (dedicated partner package, canonical API, or
    smoke-tested gateway). Everything else is OpenAI-chat "compatible" on
    paper but its divergent corners (tool-call deltas, response_format,
    finish_reason, usage shape, reasoning round-trip) have not been
    exercised, so the user should know that hitting one is at-your-own-risk.

    When the registry attaches a ``notes_for_user`` to the provider (e.g.
    DeepSeek's tool-follow-up 400, xAI's Grok 4 reasoning gap), that text
    is included in the warning so the failure mode is explicit.
    """
    spec = get_llm_provider_spec(provider)
    if spec is None or spec.tier != "unverified":
        return
    if provider in _UNVERIFIED_PROVIDER_WARNED:
        return
    _UNVERIFIED_PROVIDER_WARNED.add(provider)
    if spec.notes_for_user:
        logger.warning(
            "[LLM] Provider %r (%s) is in the unverified tier. %s",
            provider,
            spec.label,
            spec.notes_for_user,
        )
    else:
        logger.warning(
            "[LLM] Provider %r (%s) is in the unverified tier: tool-call "
            "streaming and reasoning round-trips are not smoke-tested. "
            "Native-tier providers: anthropic, openai, google, bedrock, "
            "ollama. See docs/chat_completions_providers.md.",
            provider,
            spec.label,
        )


def _convert_responses_chunk_to_generation_chunk_fallback(
    chunk: Any,
    current_index: int,
    current_output_index: int,
    current_sub_index: int,
    metadata: dict[str, Any] | None = None,
) -> tuple[int, int, int, Any | None]:
    """Convert common Responses stream deltas without LangChain private helpers."""
    event_type = _openrouter_event_value(chunk, "type")
    if not event_type:
        return current_index, current_output_index, current_sub_index, None

    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    content: list[dict[str, Any]] = []
    response_metadata = metadata or {}
    response_metadata["model_provider"] = "openai"
    additional_kwargs: dict[str, Any] = {}

    if event_type in _RESPONSES_TEXT_FALLBACK_EVENTS:
        delta = _openrouter_event_value(chunk, "delta", "")
        if not delta:
            return current_index, current_output_index, current_sub_index, None
        output_index = _openrouter_event_value(chunk, "output_index", 0) or 0
        content_index = _openrouter_event_value(chunk, "content_index", 0) or 0
        (
            current_index,
            current_output_index,
            current_sub_index,
        ) = _advance_responses_content_index(
            current_index,
            current_output_index,
            current_sub_index,
            output_index,
            content_index,
        )
        content.append({"type": "text", "text": delta, "index": current_index})
    elif event_type == "response.output_text.done":
        output_index = _openrouter_event_value(chunk, "output_index", 0) or 0
        content_index = _openrouter_event_value(chunk, "content_index", 0) or 0
        (
            current_index,
            current_output_index,
            current_sub_index,
        ) = _advance_responses_content_index(
            current_index,
            current_output_index,
            current_sub_index,
            output_index,
            content_index,
        )
        text_block: dict[str, Any] = {
            "type": "text",
            "text": "",
            "index": current_index,
        }
        item_id = _openrouter_event_value(chunk, "item_id")
        if item_id:
            text_block["id"] = item_id
        content.append(text_block)
    elif event_type in _RESPONSES_REASONING_FALLBACK_EVENTS:
        delta = _openrouter_event_value(chunk, "delta", "")
        if not delta:
            return current_index, current_output_index, current_sub_index, None
        output_index = _openrouter_event_value(chunk, "output_index", 0) or 0
        (
            current_index,
            current_output_index,
            current_sub_index,
        ) = _advance_responses_content_index(
            current_index,
            current_output_index,
            current_sub_index,
            output_index,
        )
        reasoning_block: dict[str, Any] = {
            "type": "reasoning",
            "summary": [
                {
                    "index": _openrouter_event_value(chunk, "summary_index", 0) or 0,
                    "type": "summary_text",
                    "text": delta,
                }
            ],
            "index": current_index,
        }
        item_id = (
            _openrouter_event_value(chunk, "item_id")
            or _openrouter_event_value(chunk, "response_id")
            or _openrouter_event_value(chunk, "id")
        )
        if item_id:
            reasoning_block["id"] = item_id
        content.append(reasoning_block)
    elif event_type == "response.created":
        response = _openrouter_event_value(chunk, "response")
        response_id = _openrouter_event_value(response, "id")
        if not response_id:
            return current_index, current_output_index, current_sub_index, None
        response_metadata["id"] = response_id
    else:
        return current_index, current_output_index, current_sub_index, None

    return (
        current_index,
        current_output_index,
        current_sub_index,
        ChatGenerationChunk(
            message=AIMessageChunk(
                content=content,
                response_metadata=response_metadata,
                additional_kwargs=additional_kwargs,
            )
        ),
    )


def _convert_responses_chunk_to_generation_chunk_compat(
    chunk: Any,
    current_index: int,
    current_output_index: int,
    current_sub_index: int,
    schema: Any | None = None,
    metadata: dict[str, Any] | None = None,
    has_reasoning: bool = False,
    output_version: str | None = None,
) -> tuple[int, int, int, Any | None]:
    """Call LangChain's private Responses converter with a local fallback."""
    try:
        from langchain_openai.chat_models import base as lc_openai_base

        convert_chunk = getattr(
            lc_openai_base,
            "_convert_responses_chunk_to_generation_chunk",
        )
    except Exception as exc:
        _warn_responses_converter_fallback(f"missing private converter: {exc}")
        return _convert_responses_chunk_to_generation_chunk_fallback(
            chunk,
            current_index,
            current_output_index,
            current_sub_index,
            metadata=metadata,
        )

    try:
        return convert_chunk(
            chunk,
            current_index,
            current_output_index,
            current_sub_index,
            schema=schema,
            metadata=metadata,
            has_reasoning=has_reasoning,
            output_version=output_version,
        )
    except (AttributeError, KeyError, TypeError) as exc:
        fallback = _convert_responses_chunk_to_generation_chunk_fallback(
            chunk,
            current_index,
            current_output_index,
            current_sub_index,
            metadata=metadata,
        )
        if fallback[3] is not None:
            _warn_responses_converter_fallback(
                f"private converter rejected {type(exc).__name__}: {exc}"
            )
            return fallback
        raise


def _process_responses_stream_chunk(
    chunk: Any,
    current_index: int,
    current_output_index: int,
    current_sub_index: int,
    *,
    is_openrouter: bool,
    schema: Any | None,
    metadata: dict[str, Any],
    has_reasoning: bool,
    output_version: str | None,
) -> tuple[int, int, int, Any | None]:
    """Convert one Responses stream chunk to a generation chunk.

    Pure transform shared by the sync (`_stream_responses`) and async
    (`_astream_responses`) Responses stream shells: tries the OpenRouter
    fallback converter, then the LangChain-compat converter, threading the
    running output-index state. Returns the updated (current_index,
    current_output_index, current_sub_index, generation_chunk), with
    generation_chunk None when the chunk produces no output.
    """
    generation_chunk = None
    event_type = _openrouter_event_value(chunk, "type")
    if is_openrouter and event_type in _OPENROUTER_RESPONSES_FALLBACK_EVENTS:
        (
            current_index,
            current_output_index,
            current_sub_index,
            generation_chunk,
        ) = _convert_openrouter_responses_chunk_to_generation_chunk(
            chunk,
            current_index,
            current_output_index,
            current_sub_index,
            metadata=metadata,
        )

    if generation_chunk is None:
        try:
            (
                current_index,
                current_output_index,
                current_sub_index,
                generation_chunk,
            ) = _convert_responses_chunk_to_generation_chunk_compat(
                chunk,
                current_index,
                current_output_index,
                current_sub_index,
                schema=schema,
                metadata=metadata,
                has_reasoning=has_reasoning,
                output_version=output_version,
            )
        except (AttributeError, KeyError, TypeError):
            if not is_openrouter:
                raise
            generation_chunk = None

    return current_index, current_output_index, current_sub_index, generation_chunk


def _responses_chunk_indicates_reasoning(generation_chunk: Any) -> bool:
    """True when a streamed generation chunk carries reasoning content."""
    chunk_content = generation_chunk.message.content
    return "reasoning" in generation_chunk.message.additional_kwargs or (
        isinstance(chunk_content, list)
        and any(
            isinstance(block, dict) and block.get("type") == "reasoning"
            for block in chunk_content
        )
    )


def _extract_reasoning_text_from_reasoning_details(details: Any) -> str:
    """Extract displayable plaintext from OpenRouter reasoning_details blocks."""
    parts: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value:
            parts.append(value)
        elif isinstance(value, dict):
            if value.get("type") == "reasoning.encrypted":
                return
            add(
                value.get("text")
                or value.get("content")
                or value.get("reasoning")
                or value.get("summary")
            )
        elif isinstance(value, list):
            for item in value:
                add(item)

    add(details)
    return "".join(parts)


def _reasoning_details_for_storage(details: Any) -> Any:
    """Return reasoning_details shaped so LangChain chunk merging keeps order.

    langchain-core merges lists of dicts by matching `index`, which is correct
    for tool-call deltas but corrupts streamed OpenRouter reasoning details by
    concatenating repeated metadata fields such as `format`. The OpenRouter
    `index` field is optional, so dropping it before checkpoint storage keeps
    each streamed detail as a distinct ordered entry.
    """
    if not isinstance(details, list):
        return details

    sanitized: list[Any] = []
    for item in details:
        if isinstance(item, dict):
            clean = dict(item)
            clean.pop("index", None)
            sanitized.append(clean)
        else:
            sanitized.append(item)
    return sanitized


def _reasoning_details_for_payload(details: Any) -> Any:
    """Remove Nymeria/LangChain merge artifacts before replaying details."""
    if not isinstance(details, list):
        return details

    cleaned: list[Any] = []
    known_formats = (
        "unknown",
        "openai-responses-v1",
        "azure-openai-responses-v1",
        "xai-responses-v1",
        "anthropic-claude-v1",
        "google-gemini-v1",
    )
    for item in details:
        if not isinstance(item, dict):
            cleaned.append(item)
            continue
        clean = dict(item)
        fmt = clean.get("format")
        if isinstance(fmt, str):
            for known in known_formats:
                if fmt != known and len(fmt) % len(known) == 0:
                    repeats = len(fmt) // len(known)
                    if repeats > 1 and fmt == known * repeats:
                        clean["format"] = known
                        break
        cleaned.append(clean)
    return cleaned


def _capture_reasoning_into(container: Any, additional_kwargs: dict) -> None:
    """Lift OpenAI-compatible reasoning fields into ``additional_kwargs``.

    Single source of truth shared by the streaming chunk converter (which
    passes a ``delta`` mapping) and the non-streaming result path (which passes
    a full assistant ``message`` mapping). Both chat-completions wire shapes
    carry the same keys, so capturing them in one place stops the two sites
    from drifting: the prior split lived only on the streaming converter, so
    ``graph.invoke()`` callers silently dropped reasoning (see the optimization
    scan's F3 duplication note).

    Storage only. Whether captured reasoning is replayed on the wire is decided
    separately and per-provider by ``_get_request_payload``, so capturing here
    never changes what is sent to a completions-only provider.
    """
    if not isinstance(container, dict):
        return
    reasoning_details = container.get("reasoning_details")
    reasoning = (
        container.get("reasoning_content")
        or container.get("reasoning")
        or _extract_reasoning_text_from_reasoning_details(reasoning_details)
    )
    if reasoning:
        additional_kwargs["reasoning_content"] = reasoning
    if reasoning_details:
        additional_kwargs["reasoning_details"] = _reasoning_details_for_storage(
            reasoning_details
        )


def _normalize_openai_base_url(base_url: str) -> str:
    """Normalize OpenAI-compatible CLIProxy URLs to include the required /v1 path."""
    clean = base_url.strip().rstrip("/")
    if not clean or not looks_like_cliproxy_url(clean):
        return clean

    parse_target = clean
    if "://" not in parse_target:
        parse_target = f"http://{parse_target}"

    try:
        parsed = urlparse(parse_target)
    except ValueError:
        return clean

    if (parsed.path or "").rstrip("/") == "/v1":
        return clean
    return f"{clean}/v1"


def _should_disable_streaming_for_local_base_url(base_url: str) -> bool:
    """Return True for known local inference URLs with fragile tool streaming."""
    # CLIProxy sidecars are OpenAI-compatible proxy servers, not local inference
    # engines, and we rely on streaming to surface reasoning deltas.
    if looks_like_cliproxy_url(base_url):
        return False

    return is_local_llm_base_url(base_url)


def _merge_extra_body(kwargs: dict[str, Any], extra_body: dict[str, Any]) -> None:
    if not extra_body:
        return
    merged = dict(kwargs.get("extra_body") or {})
    for key, value in extra_body.items():
        if key == "options" and isinstance(value, dict):
            options = dict(merged.get("options") or {})
            options.update(value)
            merged["options"] = options
        else:
            merged[key] = value
    kwargs["extra_body"] = merged


def _local_llm_extra_body(config: LLMConfig, base_url: str | None) -> dict[str, Any]:
    """Provider-specific request body additions for local OpenAI-compatible servers."""
    if not base_url or not is_local_llm_base_url(base_url):
        return {}
    provider = normalize_llm_provider(config.provider)
    is_ollama = provider == "ollama" or bool(config.ollama_num_ctx)
    if not is_ollama:
        return {}

    extra_body: dict[str, Any] = {}
    if config.ollama_num_ctx:
        extra_body["options"] = {"num_ctx": int(config.ollama_num_ctx)}

    effort = str(config.reasoning_effort or "").strip().lower()
    reasoning_disabled = (
        (not config.extended_thinking and not effort)
        or effort in {"none", "off"}
    )
    if reasoning_disabled:
        extra_body["think"] = False
    return extra_body


def _inject_openrouter_cache_control(
    payload: dict[str, Any], *, base_url: Any, model: Any
) -> None:
    """Top-level automatic prompt caching for anthropic-family models on
    OpenRouter (#239). TOOLS-BOUND PAYLOADS ONLY.

    OpenRouter's docs: the top-level ``cache_control`` body field enables
    automatic caching, where OR advances the breakpoint as the conversation
    grows, on every Claude-serving upstream (Anthropic, Vertex, Azure,
    Bedrock, Claude Platform on AWS) and on BOTH api modes (the Responses
    API accepts the top-level field; per-block anthropic markers inside
    ``input`` items are not exposed there). Qwen/gemini families are NOT
    covered by the automatic mode (they need per-block markers; #239 rump).

    Measured live 2026-08-21 (Bedrock-served haiku-4.5 via OR, probe in the
    registry doc): call A wrote 15,236 tokens at $0.0191; call B read all
    15,236 and wrote only the 15 new tail tokens at $0.0016, a 92 percent
    cut, proving the breakpoint advances. Same shape/gates as #240's direct
    Anthropic fix:

    - Host-scoped to OpenRouter base URLs via the same
      `_looks_like_openrouter_base_url` predicate the rest of the OR
      dispatch keys on (substring match, deliberately consistent with it
      rather than with #240's parsed-host gate): judge by where the request
      goes, not what the provider id claims (a foreign gateway could 400 on
      the unknown top-level param). CLIProxy/local/direct bases through
      this same class are untouched.
    - Tools-bound only: one-shot toolless calls (llm_extract, rag_quality,
      workflow verbs, doctor) send per-call-varying content whose 1.25x
      write premium nothing ever reads back.

    The key rides ``payload["extra_body"]`` (copy-merge, never mutating the
    shared ``self.extra_body``); the openai SDK serializes extra_body into
    the top level of the request JSON. An explicit user-supplied
    ``cache_control`` wins via setdefault.
    """
    if not _looks_like_openrouter_base_url(base_url):
        return
    if not str(model or "").strip().lower().startswith("anthropic/"):
        return
    if not payload.get("tools"):
        return
    extra_body = dict(payload.get("extra_body") or {})
    extra_body.setdefault("cache_control", dict(_CACHE_CONTROL_EPHEMERAL))
    payload["extra_body"] = extra_body


class ChatOpenAIWithReasoning(_LangChainChatOpenAI):
    """ChatOpenAI subclass that preserves OpenAI-compatible reasoning deltas.

    langchain-openai deliberately drops provider-specific reasoning fields from
    chat-completions streams (see langchain_openai.chat_models.base docstring,
    which recommends a provider-specific subclass). Two wire conventions are
    in use across the providers we care about:

    - ``delta.reasoning_content``: CLIProxy Codex sidecar (gpt-5.x), DeepSeek,
      and any chat-completions path that CLIProxy translates from an upstream
      Responses-API ``response.reasoning_summary_text.delta``.
    - ``delta.reasoning``: OpenRouter's unified reasoning field, emitted when
      ``extra_body.reasoning`` is set.

    Both are normalized into ``additional_kwargs["reasoning_content"]`` so the
    agent stream handler can surface them as ``thinking`` SSE events with a
    single code path.
    """

    nymeria_provider: str | None = None
    """Canonical Nymeria provider id (registry key) threaded from the factory.

    Reasoning-replay dispatch keys on this first, falling back to base-URL
    matching when unset (e.g. a wrapper constructed directly in a unit test).
    It is internal bookkeeping only and never reaches the wire payload, which is
    built from the stock OpenAI parameter set.
    """

    def _get_request_payload(
        self,
        input_,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict:
        # Funnel: every payload shape and branch below exits through the
        # empty-assistant padding, which must see the FINAL wire content
        # (inline-thinking stripping in the replay branches can itself empty
        # a message). See _pad_empty_assistant_messages for why.
        payload = _pad_empty_assistant_messages(
            self._reasoning_adjusted_payload(input_, stop=stop, **kwargs)
        )
        # After padding so it sees the final payload; both api modes keep
        # `tools` and `extra_body` keys through their branches above.
        _inject_openrouter_cache_control(
            payload,
            base_url=getattr(self, "openai_api_base", None),
            model=getattr(self, "model_name", None),
        )
        return payload

    def _reasoning_adjusted_payload(
        self,
        input_,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict:
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        base_url = getattr(self, "openai_api_base", None)
        provider = getattr(self, "nymeria_provider", None)

        # (A) Provider-scoped Responses-payload normalization for endpoints
        # whose /responses shape diverges from stock OpenAI. Responses payloads
        # are identified by the `input` array (chat-completions use `messages`).
        # Each normalizer is a small, unit-tested pure function. Providers not
        # listed here (openai, nvidia, vercel, xai, azure) take the stock shape.
        if "input" in payload:
            if _looks_like_groq_base_url(base_url):
                return _normalize_groq_responses_payload(payload)
            if _looks_like_sambanova_base_url(base_url):
                return _normalize_sambanova_responses_payload(payload)
            if _looks_like_openrouter_base_url(base_url):
                # OpenRouter's Responses beta requires item id/status fields that
                # LangChain omits; other Responses providers do not.
                return _normalize_openrouter_responses_payload(payload)
            return payload

        # (B) Chat-completions reasoning replay. OpenRouter and OpenRouter-shaped
        # gateways (Vercel AI Gateway, AIHubMix) document assistant-message
        # reasoning replay via `message.reasoning_details` / `message.reasoning`.
        # LangChain stores it in `additional_kwargs` but its serializer drops it.
        # Keep this scoped so direct OpenAI/local providers don't receive unknown
        # message keys.
        if "messages" not in payload:
            return payload

        # OpenRouter-style providers replay reasoning as `reasoning_details` /
        # `reasoning` assistant-message fields.
        if _supports_openrouter_style_reasoning_replay(provider, base_url):
            source_messages = self._convert_input(input_).to_messages()
            for source, wire_message in zip(source_messages, payload["messages"]):
                if (
                    not isinstance(source, AIMessage)
                    or wire_message.get("role") != "assistant"
                ):
                    continue

                if "content" in wire_message:
                    wire_message["content"] = (
                        _strip_inline_thinking_from_responses_content(
                            wire_message.get("content")
                        )
                    )

                extras = source.additional_kwargs or {}
                reasoning_details = extras.get("reasoning_details")
                if reasoning_details:
                    wire_message["reasoning_details"] = (
                        _reasoning_details_for_payload(reasoning_details)
                    )
                    continue

                reasoning = extras.get("reasoning") or extras.get(
                    "reasoning_content"
                )
                if reasoning:
                    wire_message["reasoning"] = reasoning

            return payload

        # (C) Flat `reasoning_content` replay (DeepSeek, Alibaba/Qwen, Baseten,
        # Fireworks, Moonshot). The prior chain of thought rides back as a
        # top-level string on the assistant message. Capture into
        # additional_kwargs already happens on the way in
        # (_convert_chunk_to_generation_chunk).
        flat_replay = _flat_reasoning_content_replay_mode(
            provider, base_url, getattr(self, "model_name", None)
        )
        if flat_replay is not None:
            source_messages = self._convert_input(input_).to_messages()
            for source, wire_message in zip(source_messages, payload["messages"]):
                if (
                    not isinstance(source, AIMessage)
                    or wire_message.get("role") != "assistant"
                ):
                    continue
                reasoning_content = (source.additional_kwargs or {}).get(
                    "reasoning_content"
                )
                if flat_replay == "tool_calls_only":
                    if getattr(source, "tool_calls", None):
                        # Thinking-mode contract (DeepSeek V4 / Qwen3.5 /
                        # Baseten): reasoning_content MUST ride back on tool-call
                        # turns or the provider 400s, or leaks </think> into
                        # content. An empty string satisfies the constraint when
                        # no trace was captured (e.g. pre-feature history).
                        wire_message["reasoning_content"] = reasoning_content or ""
                    else:
                        # deepseek-reasoner 400s if it is present on a non-tool
                        # turn; DashScope says drop it from plain history.
                        wire_message.pop("reasoning_content", None)
                    continue
                if reasoning_content:
                    wire_message["reasoning_content"] = reasoning_content

            return payload

        return payload

    def _create_chat_result(
        self,
        response: Any,
        generation_info: dict | None = None,
    ) -> Any:
        """Capture reasoning on the non-streaming chat-completions path.

        ``super()._create_chat_result`` builds the final ``AIMessage`` for
        ``.invoke()``/``.ainvoke()`` but, like base LangChain, drops provider
        reasoning fields. The streaming converter captures them for
        ``astream()``; without this override the sync ``graph.invoke()`` callers
        (``/chat/sync``, the in-process bot non-streaming fallback, compaction
        summaries) persist an ``AIMessage`` with no reasoning, so a later
        Responses-mode turn on the same thread has nothing to replay. Capture
        here mirrors the streaming path via the shared helper; the wire-send
        decision stays in ``_get_request_payload``. Responses mode takes a
        different constructor (``_construct_lc_result_from_responses_api``) that
        already preserves reasoning items, so it does not reach this method.
        """
        result = super()._create_chat_result(response, generation_info)
        try:
            if isinstance(response, dict):
                response_dict = response
            else:
                response_dict = response.model_dump(
                    exclude={"choices": {"__all__": {"message": {"parsed"}}}}
                )
            choices = response_dict.get("choices") or []
        except Exception:
            logger.debug(
                "reasoning capture: could not introspect non-streaming response",
                exc_info=True,
            )
            return result
        for generation, choice in zip(getattr(result, "generations", []), choices):
            message = getattr(generation, "message", None)
            if not isinstance(message, AIMessage) or not isinstance(choice, dict):
                continue
            raw_message = choice.get("message")
            if isinstance(raw_message, dict):
                _capture_reasoning_into(raw_message, message.additional_kwargs)
        return result

    def _convert_chunk_to_generation_chunk(
        self, chunk, default_chunk_class, base_generation_info
    ):
        generation_chunk = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if generation_chunk is None:
            return None
        try:
            choices = (
                chunk.get("choices")
                or chunk.get("chunk", {}).get("choices")
                or []
            )
            if choices:
                delta = choices[0].get("delta") or {}
                _capture_reasoning_into(
                    delta, generation_chunk.message.additional_kwargs
                )
        except (AttributeError, KeyError, IndexError, TypeError):
            pass  # reasoning metadata shape varies by provider
        try:
            # OpenRouter only (#239): its accounting opt-in puts the billed
            # dollar cost and the cache read/write detail on the final stream
            # chunk's `usage`, which langchain normalizes down to bare token
            # counts (cost and cache_write_tokens are dropped). Stash the raw
            # dict in response_metadata so the accumulated AIMessage carries
            # it to cost_calc (which prefers usage.cost as ground truth).
            # Deliberately NOT done for other OpenAI-compatible providers:
            # some emit usage on EVERY chunk, and langchain-core's
            # merge_dicts (measured on 1.4.0) silently SUMS differing ints
            # and RAISES TypeError on differing floats, so a per-chunk-usage
            # provider would get corrupt token counts and a mid-stream crash
            # the first time two chunks carry a differing cost float. OR
            # sends usage exactly once, on the final chunk.
            raw_usage = chunk.get("usage")
            if isinstance(raw_usage, dict) and _looks_like_openrouter_base_url(
                getattr(self, "openai_api_base", None)
            ):
                generation_chunk.message.response_metadata["usage"] = raw_usage
        except (AttributeError, KeyError, TypeError):
            pass  # usage stash is best-effort; chunk shapes vary by provider
        return generation_chunk

    def _stream(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> Iterator[Any]:
        """Route Responses streams through the OpenRouter-aware adapter."""
        if self._use_responses_api({**kwargs, **self.model_kwargs}):
            yield from self._stream_responses(*args, **kwargs)
        else:
            yield from super()._stream(*args, **kwargs)

    async def _astream(
        self,
        *args: Any,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        """Route async Responses streams through the OpenRouter-aware adapter."""
        if self._use_responses_api({**kwargs, **self.model_kwargs}):
            async for chunk in self._astream_responses(*args, **kwargs):
                yield chunk
        else:
            async for chunk in super()._astream(*args, **kwargs):
                yield chunk

    def _stream_responses(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: Any | None = None,
        **kwargs: Any,
    ):
        """Route OpenRouter Responses stream events through LangChain first."""
        try:
            import openai
            from langchain_openai.chat_models import base as lc_openai_base
            handle_bad_request = getattr(
                lc_openai_base, "_handle_openai_bad_request", None
            )
            handle_api_error = getattr(
                lc_openai_base, "_handle_openai_api_error", None
            )
        except Exception:
            yield from super()._stream_responses(  # type: ignore[attr-defined]
                messages,
                stop=stop,
                run_manager=run_manager,
                **kwargs,
            )
            return

        self._ensure_sync_client_available()
        kwargs["stream"] = True
        payload = self._get_request_payload(messages, stop=stop, **kwargs)
        try:
            if self.include_response_headers:
                raw_context_manager = (
                    self.root_client.with_raw_response.responses.create(**payload)
                )
                context_manager = raw_context_manager.parse()
                headers = {"headers": dict(raw_context_manager.headers)}
            else:
                context_manager = self.root_client.responses.create(**payload)
                headers = {}
            original_schema_obj = kwargs.get("response_format")

            with context_manager as response:
                is_first_chunk = True
                current_index = -1
                current_output_index = -1
                current_sub_index = -1
                has_reasoning = False
                is_openrouter = _looks_like_openrouter_base_url(
                    getattr(self, "openai_api_base", None)
                )
                for chunk in response:
                    metadata = headers if is_first_chunk else {}
                    (
                        current_index,
                        current_output_index,
                        current_sub_index,
                        generation_chunk,
                    ) = _process_responses_stream_chunk(
                        chunk,
                        current_index,
                        current_output_index,
                        current_sub_index,
                        is_openrouter=is_openrouter,
                        schema=original_schema_obj,
                        metadata=metadata,
                        has_reasoning=has_reasoning,
                        output_version=self.output_version,
                    )
                    if generation_chunk:
                        if run_manager:
                            run_manager.on_llm_new_token(
                                generation_chunk.text,
                                chunk=generation_chunk,
                            )
                        is_first_chunk = False
                        if _responses_chunk_indicates_reasoning(generation_chunk):
                            has_reasoning = True
                        yield generation_chunk
        except openai.BadRequestError as e:
            if handle_bad_request:
                handle_bad_request(e)
            else:
                raise
        except openai.APIError as e:
            if handle_api_error:
                handle_api_error(e)
            else:
                raise

    async def _astream_responses(
        self,
        messages: list[Any],
        stop: list[str] | None = None,
        run_manager: Any | None = None,
        **kwargs: Any,
    ):
        """Async OpenRouter Responses stream adapter."""
        try:
            import openai
            from langchain_openai.chat_models import base as lc_openai_base
            handle_bad_request = getattr(
                lc_openai_base, "_handle_openai_bad_request", None
            )
            handle_api_error = getattr(
                lc_openai_base, "_handle_openai_api_error", None
            )
        except Exception:
            async for chunk in super()._astream_responses(  # type: ignore[attr-defined]
                messages,
                stop=stop,
                run_manager=run_manager,
                **kwargs,
            ):
                yield chunk
            return

        kwargs["stream"] = True
        payload = self._get_request_payload(messages, stop=stop, **kwargs)
        try:
            if self.include_response_headers:
                raw_context_manager = (
                    await self.root_async_client.with_raw_response.responses.create(
                        **payload
                    )
                )
                context_manager = raw_context_manager.parse()
                headers = {"headers": dict(raw_context_manager.headers)}
            else:
                context_manager = await self.root_async_client.responses.create(
                    **payload
                )
                headers = {}
            original_schema_obj = kwargs.get("response_format")

            async with context_manager as response:
                is_first_chunk = True
                current_index = -1
                current_output_index = -1
                current_sub_index = -1
                has_reasoning = False
                is_openrouter = _looks_like_openrouter_base_url(
                    getattr(self, "openai_api_base", None)
                )
                async for chunk in response:
                    metadata = headers if is_first_chunk else {}
                    (
                        current_index,
                        current_output_index,
                        current_sub_index,
                        generation_chunk,
                    ) = _process_responses_stream_chunk(
                        chunk,
                        current_index,
                        current_output_index,
                        current_sub_index,
                        is_openrouter=is_openrouter,
                        schema=original_schema_obj,
                        metadata=metadata,
                        has_reasoning=has_reasoning,
                        output_version=self.output_version,
                    )
                    if generation_chunk:
                        if run_manager:
                            await run_manager.on_llm_new_token(
                                generation_chunk.text,
                                chunk=generation_chunk,
                            )
                        is_first_chunk = False
                        if _responses_chunk_indicates_reasoning(generation_chunk):
                            has_reasoning = True
                        yield generation_chunk
        except openai.BadRequestError as e:
            if handle_bad_request:
                handle_bad_request(e)
            else:
                raise
        except openai.APIError as e:
            if handle_api_error:
                handle_api_error(e)
            else:
                raise


def _get_chat_openai_with_reasoning():
    """Return the stable, importable ChatOpenAI reasoning subclass."""
    return ChatOpenAIWithReasoning


def create_llm(config: LLMConfig) -> BaseChatModel:
    """
    Create an LLM instance based on configuration.

    Args:
        config: LLMConfig with provider settings

    Returns:
        A LangChain chat model ready to use

    Raises:
        ValueError: If provider is unknown or config is invalid
    """
    if config.custom_llm is not None:
        return config.custom_llm

    provider = normalize_llm_provider(config.provider)
    if provider != config.provider:
        config = dataclass_replace(config, provider=provider)
    provider_route = resolve_provider_route(
        provider,
        route_override=getattr(config, "provider_route", None),
    )
    if provider_route != getattr(config, "provider_route", None):
        config = dataclass_replace(config, provider_route=provider_route)

    _warn_if_unverified_provider(provider)

    if (
        config.openai_api_mode
        and not is_openai_compatible_provider(config.provider)
        and config.provider_route != "openai_compat"
        and config.openai_api_mode != "responses"
    ):
        # DEBUG, not WARNING: a global OPENAI_API_MODE alongside a
        # non-OpenAI per-thread provider is a normal configuration (the
        # antigravity native route made it the default path on some
        # deployments), and this fires per turn.
        logger.debug(
            "[LLM] Ignoring openai_api_mode=%s for non-OpenAI-compatible provider %s",
            config.openai_api_mode,
            config.provider,
        )

    if config.provider == "openrouter" and config.provider_route != "anthropic_messages":
        # The anthropic_messages route (opt-in per thread) falls through to the
        # generic gateway branch below, which targets openrouter.ai/api/v1/messages
        # via langchain-anthropic for native thinking blocks. Every other
        # OpenRouter selection uses the dedicated OpenAI-compat factory.
        return _create_openrouter_llm(config)
    elif config.provider == "openai":
        return _create_openai_llm(config)
    elif config.provider == "anthropic":
        return _create_anthropic_llm(config)
    elif config.provider_route == "anthropic_messages" and provider_supports_route(
        config.provider,
        "anthropic_messages",
    ):
        # Route a gateway's Claude models through langchain-anthropic against the
        # gateway's own /v1/messages endpoint (native thinking + signatures).
        # Resolve the gateway's key/base_url the same way the openai_compat path
        # does, so _create_anthropic_llm targets the gateway, not api.anthropic.com.
        gateway_key = config.api_key or resolve_provider_api_key(config.provider)
        if not gateway_key and not provider_requires_api_key(config.provider):
            gateway_key = "not-needed"
        resolved = dataclass_replace(
            config,
            api_key=gateway_key,
            base_url=resolve_provider_base_url(
                config.provider,
                configured_base_url=config.base_url,
                provider_route="anthropic_messages",
            ),
        )
        return _create_anthropic_llm(resolved)
    elif config.provider_route == "openai_compat" and provider_supports_route(
        config.provider,
        "openai_compat",
    ):
        return _create_openai_compatible_llm(config)
    elif config.provider == "google":
        return _create_google_genai_llm(config)
    elif config.provider == "bedrock":
        return _create_bedrock_llm(config)
    elif config.provider == "ollama":
        return _create_ollama_native_llm(config)
    elif is_openai_compatible_provider(config.provider):
        return _create_openai_compatible_llm(config)
    elif config.provider == "custom":
        if config.custom_llm is None:
            raise ValueError("Custom provider requires custom_llm to be set")
        return config.custom_llm
    else:
        raise ValueError(f"Unknown provider: {config.provider}")


# Client libraries the factories above import lazily (langchain_openai is a
# module-level import, so the OpenAI-shaped routes are warm already).
_LAZY_CLIENT_MODULES = {
    "google": "langchain_google_genai",
    "bedrock": "langchain_aws",
    "ollama": "langchain_ollama",
}


def lazy_client_module(
    provider: Optional[str], provider_route: Optional[str] = None
) -> Optional[str]:
    """The lazily imported client library ``create_llm`` would load, or None.

    Mirrors ``create_llm``'s dispatch so a startup warm imports exactly what
    the first turn on the default provider would.
    """
    try:
        name = normalize_llm_provider(provider or "")
        route = resolve_provider_route(name, route_override=provider_route)
    except Exception:  # noqa: BLE001 - an unknown provider has nothing to warm.
        return None
    if name == "anthropic" or (
        route == "anthropic_messages" and provider_supports_route(name, "anthropic_messages")
    ):
        return "langchain_anthropic"
    if route == "openai_compat" and provider_supports_route(name, "openai_compat"):
        return None
    return _LAZY_CLIENT_MODULES.get(name)


def warm_provider_client(
    provider: Optional[str], provider_route: Optional[str] = None
) -> Optional[str]:
    """Import the default provider's client library ahead of the first turn.

    The LLM is built on the API's event loop, so a cold import there stalls
    every request. The first one after an install or upgrade is the worst
    case: ``uv tool install`` does not precompile bytecode, and compiling the
    anthropic SDK's ~870 modules on import was measured at 30s on Windows
    (2026-11-24). Blocking; callers run it off the loop. Returns the module
    imported, or None when there was nothing to warm.
    """
    module = lazy_client_module(provider, provider_route)
    if module is None:
        return None
    importlib.import_module(module)
    return module


# The Anthropic SDK refuses a NON-streaming request whose max_tokens implies
# more than ten minutes of generation, raising ValueError before the call is
# made (anthropic/_base_client.py::_calculate_nonstreaming_timeout):
#
#     expected_time = 3600 * max_tokens / 128_000
#     if expected_time > 600: raise ValueError("Streaming is required ...")
#
# which puts the ceiling at exactly 21333. Streaming has no such limit: the
# guard is skipped entirely when stream=True.
#
# WHICH OF OUR PATHS THIS BITES, AND WHY READING langchain's SOURCE MISLEADS.
# Measure what `_create_anthropic_llm` RETURNS; a bare ChatAnthropic answers a
# different question.
#
# The guard is gated on `self._client.timeout == DEFAULT_TIMEOUT`. langchain
# passes `timeout=None` explicitly for both of its clients, which defeats that
# check, so on a BARE ChatAnthropic the guard really is dead code. Two separate
# reviews read langchain's source, concluded exactly that, and were wrong about
# US: the factory below does not return a bare ChatAnthropic. Our subclass
# overrides `_async_client` to keep the SDK HTTP pool loop-local, and that
# override POPS `timeout` when it is None (search
# `_nymeria_uses_instance_async_client` below). Popping it makes the SDK see
# NOT_GIVEN, substitute DEFAULT_TIMEOUT, and ARM the guard. We arm it ourselves,
# on the async client only. Measured on both the pin (anthropic==0.102.0,
# langchain-anthropic==1.4.3) and 0.97.0/1.4.2, 2026-07-15:
#
#     _create_anthropic_llm(...)._client.timeout       -> None  (DISARMED)
#     _create_anthropic_llm(...)._async_client.timeout -> DEFAULT_TIMEOUT (ARMED)
#
# So at max_tokens above the ceiling: sync .invoke() reaches the network, async
# .astream() reaches the network (stream=True exempts it), and async .ainvoke()
# RAISES. Async-non-streaming is the only path that breaks, and it is the path
# `nym.llm`, structured output, callable threads and RAG quality all use.
#
# Do not take this comment's word for it. test_provider_max_tokens.py pins
# REACHABILITY functionally (build via the factory; assert ainvoke raises above
# the ceiling and does NOT at the clamped value) as well as the constant, so if
# the `_async_client` override, langchain, or the SDK moves, a test fails
# instead of this prose quietly becoming a lie.
NONSTREAMING_MAX_OUTPUT_TOKENS = 21_333

# Anthropic's floor for legacy `thinking.budget_tokens`, which must also stay
# strictly below max_tokens. Both halves matter: they make any max_tokens at or
# below this value unsatisfiable with thinking enabled.
MIN_THINKING_BUDGET_TOKENS = 1024

# The lowest value langchain-anthropic can invent for max_tokens (its
# `_FALLBACK_MAX_OUTPUT_TOKENS`). Used as the degrade value when we cannot read
# its profile table at all: see langchain_fallback_max_tokens for why the
# polarity matters.
_LANGCHAIN_MIN_INVENTED_MAX_TOKENS = 4096


def _model_nonstreaming_ceiling(model: str) -> Optional[int]:
    """The SDK's per-model non-streaming cap, if it pins one for ``model``.

    The guard has a second clause the formula above does not cover: the SDK
    carries a table of models whose non-streaming cap is lower still (the
    claude-opus-4 and opus-4-1 families sit at 8192), and `messages.create`
    passes `MODEL_NONSTREAMING_TOKENS.get(model)` into the same check. Read it
    from the SDK rather than copying the numbers here, so the table cannot go
    stale on a dependency bump. Vendor internals, hence the defensive import:
    an unknown model, a renamed constant or a restructured SDK all mean "no
    extra pin", which is the pre-existing behaviour.
    """
    try:
        from anthropic._constants import MODEL_NONSTREAMING_TOKENS
    except Exception:  # noqa: BLE001
        return None
    value = MODEL_NONSTREAMING_TOKENS.get(model)
    return int(value) if isinstance(value, int) and value > 0 else None


def anthropic_probe_base_url(config: "LLMConfig") -> Optional[str]:
    """The Anthropic ``/v1/messages`` endpoint to probe, or None if there isn't one.

    SECURITY GATE, not a tidy-up. The ceiling probe posts Anthropic-shaped
    headers (``x-api-key`` + ``anthropic-version``) to ``{base_url}/v1/messages``
    and reads an Anthropic-worded error out of the response. Against any other
    vendor that request is meaningless AND harmful: it hands that vendor's
    credential to whatever host ``base_url`` names, and when ``base_url`` is
    unset it defaulted to ``api.anthropic.com``, so an OpenAI / Google /
    OpenRouter key went straight to Anthropic. That was measured, not theorised.

    So the gate lives HERE, at the resolver every caller shares, rather than in
    each caller: a call site that forgets to pass ``probe=False`` for a
    non-Anthropic config now gets None and no egress, instead of leaking.
    Returning the URL (rather than a bool) keeps the "is it Anthropic" decision
    and the "where do we send it" decision in one place, so they cannot drift
    apart into a gate that passes while the URL still points somewhere wrong.
    """
    try:
        provider = normalize_llm_provider(config.provider)
    except Exception:  # noqa: BLE001
        return None

    speaks_anthropic = provider == "anthropic"
    if not speaks_anthropic:
        try:
            route = resolve_provider_route(
                provider, route_override=getattr(config, "provider_route", None)
            )
            speaks_anthropic = route == "anthropic_messages" and provider_supports_route(
                provider, "anthropic_messages"
            )
        except Exception:  # noqa: BLE001
            return None

    if not speaks_anthropic:
        return None
    if config.base_url:
        # A gateway (CLIProxy and friends) serving Claude over its own
        # /v1/messages. Probing it with its own key is the intended case.
        return config.base_url
    # No base_url: only the native provider implies Anthropic's own endpoint.
    # A gateway route with no base_url must NOT fall back to api.anthropic.com
    # carrying the gateway's credential.
    return "https://api.anthropic.com" if provider == "anthropic" else None


def resolve_max_output_tokens(
    config: LLMConfig,
    *,
    probe: bool = False,
) -> Optional[int]:
    """Resolve the output-token ceiling to send for ``config``.

    An explicit setting always wins. Otherwise the model's true maximum is
    DISCOVERED rather than hardcoded per slug, because every table-driven
    source is wrong sooner or later: a curated table needs hand-maintenance, a
    vendored community catalog goes stale (and can be wrong even at head), and
    both are blank for any model newer than the data. Order:

    1. Live provider metadata (the provider's own /models response).
    2. The vendored catalog tier.
    3. The provider itself, via ``probe_max_output_tokens`` (opt-in, since it
       speaks the Anthropic dialect). This is the only tier that works through
       a metadata-blind gateway such as CLIProxy.

    The probe result is returned RAW, deliberately. Tiers 1-2 run through
    ``get_max_output_tokens``, which caps its answer at 50% of the context
    window; the probe does not, and a review flagged that inconsistency. It is
    intentional. That cap is computed from a GUESSED context length, and the
    guess is wrong for exactly the models the probe exists to serve: measured
    2026-07-15, claude-sonnet-5 and claude-fable-5 both guess a 128k context
    (truth: 1M), so the cap would halve their probed-and-verified 128000
    ceiling to 64000, while changing nothing for opus-4-8 or haiku-4-5 whose
    guesses are right. Capping a measured value with a guessed one is the
    failure mode this whole module exists to end. If the cap is worth keeping,
    the fix belongs in tier 2, not here.

    Returns None only when nothing knows, in which case the caller must not
    send max_tokens at all and the client library's own default silently
    applies. That is logged at WARNING because it is precisely the condition
    that capped every Claude turn at langchain-anthropic's 4096 fallback for
    two and a half weeks without emitting a single diagnostic.

    WHY ONLY SOME FACTORIES CALL THIS (do not "fix" the asymmetry):

    Leaving max_tokens unset is normally the CORRECT dynamic behaviour. The
    parameter is omitted from the request, the provider applies its own
    server-side default, and that default is both current and generous (for
    OpenAI-shaped APIs it is effectively the model's remaining context). No
    catalog can beat it, and forcing a value from a stale table can only cap
    the model LOWER than the provider would have.

    langchain-anthropic is the sole exception: its ``set_default_max_tokens``
    validator substitutes ``_FALLBACK_MAX_OUTPUT_TOKENS = 4096`` whenever its
    bundled profile table does not recognise the model, so the request never
    reaches Anthropic blank and the server default never gets a chance to
    apply. Measured 2026-07-15: anthropic -> 4096; openai, google-genai,
    ollama and bedrock all -> None. That is why the Anthropic factory must
    resolve a real ceiling and the others must not.
    """
    if config.max_tokens is not None:
        return config.max_tokens

    model = config.model or ""
    limit: Optional[int] = None
    try:
        from nymeria.config.model_capabilities import get_max_output_tokens
        limit = get_max_output_tokens(model)
    except Exception as e:
        logger.debug(f"Could not look up model output limit: {e}")

    if limit is None and probe and config.api_key:
        probe_url = anthropic_probe_base_url(config)
        if probe_url:
            try:
                from nymeria.config.model_capabilities import probe_max_output_tokens
                limit = probe_max_output_tokens(
                    model,
                    base_url=probe_url,
                    api_key=config.api_key,
                )
            except Exception as e:
                logger.debug(f"max_tokens probe unavailable for {model}: {e}")

    if limit:
        logger.info(
            f"[LLM] max_tokens not set, using model limit: {limit} for {model}"
        )
        return limit

    logger.warning(
        f"[LLM] No output ceiling known for {model} and the provider did not "
        f"report one. Falling back to the client library's own default, which "
        f"can sit far below the model's real limit (langchain-anthropic uses "
        f"4096). Set LLM_MAX_TOKENS to override."
    )
    return None


def langchain_fallback_max_tokens(model: str) -> Optional[int]:
    """What langchain-anthropic will invent if we send no ``max_tokens``.

    Anthropic is the one provider where omitting the parameter does NOT reach
    the server blank: `set_default_max_tokens` fills it from a bundled profile
    table, falling back to `_FALLBACK_MAX_OUTPUT_TOKENS` (4096) for any model
    the pinned library has not heard of. That substitution is the entire reason
    this module resolves a ceiling at all.

    It matters a second time for legacy `thinking.budget_tokens`, which must
    stay below whatever `max_tokens` ends up on the wire. When no tier knows
    the ceiling we omit the parameter and the invented value applies, so the
    budget has to be sized against THAT rather than against nothing. Asking the
    library what it will do is the only way to keep the invariant
    unconditional; the alternative is guessing, which is how the 4096 bug
    happened.

    Reads vendor privates, so it degrades rather than raises. Note the POLARITY
    of that degrade: it returns the documented 4096 floor, NOT None. None would
    make the caller skip the budget clamp entirely, so a mere library rename
    would ship `budget_tokens` above an invented cap and hard-400 every turn.
    4096 is the lowest value langchain can invent, so sizing against it is
    always safe and at worst costs a smaller thinking budget until someone
    notices. Degrade, never crash: the same rule instance_max_output_tokens
    follows.
    """
    try:
        from langchain_anthropic.chat_models import (  # type: ignore[attr-defined]
            _FALLBACK_MAX_OUTPUT_TOKENS,
            _get_default_model_profile,
        )
    except Exception:  # noqa: BLE001
        return _LANGCHAIN_MIN_INVENTED_MAX_TOKENS
    try:
        profile = _get_default_model_profile(model) or {}
    except Exception:  # noqa: BLE001
        profile = {}
    value = profile.get("max_output_tokens", _FALLBACK_MAX_OUTPUT_TOKENS)
    if isinstance(value, int) and value > 0:
        return int(value)
    return _LANGCHAIN_MIN_INVENTED_MAX_TOKENS


def instance_max_output_tokens(resolved: Optional[int], model: str = "") -> Optional[int]:
    """Clamp a resolved ceiling to what is safe for ANY caller of the instance.

    A single ChatAnthropic instance is reached by many call paths: both graph
    nodes, `nym.llm`, structured output, callable threads, RAG quality checks.
    Several of those are async non-streaming, which is precisely the shape the
    SDK guard rejects (see NONSTREAMING_MAX_OUTPUT_TOKENS above).

    So the instance carries the SAFE value and streaming opts UP
    (``streaming_call_kwargs``), rather than the instance carrying the true
    maximum and every non-streaming caller having to remember to clamp down.
    That polarity matters: the first shape degrades (a smaller cap) if a caller
    is overlooked, the second one crashes. A default that silently bites the
    caller who did not know to think about it is the exact shape of the 4096
    bug this module now guards against.
    """
    if resolved is None:
        return None
    ceiling = NONSTREAMING_MAX_OUTPUT_TOKENS
    per_model = _model_nonstreaming_ceiling(model) if model else None
    if per_model is not None:
        ceiling = min(ceiling, per_model)
    return min(resolved, ceiling)


def streaming_call_kwargs(candidate: Any, resolved: Optional[int]) -> Dict[str, Any]:
    """Per-call kwargs raising a STREAMING request to the model's true ceiling.

    Streaming is exempt from the SDK's non-streaming guard (both its clauses),
    so the interactive path (which is every user-facing turn) can carry the
    full ceiling even though the shared instance is pinned to the safe value.
    No-op when nothing was clamped, and on every non-Anthropic provider.
    """
    model = getattr(candidate, "bound", candidate)
    try:
        from langchain_anthropic import ChatAnthropic
    except ImportError:
        return {}
    if not isinstance(model, ChatAnthropic):
        return {}
    model_name = getattr(model, "model", "") or ""
    if resolved is None:
        # Mirror the factory: when no tier knew the ceiling, the instance was
        # clamped against the cap LANGCHAIN invented, so streaming has to opt
        # back up to that same invention or it would sit at the clamp (e.g.
        # 8192 for claude-opus-4-0 instead of the 32000 it can actually do).
        # Resolved AFTER the isinstance gate on purpose: this is only ever
        # meaningful for a ChatAnthropic candidate.
        resolved = langchain_fallback_max_tokens(model_name)
    if resolved is None:
        return {}
    # Ask the clamp itself whether anything was taken away, rather than
    # re-deriving the ceiling here. The two must never disagree: a per-model
    # pin can clamp a ceiling that is already under
    # NONSTREAMING_MAX_OUTPUT_TOKENS, so testing against that constant alone
    # would silently strand such a model at the clamped value.
    if instance_max_output_tokens(resolved, model_name) == resolved:
        return {}
    return {"max_tokens": resolved}


def create_llm_with_tools(config: LLMConfig, tools: List[BaseTool]) -> BaseChatModel:
    """
    Create an LLM with tools bound to it.

    Args:
        config: LLMConfig with provider settings
        tools: List of tools to bind

    Returns:
        LLM with tools bound (can generate tool_calls)
    """
    llm = create_llm(config)

    if tools:
        # For OpenRouter: check if model reports supported_parameters and skip
        # bind_tools if "tools" is positively excluded. If no support data,
        # assume tools are supported (conservative policy).
        if config.provider == "openrouter":
            try:
                from nymeria.config.model_capabilities import get_supported_parameters
                supported = get_supported_parameters(config.model)
                if supported and "tools" not in supported:
                    logger.warning(
                        f"[LLM] Model {config.model} does not list 'tools' in supported_parameters — "
                        f"skipping bind_tools. Agent will respond in text only."
                    )
                    return llm
            except Exception as e:
                logger.debug(f"Could not check tool support: {e}")

        # Sort tools by name length descending so prefix-overlapping names
        # (e.g. `nym_todo` vs `nym_todo_list`) are presented longest-first in the
        # generated tool-call grammar. This prevents a streaming-mode parser
        # bug in llama.cpp's peg-native where the parser commits to the
        # shorter prefix (`nym_todo`) on partial input, then backtracks to the
        # longer name (`nym_todo_list`) and emits a duplicate `name` field in
        # the streamed delta. Standard OpenAI streaming clients accumulate
        # tool_call name deltas by concatenation, producing mangled names
        # like `nym_todonym_todo_list` reaching the agent graph.
        # Upstream bug filed against ggml-org/llama.cpp — this sort is a
        # harmless client-side workaround (tool order does not affect model
        # behavior, only the grammar ordering llama.cpp derives from it).
        #
        # INDEPENDENTLY LOAD-BEARING for Anthropic prompt caching: part of
        # the tool set (the extras beyond the ordered core list) reaches
        # here through set iteration (select_tools_for_graph), whose order
        # varies per interpreter under hash randomization (PYTHONHASHSEED
        # is unset in production), and tools[] is the FIRST segment of the
        # cache prefix (tools -> system -> messages), so an unsorted list
        # would bust the entire prompt cache on every process restart. Keep
        # this sort even if the llama.cpp bug above is fixed; the ratchet
        # is tests/test_tool_bind_order.py. Verified 2026-08-21
        # (shipped/07).
        sorted_tools = sorted(tools, key=lambda t: (-len(t.name), t.name))

        return llm.bind_tools(sorted_tools)

    return llm


def _create_openrouter_llm(config: LLMConfig) -> BaseChatModel:
    """Create OpenRouter LLM (OpenAI-compatible API)."""
    if not config.api_key:
        raise ValueError("OpenRouter requires OPENROUTER_API_KEY")

    # None means "use the provider's registry default" (OpenRouter's is
    # chat_completions: stable, and its OpenAI-compat path already round-trips
    # signed reasoning via reasoning_details). An explicit per-thread choice of
    # "responses" opts into the beta Responses endpoint.
    api_mode = config.openai_api_mode or provider_default_api_mode(config.provider)
    kwargs = {
        "model": config.model,
        "api_key": config.api_key,
        "base_url": config.base_url or "https://openrouter.ai/api/v1",
        "max_retries": 0,
    }

    # Temperature: only send if not None (None = let OpenRouter apply model defaults)
    if config.temperature is not None:
        kwargs["temperature"] = config.temperature

    # HTTP read timeout — prevents hanging on stalled OpenRouter connections.
    if config.request_timeout is not None:
        kwargs["timeout"] = config.request_timeout

    # Was the only factory that resolved an unset cap; the logic now lives in
    # resolve_max_output_tokens and every provider shares it.
    resolved_max_tokens = resolve_max_output_tokens(config)
    if resolved_max_tokens is not None:
        kwargs["max_tokens"] = resolved_max_tokens

    if config.top_p is not None:
        kwargs["top_p"] = config.top_p
    if config.frequency_penalty is not None:
        kwargs["frequency_penalty"] = config.frequency_penalty
    if config.presence_penalty is not None:
        kwargs["presence_penalty"] = config.presence_penalty

    # Check supported_parameters for smart gating.
    # Conservative policy: only skip a param when we have positive data saying
    # it's unsupported. If cache is empty, no gates activate.
    supported: set = set()
    has_support_data = False
    try:
        from nymeria.config.model_capabilities import get_supported_parameters
        supported = get_supported_parameters(config.model)
        has_support_data = bool(supported)
    except Exception as e:
        logger.debug(f"Could not fetch supported_parameters: {e}")

    # OpenRouter's unified reasoning config accepts effort values up to xhigh
    # plus "none"; "max" maps onto xhigh and explicit "off" sends effort
    # "none" so reasoning is actively disabled instead of left at the
    # upstream model default (and wins over extended_thinking=True).
    effort_text = str(config.reasoning_effort or "").strip().lower()
    reasoning_disabled = effort_text == "off"
    reasoning_requested = (
        config.extended_thinking or config.reasoning_effort is not None
    ) and not reasoning_disabled
    effort_value = "xhigh" if effort_text == "max" else effort_text

    if api_mode == "responses":
        kwargs["use_responses_api"] = True
        kwargs["output_version"] = "responses/v1"
        kwargs["store"] = False

        if reasoning_disabled or reasoning_requested:
            if not has_support_data or "reasoning" in supported:
                if reasoning_disabled:
                    # No summary key: there is no reasoning to summarize.
                    kwargs["reasoning"] = {"effort": "none"}
                else:
                    kwargs["reasoning"] = {
                        "summary": "auto",
                        "effort": effort_value or "medium",
                    }
            else:
                logger.warning(
                    f"[LLM] Skipping reasoning config for {config.model} — "
                    f"'reasoning' not in supported_parameters"
                )

        logger.info(
            "[LLM] OpenRouter Responses API mode enabled for %s; "
            "replaying full checkpointed history",
            config.model,
        )
    # Chat-completions explicit "off": mirror of the enabled extra_body shape
    # with enabled=false and effort "none" so reasoning is actively disabled.
    elif reasoning_disabled:
        if not has_support_data or "reasoning" in supported:
            kwargs["extra_body"] = {
                "reasoning": {"enabled": False, "effort": "none"}
            }
    # Build OpenRouter chat-completions reasoning config for extra_body.
    # Sent whenever reasoning is requested (extended thinking on, or an
    # explicit effort level alone, matching the Responses branch) AND the
    # model supports reasoning (or we have no support data to say otherwise).
    elif reasoning_requested:
        if not has_support_data or "reasoning" in supported:
            reasoning_config = {"enabled": True}
            if effort_value:
                reasoning_config["effort"] = effort_value
            kwargs["extra_body"] = {"reasoning": reasoning_config}
        else:
            logger.warning(
                f"[LLM] Skipping reasoning config for {config.model} — "
                f"'reasoning' not in supported_parameters"
            )

    # Other provider-specific params that aren't first-class ChatOpenAI fields
    model_kwargs = {}
    if config.top_k is not None:
        model_kwargs["top_k"] = config.top_k
    if model_kwargs:
        kwargs["model_kwargs"] = model_kwargs

    # Merged AFTER the reasoning branches above, which ASSIGN extra_body
    # wholesale and would clobber earlier merges (backlog #239, evidence in the
    # maintainer's provider-caching status notes):
    #
    # - session_id: OpenRouter's sticky-routing key. Pins follow-up requests
    #   to the warm upstream endpoint under provider fan-out so prefix-cache
    #   reads actually hit (10-minute inactivity expiry, harmless otherwise:
    #   OR only activates stickiness when cache pricing wins). Reuses the
    #   same stable per-conversation key the OpenAI factory sends as
    #   prompt_cache_key; OR reads session_id as the primary field.
    # - usage accounting: with a custom base URL langchain-openai never
    #   defaults stream_usage on, so streaming OR turns carried NO usage at
    #   all ([COST] was blind on the whole route). OR's own opt-in returns
    #   usage in the final stream chunk including cache read/write detail
    #   and OR's billed dollar cost, which cost_calc prefers as ground
    #   truth. Chat-completions mode only: the Responses beta's tolerance
    #   of the field is undocumented, and its response.completed usage
    #   covers TOKEN COUNTS only (langchain rebuilds response_metadata
    #   from a key allowlist there), so in responses mode cache READS are
    #   visible but OR's billed cost and cache_write_tokens are not:
    #   known, accepted observability gap on that opt-in beta mode.

    if config.prompt_cache_key:
        _merge_extra_body(kwargs, {"session_id": config.prompt_cache_key})
    if api_mode != "responses":
        _merge_extra_body(kwargs, {"usage": {"include": True}})

    _attach_loop_local_openai_async_http_client(kwargs)
    return ChatOpenAIWithReasoning(**kwargs)


_OPENAI_GPT5_MINOR_RE = re.compile(r"gpt-5\.(\d+)")
_OPENAI_O_SERIES_RE = re.compile(r"(?:^|/)o\d")


def _openai_reasoning_effort_value(model: str, effort: str) -> str | None:
    """Map Nymeria's effort scale onto OpenAI's reasoning effort values.

    Returns the wire value, or None when the reasoning parameter must be
    omitted entirely (unknown models with effort "off").
    Unsupported values HARD-400 on OpenAI, so over-asks degrade to the
    model's ceiling here as a defensive fallback; the real per-model clamp
    happens upstream in agent_llm_config. Gemini ids reach this path via
    CLIProxy's gemini-cli/antigravity channels, whose thinking-level
    validation is also a hard 400 (never a clamp), so the gemini branch
    mirrors _google_reasoning_efforts exactly.
    """
    model_text = (model or "").strip().lower()
    effort_text = (effort or "").strip().lower()
    is_codex = "codex" in model_text
    is_o_series = bool(_OPENAI_O_SERIES_RE.search(model_text))
    is_pro = "gpt-5" in model_text and "-pro" in model_text
    minor_match = _OPENAI_GPT5_MINOR_RE.search(model_text)
    if minor_match:
        gpt5_minor = int(minor_match.group(1))
    elif "gpt-5" in model_text:
        gpt5_minor = 0
    else:
        gpt5_minor = None
    supports_xhigh = "codex-max" in model_text or (
        gpt5_minor is not None
        and gpt5_minor >= 2
        and not (is_codex and ("mini" in model_text or "spark" in model_text))
    )

    if is_pro:
        # Pro models reject the lower tiers: gpt-5-pro accepts only "high";
        # gpt-5.2-pro and later list medium/high/xhigh. Reasoning cannot be
        # disabled, so off/low degrade to the model's floor.
        if gpt5_minor is not None and gpt5_minor >= 2:
            if effort_text in {"xhigh", "max"}:
                return "xhigh"
            if effort_text in {"off", "low"}:
                return "medium"
            return effort_text or "high"
        return "high"

    if _grok_lacks_reasoning_effort(model_text):
        # CLIProxy's grok channel rides this factory too, and the
        # grok-4/-fast/4.1 lineage 400s on ANY reasoning_effort value (the
        # compat factory guards the same fact with the same predicate).
        return None
    if "grok" in model_text:
        # The CLIProxy xai channel hard-400s xhigh/max on its openai-family
        # surfaces (strict same-family validation, never a clamp; xai
        # channel audit 2026-08-07), so emit only the four levels the
        # registry declares. Off is the explicit "none": grok-4.3 has a
        # real none level, and on the none-less models the proxy floors
        # ModeNone to the lowest level, matching the ladder that no longer
        # advertises off there. Omission is worse on the chat wire (the
        # proxy injects effort medium when the field is absent). The
        # DIRECT xai provider deliberately keeps its own arm in
        # _apply_chat_reasoning_toggles: api.x.ai validates differently
        # from the proxy channel and cannot be live-tested from here.
        if effort_text == "off":
            return "none"
        if effort_text in {"xhigh", "max"}:
            return "high"
        if effort_text in {"low", "medium", "high"}:
            return effort_text
        if not effort_text:
            return "medium"
        # minimal or any unrecognized token. Reachable despite the schema:
        # the per-thread config file is file_write-editable and the clamp
        # passes unknown tokens through unchanged. The proxy hard-400s
        # unknown level strings on the openai-family surfaces and the
        # conductor burns every credential retrying a deterministic 400,
        # so emit only known levels; the floor is the least-wrong stand-in.
        return "low"
    if "kimi" in model_text:
        # CLIProxy's kimi channel (identity chat wire). Off must be the
        # explicit "none": the proxy maps it to Moonshot's
        # thinking:{type:"disabled"}, while omission leaves the model
        # thinking invisibly, billed and undisplayed (kimi channel audit
        # 2026-08-07). The registry levels are low|high (k3 adds max); an
        # unrecognized level string is the channel's only hard 400, so
        # emit only known ones.
        if effort_text == "off":
            return "none"
        if effort_text in {"low", "minimal"}:
            # minimal is reachable only from file-authored configs (the
            # schema rejects it; the clamp passes unknown tokens through);
            # the floor is the honest mapping, not the high fallthrough.
            return "low"
        if effort_text in {"xhigh", "max"} and "kimi-k3" in model_text:
            return "max"
        # medium and above land on high (registry has no medium level;
        # explicit beats the proxy's nearest-level clamp). Unrecognized
        # tokens also land here: an unknown level string is this channel's
        # only hard 400, so never emit one.
        return "high"
    if model_text.startswith(("gpt-4", "gpt-3.5", "chatgpt")):
        # Non-reasoning OpenAI chat models reject the parameter outright
        # (400 "Unrecognized request argument"); nothing can be sent at
        # any effort, including the extended_thinking-only default.
        return None
    if "gemini" in model_text:
        # CLIProxy's Gemini channels (gemini-cli previews, antigravity
        # -high/-low ids). Two wire facts drive every line (surface audit
        # 2026-08-05): unsupported thinking levels are a hard 400, and
        # omitting the parameter does not disable thinking, it leaves the
        # model thinking invisibly (includeThoughts defaults false, so the
        # tokens are billed and never shown).
        if effort_text == "off":
            # The explicit disable value. ModeNone bypasses level
            # validation entirely, so it is safe on every model: it truly
            # disables thinking where allowed (2.5 flash family) and
            # floors to the lowest LEVEL with includeThoughts false on
            # 3.x (hidden, minimal, but not zero).
            return "none"
        if "gemini-3" in model_text or "gemini-4" in model_text:
            if "flash" in model_text:
                # Flash lineage tops out at high (no xhigh level exists).
                if effort_text in {"xhigh", "max"}:
                    return "high"
                return effort_text or "medium"
            # Pro, and any 3.x+ id that is neither pro nor flash, accepts
            # low/high ONLY per the registry; medium and above land on
            # high (mirrors clamp_reasoning_effort's gap rule).
            if effort_text in {"low", "high"}:
                return effort_text
            if effort_text in {"medium", "xhigh", "max"}:
                return "high"
            return "low"
        # 2.5 and earlier are budget-based upstream (every level converts to
        # a budget) and need no arm of their own: only the "off" -> "none"
        # line above is gemini-specific; the generic tail below already caps
        # xhigh/max at "high" for non-gpt-5 ids.

    if effort_text == "off":
        if is_o_series:
            # o-series cannot disable reasoning, and omitting the parameter
            # would let it reason at its default medium; lowest tier instead.
            # The upstream clamp already maps off to low for o-series, so
            # this is a defensive fallback for unclamped callers.
            return "low"
        if is_codex:
            # Codex models cannot disable reasoning; lowest tier instead.
            return "low"
        if gpt5_minor is not None and gpt5_minor >= 1:
            return "none"
        if gpt5_minor is not None:
            return "minimal"
        return None
    if effort_text in {"xhigh", "max"}:
        return "xhigh" if supports_xhigh else "high"
    return effort_text or "medium"


def _create_openai_llm(config: LLMConfig) -> BaseChatModel:
    """Create direct OpenAI LLM."""
    base_url = _normalize_openai_base_url(config.base_url) if config.base_url else None
    api_key = config.api_key or os.getenv("OPENAI_API_KEY")
    if not api_key and base_url and is_local_llm_base_url(base_url):
        api_key = "not-needed"
    if not api_key:
        raise ValueError("OpenAI requires OPENAI_API_KEY")

    kwargs = {
        "model": config.model,
        "api_key": api_key,
        "max_retries": 0,
        # Direct OpenAI and the CLIProxy Codex sidecar both ride this path;
        # neither does flat reasoning_content replay, but tagging the id keeps
        # dispatch off base-URL guesswork.
        "nymeria_provider": "openai",
    }

    if config.temperature is not None:
        kwargs["temperature"] = config.temperature

    if config.request_timeout is not None:
        kwargs["timeout"] = config.request_timeout

    if base_url:
        kwargs["base_url"] = base_url
        if base_url != config.base_url.strip().rstrip("/"):
            logger.info(
                "[LLM] Normalized OpenAI CLIProxy base_url from %s to %s",
                config.base_url,
                base_url,
            )

        # Local LLM servers (llama.cpp, KoboldCpp, LM Studio, Ollama) have
        # unreliable tool-call streaming — the OpenAI streaming protocol's
        # tool_calls deltas are a known-fragile area for local backends
        # (see OpenClaw #5769, llama.cpp #19905/#20260/#20837).
        # Disable streaming so tool_calls are parsed from the full response
        # in one shot. Non-local providers keep streaming for the better UX.
        if _should_disable_streaming_for_local_base_url(base_url):
            kwargs["streaming"] = False
            logger.info(
                f"[LLM] Local base_url detected ({base_url}); "
                f"streaming=False for reliable tool-call parsing"
            )
        _merge_extra_body(kwargs, _local_llm_extra_body(config, base_url))

    # Deliberately omitted when unset: langchain-openai leaves max_tokens None,
    # so the server's own (generous) default applies. See the asymmetry note in
    # resolve_max_output_tokens before adding a fallback here.
    if config.max_tokens is not None:
        kwargs["max_tokens"] = config.max_tokens
    if config.top_p is not None:
        kwargs["top_p"] = config.top_p
    if config.frequency_penalty is not None:
        kwargs["frequency_penalty"] = config.frequency_penalty
    if config.presence_penalty is not None:
        kwargs["presence_penalty"] = config.presence_penalty

    # None resolves to OpenAI's registry default (responses), so a fresh install
    # with no explicit mode keeps OpenAI on the Responses API (its reasoning
    # items only round-trip there). Mirrors the compat/openrouter factories.
    openai_api_mode = config.openai_api_mode or provider_default_api_mode("openai")
    if openai_api_mode == "responses":
        kwargs["use_responses_api"] = True
        kwargs["output_version"] = "responses/v1"
        kwargs["store"] = False

        if config.extended_thinking or config.reasoning_effort is not None:
            wire_effort = _openai_reasoning_effort_value(
                config.model,
                str(config.reasoning_effort or "") or "medium",
            )
            if wire_effort is not None:
                reasoning_config = {"effort": wire_effort}
                if wire_effort != "none":
                    # No reasoning happens at effort "none"; omit the summary
                    # request rather than asking for a summary of nothing.
                    reasoning_config["summary"] = "auto"
                kwargs["reasoning"] = reasoning_config

        logger.info(
            "[LLM] OpenAI Responses API mode enabled for %s; "
            "replaying checkpointed Responses items",
            config.model,
        )
    # OpenAI chat-completions reasoning models use reasoning_effort via
    # model_kwargs. extended_thinking alone must count (same predicate as the
    # Responses branch above and the compat factory): /think on writes only
    # the flag, and before 2026-08-05 this branch ignored it, so thinking
    # never streamed on CLIProxy's chat_completions targets (gemini-cli,
    # antigravity, kimi, grok) despite the model still thinking and billing.
    elif config.extended_thinking or config.reasoning_effort is not None:
        wire_effort = _openai_reasoning_effort_value(
            config.model,
            str(config.reasoning_effort or "") or "medium",
        )
        if wire_effort is not None:
            _set_model_kwarg(kwargs, "reasoning_effort", wire_effort)

    if config.prompt_cache_key and not (
        base_url
        and is_local_llm_base_url(base_url)
        and not looks_like_cliproxy_url(base_url)
    ):
        # Stable prefix-cache routing key, top-level in the payload for both
        # api modes (plumbing verified against _get_request_payload). On the
        # CLIProxy Codex path this is what pins the upstream session across
        # turns; without it every request gets a fresh UUID and the prefix
        # cache never hits (measured live: 0 vs 62% cached tokens at #150;
        # re-measured 2026-08-21 at 0 vs 97% on a fully stable probe prefix,
        # shipped/07). Local
        # OpenAI-compatible servers are skipped (they gain nothing from a
        # routing hint and strict ones 400 on unknown body fields), but a
        # CLIProxy base is NOT "local" for this purpose even on localhost:
        # the slim shape talks to the proxy at localhost:8318 and is the
        # primary beneficiary of the key.
        _set_model_kwarg(kwargs, "prompt_cache_key", config.prompt_cache_key)

    preserve_stream_usage = (
        not config.base_url
        and "OPENAI_API_BASE" not in os.environ
        and "OPENAI_BASE_URL" not in os.environ
    )
    _attach_loop_local_openai_async_http_client(
        kwargs,
        preserve_direct_stream_usage_default=preserve_stream_usage,
    )
    return ChatOpenAIWithReasoning(**kwargs)


_GROK_4_MINOR_RE = re.compile(r"grok-4(?:\.(\d+))?")


def _grok_lacks_reasoning_effort(model_text: str) -> bool:
    """True for the grok-4 lineage (grok-4/-fast/4.1) that 400s on any
    reasoning_effort value. grok-4.2+ accepts none|low|medium|high."""
    match = _GROK_4_MINOR_RE.search(model_text)
    if not match:
        return False
    minor = int(match.group(1)) if match.group(1) else 0
    return minor < 2


def _set_model_kwarg(kwargs: dict[str, Any], key: str, value: Any) -> None:
    model_kwargs = dict(kwargs.get("model_kwargs") or {})
    model_kwargs[key] = value
    kwargs["model_kwargs"] = model_kwargs


def _apply_chat_reasoning_toggles(
    kwargs: dict[str, Any], provider: str, config: LLMConfig
) -> None:
    """Set chat-completions reasoning params + per-provider passback toggles.

    Called only when reasoning is requested (an effort level, "off" included,
    or extended_thinking) and the provider is using Chat Completions. Two
    jobs: translate the clamped effort onto each partner's wire contract, and
    set the per-provider passback toggles that make the flat
    `reasoning_content` replay in `ChatOpenAIWithReasoning._get_request_payload`
    honored. Effort "off" sends each provider's documented disable form where
    one exists; providers without one keep the no-toggle path (model default
    wins). Providers not listed here get no toggle (a no-op).
    """
    effort_text = str(config.reasoning_effort or "").strip().lower()
    is_off = effort_text == "off"
    has_effort = config.reasoning_effort is not None

    if provider == "azure-openai":
        # Azure serves OpenAI models, so reuse the OpenAI per-family wire
        # mapping: "off" becomes none/minimal/low (or omission) by family,
        # and xhigh passes through on families that support it.
        if has_effort:
            wire_effort = _openai_reasoning_effort_value(
                config.model,
                config.reasoning_effort,
            )
            if wire_effort is not None:
                _set_model_kwarg(kwargs, "reasoning_effort", wire_effort)
        return

    if provider == "xai":
        if _grok_lacks_reasoning_effort((config.model or "").lower()):
            # grok-4 / grok-4-fast / grok-4.1 reject the parameter outright.
            return
        if has_effort:
            if is_off:
                effort_value = "none"
            elif effort_text in {"xhigh", "max"}:
                effort_value = "high"
            else:
                effort_value = effort_text
            _set_model_kwarg(kwargs, "reasoning_effort", effort_value)
        return

    if provider in {"fireworks-ai", "firepass"}:
        # Fireworks reasoning_effort accepts none/low/medium/high/xhigh/max
        # (chat-completions API reference); "none" disables on models that
        # allow it. reasoning_history="preserved" keeps prior-turn reasoning
        # in context and only applies while thinking is on.
        if is_off:
            _set_model_kwarg(kwargs, "reasoning_effort", "none")
            return
        model_kwargs = dict(kwargs.get("model_kwargs") or {})
        model_kwargs["reasoning_history"] = "preserved"
        if has_effort:
            model_kwargs["reasoning_effort"] = effort_text
        kwargs["model_kwargs"] = model_kwargs
        return

    if provider in {"moonshotai", "moonshotai-cn"}:
        # Kimi: thinking.type enabled|disabled; keep="all" preserves the chain
        # of thought across turns (platform.kimi.ai K2 thinking guide). The
        # wire has no depth levels: any non-off effort means "enabled".
        if is_off:
            _merge_extra_body(kwargs, {"thinking": {"type": "disabled"}})
        else:
            _merge_extra_body(
                kwargs, {"thinking": {"type": "enabled", "keep": "all"}}
            )
        return

    if provider in {
        "alibaba",
        "alibaba-cn",
        "alibaba-coding-plan",
        "alibaba-coding-plan-cn",
        "qwen-oauth",
    }:
        # Alibaba/Qwen3.x: enable_thinking toggles the chain of thought on the
        # DashScope OpenAI-compatible endpoint (false actively disables hybrid
        # models); reasoning_content then round-trips on tool-call turns via
        # the "tool_calls_only" flat replay
        # (alibabacloud.com/help/en/model-studio/deep-thinking). The wire has
        # no depth levels.
        _merge_extra_body(kwargs, {"enable_thinking": not is_off})
        return

    if provider == "deepseek":
        # DeepSeek V4 thinking contract: thinking.type enabled|disabled plus
        # reasoning_effort high|max (low/medium coerce to high and xhigh to
        # max upstream, api-docs.deepseek.com/guides/thinking_mode).
        if is_off:
            _merge_extra_body(kwargs, {"thinking": {"type": "disabled"}})
            return
        _merge_extra_body(kwargs, {"thinking": {"type": "enabled"}})
        if has_effort:
            _set_model_kwarg(
                kwargs,
                "reasoning_effort",
                "max" if effort_text in {"xhigh", "max"} else "high",
            )
        return

    if provider == "togetherai":
        # Together: reasoning.enabled toggles hybrid models; DeepSeek-V4 and
        # gpt-oss additionally honor reasoning_effort
        # (docs.together.ai/docs/inference/chat/reasoning).
        _merge_extra_body(kwargs, {"reasoning": {"enabled": not is_off}})
        if is_off or not has_effort:
            return
        model_text = (config.model or "").lower()
        if "deepseek-v4" in model_text:
            _set_model_kwarg(
                kwargs,
                "reasoning_effort",
                "max" if effort_text in {"xhigh", "max"} else "high",
            )
        elif "gpt-oss" in model_text:
            _set_model_kwarg(
                kwargs,
                "reasoning_effort",
                "high" if effort_text in {"xhigh", "max"} else effort_text,
            )
        return

    if provider == "novita-ai":
        # Novita: enable_thinking boolean on supported models; no levels.
        _merge_extra_body(kwargs, {"enable_thinking": not is_off})
        return

    if provider == "baseten":
        # Baseten: thinking-default models cannot be disabled, so "off" sends
        # nothing; reasoning_effort low/medium/high rides the payload, with
        # xhigh only on DeepSeek V4 Pro (docs.baseten.co reasoning guide).
        if is_off or not has_effort:
            return
        model_text = (config.model or "").lower()
        if effort_text in {"xhigh", "max"}:
            wire_effort = "xhigh" if "deepseek-v4" in model_text else "high"
        else:
            wire_effort = effort_text
        _set_model_kwarg(kwargs, "reasoning_effort", wire_effort)
        return

    if provider == "litellm":
        # LiteLLM translates its unified reasoning_effort per backend (budgets
        # for legacy Claude, output_config for adaptive, passthrough for
        # OpenAI); "none" disables. Documented set is none|low|medium|high
        # (docs.litellm.ai/docs/reasoning_content), so higher tiers degrade.
        if has_effort or config.extended_thinking:
            if is_off:
                wire_effort = "none"
            elif effort_text in {"xhigh", "max"}:
                wire_effort = "high"
            else:
                wire_effort = effort_text or "medium"
            _set_model_kwarg(kwargs, "reasoning_effort", wire_effort)
        return

    if provider == "vercel":
        # Vercel AI Gateway speaks the OpenRouter-style unified reasoning
        # object on chat completions (effort none..xhigh; "none" disables).
        if is_off:
            _merge_extra_body(
                kwargs, {"reasoning": {"enabled": False, "effort": "none"}}
            )
            return
        reasoning_config: dict[str, Any] = {"enabled": True}
        if has_effort:
            reasoning_config["effort"] = (
                "xhigh" if effort_text == "max" else effort_text
            )
        _merge_extra_body(kwargs, {"reasoning": reasoning_config})
        return

    if provider == "aihubmix":
        # AIHubMix: unified top-level reasoning_effort none..xhigh on chat
        # completions (docs.aihubmix.com unified inference); binary-toggle
        # backends treat any non-none value as "enable thinking".
        if has_effort or config.extended_thinking:
            if is_off:
                wire_effort = "none"
            elif effort_text in {"xhigh", "max"}:
                wire_effort = "xhigh"
            else:
                wire_effort = effort_text or "medium"
            _set_model_kwarg(kwargs, "reasoning_effort", wire_effort)
        return


def _create_openai_compatible_llm(config: LLMConfig) -> BaseChatModel:
    """Create a non-OpenAI provider that speaks the OpenAI chat API shape."""
    provider = normalize_llm_provider(config.provider)
    spec = get_llm_provider_spec(provider)
    label = spec.label if spec else provider
    api_key = config.api_key or resolve_provider_api_key(provider)
    if not api_key and provider_requires_api_key(provider):
        env_hint = ", ".join(spec.api_key_env_vars) if spec else f"{provider.upper()}_API_KEY"
        raise ValueError(f"{label} requires an API key ({env_hint})")
    if not api_key:
        api_key = "not-needed"

    base_url = resolve_provider_base_url(
        provider,
        configured_base_url=config.base_url,
        provider_route=getattr(config, "provider_route", None),
    )
    if not base_url:
        raise ValueError(f"{label} requires a base URL")

    kwargs: dict[str, Any] = {
        "model": config.model,
        "api_key": api_key,
        "base_url": _normalize_openai_base_url(base_url),
        "max_retries": 0,
        # Canonical provider id drives reasoning-replay dispatch in
        # ChatOpenAIWithReasoning (provider-first, base-URL fallback).
        "nymeria_provider": provider,
    }

    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    if config.request_timeout is not None:
        kwargs["timeout"] = config.request_timeout
    # Omitted when unset on purpose: see resolve_max_output_tokens.
    if config.max_tokens is not None:
        kwargs["max_tokens"] = config.max_tokens
    if config.top_p is not None:
        kwargs["top_p"] = config.top_p
    if config.frequency_penalty is not None:
        kwargs["frequency_penalty"] = config.frequency_penalty
    if config.presence_penalty is not None:
        kwargs["presence_penalty"] = config.presence_penalty

    if _should_disable_streaming_for_local_base_url(base_url):
        kwargs["streaming"] = False
        logger.info(
            "[LLM] Local OpenAI-compatible base_url detected (%s); "
            "streaming=False for reliable tool-call parsing",
            base_url,
        )
    _merge_extra_body(kwargs, _local_llm_extra_body(config, base_url))

    api_mode = config.openai_api_mode or (spec.default_api_mode if spec else "chat_completions")
    uses_responses = api_mode == "responses" and provider_supports_responses(provider)
    effort_text = str(config.reasoning_effort or "").strip().lower()
    if uses_responses:
        kwargs["use_responses_api"] = True
        kwargs["output_version"] = "responses/v1"
        kwargs["store"] = False
        reasoning_requested = (
            config.extended_thinking or config.reasoning_effort is not None
        )
        if provider == "vercel":
            # Vercel AI Gateway accepts the OpenRouter-style effort scale
            # (none..xhigh) on Responses too; "off" sends "none" so thinking
            # is actively disabled instead of left at the gateway default.
            if effort_text == "off":
                # No summary key: there is no reasoning to summarize.
                kwargs["reasoning"] = {"effort": "none"}
            elif reasoning_requested:
                reasoning_config = {"summary": "auto"}
                if effort_text in {"xhigh", "max"}:
                    reasoning_config["effort"] = "xhigh"
                else:
                    reasoning_config["effort"] = effort_text or "medium"
                kwargs["reasoning"] = reasoning_config
        # Effort "off" keeps the disabled path (no reasoning config) and wins
        # over extended_thinking. xhigh/max degrade to "high": no other
        # generic compat provider advertises tiers above high.
        elif reasoning_requested and effort_text != "off":
            reasoning_config = {"summary": "auto"}
            if effort_text in {"xhigh", "max"}:
                reasoning_config["effort"] = "high"
            elif effort_text:
                reasoning_config["effort"] = effort_text
            elif config.extended_thinking:
                reasoning_config["effort"] = "medium"
            kwargs["reasoning"] = reasoning_config
        logger.info(
            "[LLM] %s Responses API mode enabled for %s",
            label,
            config.model,
        )
    else:
        if api_mode == "responses":
            logger.info(
                "[LLM] %s does not advertise Responses API support; using Chat Completions for %s",
                label,
                config.model,
            )
        # Chat-completions reasoning params + per-provider multi-turn passback
        # toggles, applied only when reasoning is requested.
        if config.extended_thinking or config.reasoning_effort is not None:
            _apply_chat_reasoning_toggles(kwargs, provider, config)

    model_kwargs = dict(kwargs.get("model_kwargs") or {})
    if config.top_k is not None:
        model_kwargs["top_k"] = config.top_k
    if model_kwargs:
        kwargs["model_kwargs"] = model_kwargs

    _attach_loop_local_openai_async_http_client(kwargs)
    return ChatOpenAIWithReasoning(**kwargs)


class _DictContextManagement:
    """Small adapter matching the Pydantic method LangChain expects."""

    def __init__(self, value: dict[str, Any]):
        self._value = value

    def model_dump(self, **_: Any) -> dict[str, Any]:
        return self._value


def _get_langchain_anthropic_version() -> str | None:
    try:
        return importlib_metadata.version("langchain-anthropic")
    except importlib_metadata.PackageNotFoundError:
        return None


def _langchain_anthropic_version_allows_proxy_patch(
    version: str | None,
) -> tuple[bool, str]:
    if version is None:
        return True, "package version unavailable"

    match = re.match(r"\s*(\d+)", version)
    if not match:
        return False, f"unparseable langchain-anthropic version {version!r}"

    major = int(match.group(1))
    if major >= _LANGCHAIN_ANTHROPIC_PROXY_PATCH_MAX_MAJOR:
        return (
            False,
            f"langchain-anthropic {version} is outside the verified patch range",
        )
    return True, f"langchain-anthropic {version}"


def _langchain_anthropic_method_still_needs_proxy_patch(method: Any) -> tuple[bool, str]:
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError) as exc:
        return False, f"cannot inspect Anthropic stream converter signature: {exc}"

    if "event" not in signature.parameters:
        return False, "Anthropic stream converter signature no longer has event"

    try:
        source = inspect.getsource(method)
    except (OSError, TypeError):
        return True, "source unavailable; assuming known dict incompatibility"

    if _LANGCHAIN_ANTHROPIC_PROXY_CONTEXT_MARKER not in source:
        return False, "upstream converter no longer calls context_management.model_dump()"

    return True, "upstream converter still expects context_management.model_dump()"


def _should_use_cliproxy_context_management_adapter(
    chat_model_cls: type[Any],
) -> tuple[bool, str]:
    version_allowed, version_reason = _langchain_anthropic_version_allows_proxy_patch(
        _get_langchain_anthropic_version()
    )
    if not version_allowed:
        return False, version_reason

    method = getattr(
        chat_model_cls,
        "_make_message_chunk_from_anthropic_event",
        None,
    )
    if method is None:
        return False, "Anthropic stream converter method is missing"

    method_needs_patch, method_reason = (
        _langchain_anthropic_method_still_needs_proxy_patch(method)
    )
    if not method_needs_patch:
        return False, method_reason

    return True, f"{version_reason}; {method_reason}"


def _wrap_cliproxy_context_management_event(event: Any) -> Any:
    context_management = getattr(event, "context_management", None)
    if not isinstance(context_management, dict):
        return event

    wrapped = _DictContextManagement(context_management)
    try:
        event.context_management = wrapped
        logger.debug(
            "[LLM] Wrapped CLIProxy context_management dict for "
            "langchain-anthropic streaming"
        )
        return event
    except Exception:
        model_copy = getattr(event, "model_copy", None)
        if callable(model_copy):
            copied_event = model_copy(update={"context_management": wrapped})
            logger.debug(
                "[LLM] Copied CLIProxy stream event with wrapped "
                "context_management dict for langchain-anthropic streaming"
            )
            return copied_event
        raise


def _get_running_or_current_event_loop() -> asyncio.AbstractEventLoop:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        try:
            return asyncio.get_event_loop_policy().get_event_loop()
        except RuntimeError:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            return loop


def _normalise_timeout_for_cache(timeout: Any) -> tuple[Any, ...]:
    if timeout is _ANTHROPIC_TIMEOUT_MISSING:
        return ("missing",)

    as_dict = getattr(timeout, "as_dict", None)
    if callable(as_dict):
        return ("httpx.Timeout", tuple(sorted(as_dict().items())))

    try:
        hash(timeout)
    except TypeError:
        return (
            "repr",
            type(timeout).__module__,
            type(timeout).__qualname__,
            repr(timeout),
        )
    return ("value", timeout)


def _normalise_anthropic_base_url(base_url: Any) -> str:
    return str(
        base_url
        or os.environ.get("ANTHROPIC_BASE_URL")
        or _ANTHROPIC_DEFAULT_BASE_URL
    )


def _normalise_anthropic_timeout_for_cache(timeout: Any) -> tuple[Any, ...]:
    return _normalise_timeout_for_cache(timeout)


def _normalise_openai_http_base_url(base_url: Any) -> str:
    return str(
        base_url
        or os.environ.get("OPENAI_API_BASE")
        or os.environ.get("OPENAI_BASE_URL")
        or _OPENAI_DEFAULT_BASE_URL
    )


def _openai_socket_options_for_default_async_client() -> tuple[Any, ...]:
    try:
        from langchain_openai.chat_models import _client_utils as client_utils

        if client_utils._should_bypass_socket_options_for_proxy_env(
            http_socket_options=None,
            http_client=None,
            http_async_client=None,
            openai_proxy=None,
        ):
            return ()
        return client_utils._resolve_socket_options(None)
    except Exception:
        logger.debug(
            "[LLM] Falling back to plain OpenAI async HTTP client settings",
            exc_info=True,
        )
        return ()


def _get_loop_local_openai_http_client(
    *,
    loop: asyncio.AbstractEventLoop,
    base_url: Any,
    timeout: Any = None,
) -> Any:
    from langchain_openai.chat_models import _client_utils as client_utils

    resolved_base_url = _normalise_openai_http_base_url(base_url)
    socket_options = _openai_socket_options_for_default_async_client()
    cache_key = (
        id(loop),
        resolved_base_url,
        _normalise_timeout_for_cache(timeout),
        tuple(socket_options),
    )

    with _openai_async_http_pool_lock:
        cached = _openai_async_http_pools.get(cache_key)
        if (
            cached is not None
            and cached.loop_ref() is loop
            and not getattr(cached.client, "is_closed", False)
        ):
            return cached.client

        http_client = client_utils._build_async_httpx_client(
            resolved_base_url,
            timeout,
            socket_options,
        )
        _openai_async_http_pools[cache_key] = _OpenAIAsyncHttpPool(
            loop_ref=weakref.ref(loop),
            client=http_client,
        )
        return http_client


def _attach_loop_local_openai_async_http_client(
    kwargs: dict[str, Any],
    *,
    preserve_direct_stream_usage_default: bool = False,
) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    kwargs["http_async_client"] = _get_loop_local_openai_http_client(
        loop=loop,
        base_url=kwargs.get("base_url"),
        timeout=kwargs.get("timeout"),
    )
    if preserve_direct_stream_usage_default:
        kwargs.setdefault("stream_usage", True)


def _get_loop_local_anthropic_http_client(
    *,
    loop: asyncio.AbstractEventLoop,
    base_url: Any,
    timeout: Any = _ANTHROPIC_TIMEOUT_MISSING,
    proxy: str | None = None,
) -> Any:
    import anthropic

    resolved_base_url = _normalise_anthropic_base_url(base_url)
    cache_key = (
        id(loop),
        resolved_base_url,
        _normalise_anthropic_timeout_for_cache(timeout),
        str(proxy) if proxy is not None else None,
    )

    with _anthropic_async_http_pool_lock:
        cached = _anthropic_async_http_pools.get(cache_key)
        if (
            cached is not None
            and cached.loop_ref() is loop
            and not getattr(cached.client, "is_closed", False)
        ):
            return cached.client

        client_kwargs: dict[str, Any] = {"base_url": resolved_base_url}
        if timeout is not _ANTHROPIC_TIMEOUT_MISSING:
            client_kwargs["timeout"] = timeout
        if proxy is not None:
            client_kwargs["proxy"] = proxy

        http_client = anthropic.DefaultAsyncHttpxClient(**client_kwargs)
        _anthropic_async_http_pools[cache_key] = _AnthropicAsyncHttpPool(
            loop_ref=weakref.ref(loop),
            client=http_client,
        )
        return http_client


async def close_anthropic_async_http_pools_for_loop(
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Close Anthropic async HTTP pools owned by one event loop."""
    target_loop = loop if loop is not None else asyncio.get_running_loop()
    target_loop_id = id(target_loop)

    with _anthropic_async_http_pool_lock:
        pools = [
            _anthropic_async_http_pools.pop(key)
            for key, pool in list(_anthropic_async_http_pools.items())
            if key[0] == target_loop_id and pool.loop_ref() is target_loop
        ]

    for pool in pools:
        client = pool.client
        if getattr(client, "is_closed", False):
            continue
        try:
            await client.aclose()
        except Exception:
            logger.debug(
                "[LLM] Failed to close Anthropic async HTTP pool for loop %s",
                target_loop_id,
                exc_info=True,
            )


async def close_openai_async_http_pools_for_loop(
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Close OpenAI-compatible async HTTP pools owned by one event loop."""
    target_loop = loop if loop is not None else asyncio.get_running_loop()
    target_loop_id = id(target_loop)

    with _openai_async_http_pool_lock:
        pools = [
            _openai_async_http_pools.pop(key)
            for key, pool in list(_openai_async_http_pools.items())
            if key[0] == target_loop_id and pool.loop_ref() is target_loop
        ]

    for pool in pools:
        client = pool.client
        if getattr(client, "is_closed", False):
            continue
        try:
            await client.aclose()
        except Exception:
            logger.debug(
                "[LLM] Failed to close OpenAI-compatible async HTTP pool for loop %s",
                target_loop_id,
                exc_info=True,
            )


async def close_provider_async_http_pools_for_loop(
    loop: asyncio.AbstractEventLoop | None = None,
) -> None:
    """Close all provider async HTTP pools owned by one event loop."""
    target_loop = loop if loop is not None else asyncio.get_running_loop()
    await close_anthropic_async_http_pools_for_loop(target_loop)
    await close_openai_async_http_pools_for_loop(target_loop)


def _close_async_http_pool_at_exit(
    provider_label: str,
    loop: asyncio.AbstractEventLoop | None,
    client: Any,
) -> None:
    if getattr(client, "is_closed", False):
        return

    try:
        if loop is not None and not loop.is_closed() and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(client.aclose(), loop)
            future.result(timeout=2)
        elif loop is not None and not loop.is_closed():
            loop.run_until_complete(client.aclose())
        else:
            asyncio.run(client.aclose())
    except Exception:
        logger.debug(
            "[LLM] Failed to close %s async HTTP pool during process exit",
            provider_label,
            exc_info=True,
        )


def _close_remaining_anthropic_async_http_pools_at_exit() -> None:
    with _anthropic_async_http_pool_lock:
        pools = list(_anthropic_async_http_pools.values())
        _anthropic_async_http_pools.clear()

    for pool in pools:
        _close_async_http_pool_at_exit("Anthropic", pool.loop_ref(), pool.client)


def _close_remaining_openai_async_http_pools_at_exit() -> None:
    with _openai_async_http_pool_lock:
        pools = list(_openai_async_http_pools.values())
        _openai_async_http_pools.clear()

    for pool in pools:
        _close_async_http_pool_at_exit("OpenAI-compatible", pool.loop_ref(), pool.client)


atexit.register(_close_remaining_anthropic_async_http_pools_at_exit)
atexit.register(_close_remaining_openai_async_http_pools_at_exit)


def _inject_tool_cache_control(payload: dict) -> None:
    """Add cache_control to the last tool definition in an Anthropic API payload.

    Mirrors CLIProxy's strategy: a breakpoint on the last tool caches all
    tool definitions as a prefix. Skips injection if any tool already has
    cache_control (the caller may have set explicit breakpoints).
    """
    tools = payload.get("tools")
    if not tools or not isinstance(tools, list):
        return
    for tool in tools:
        if isinstance(tool, dict) and "cache_control" in tool:
            return
    last_tool = tools[-1]
    if isinstance(last_tool, dict):
        last_tool["cache_control"] = dict(_CACHE_CONTROL_EPHEMERAL)


def _is_bare_anthropic_api_base(base_url: Optional[str]) -> bool:
    """True when requests go to Anthropic's own API host, not a gateway.

    Scope gate for the top-level cache_control injection (#240): custom
    anthropic-compatible gateways may reject an unknown top-level body
    param, so auto-caching is requested only against api.anthropic.com
    (an unset base URL means the SDK default, which is the same host).
    """
    if not base_url:
        return True
    parse_target = base_url.strip()
    if "://" not in parse_target:
        parse_target = f"https://{parse_target}"
    try:
        host = (urlparse(parse_target).hostname or "").lower()
    except ValueError:
        return False
    return host == "api.anthropic.com"


def _inject_top_level_cache_control(payload: dict) -> None:
    """Request top-level auto-caching on a bare-API Anthropic payload (#240).

    The API auto-places a breakpoint on the last cacheable block, which
    ADVANCES every call: agentic tool-loop tails cache incrementally
    (measured live 2026-08-21 on the loop shape: 6 uncached input tokens
    with this key vs 13,406 without), and consecutive placements stay
    inside the API's 20-content-block cache lookback by construction.
    Accepted alongside the manual tool/system/conversation markers, which
    with Nymeria's at-most-3 manual placements totals 4, exactly the API
    cap. setdefault keeps a caller-supplied value.

    TOOLS-BOUND PAYLOADS ONLY: graph turns always bind tools and make the
    repeated calls the cache entry pays for. One-shot side-channel clients
    (llm_extract, rag_quality, workflow verbs, doctor) bind none and send
    per-call-varying content, where an auto breakpoint is a pure 1.25x
    write premium no later call reads: review-measured up to ~30k tokens
    per llm_extract call, so they deliberately stay uncached.
    """
    if not payload.get("tools"):
        return
    payload.setdefault("cache_control", dict(_CACHE_CONTROL_EPHEMERAL))


def _inject_cliproxy_billing_block(payload: dict) -> None:
    """Prepend the OAuth billing fingerprint to an Anthropic API payload.

    Anthropic classifies a CLIProxy OAuth request as subscription-tier traffic
    only when the body carries this lightweight system block; without it,
    premium Claude models return a misleading 429 on a valid token (or, with
    extra-usage billing enabled, silently draw metered spend). See the
    maintainer's CLIProxy notes, "OAuth billing fingerprint". Injecting at the
    request payload covers every langchain entry point (invoke/stream/batch,
    sync and async, tool calling, structured output) per client instance, and
    therefore per fallback candidate.

    Idempotent: a system already carrying the fingerprint anywhere (a caller
    prepending it by hand, or a replayed payload) is left untouched.

    MUST NOT add cache_control anywhere: CLIProxy auto-injects its own prompt
    cache breakpoints only when the client sent zero cache_control, so a
    single client-side annotation would silently disable proxy-side caching
    with no error and no symptom beyond cost and latency.
    """
    system = payload.get("system")
    if isinstance(system, str):
        blocks: list[Any] = (
            [{"type": "text", "text": system}] if system else []
        )
    elif isinstance(system, list):
        blocks = list(system)
    elif system is None:
        blocks = []
    else:
        # Unrecognized shape: do not guess at its structure. Loud, because a
        # skipped injection is the misleading-429 trap this seam exists to
        # prevent (unreachable through langchain-anthropic 1.4.2, which emits
        # str/list/absent only).
        logger.warning(
            "[LLM] CLIProxy billing block skipped: unrecognized system payload "
            "shape %s",
            type(system).__name__,
        )
        return
    for block in blocks:
        if isinstance(block, dict) and str(block.get("text", "")).startswith(
            "x-anthropic-billing-header:"
        ):
            return
    payload["system"] = [dict(CLIPROXY_BILLING_SYSTEM_BLOCK), *blocks]


def _strip_cache_control_from_payload(payload: dict) -> None:
    """Remove client-side ``cache_control`` anywhere in an Anthropic payload.

    The CLIProxy invariant is ZERO client-sent cache breakpoints (the proxy
    auto-injects its own only when the client sent none), but upstream layers
    annotate for the DIRECT path per primary config: a CLIProxy fallback
    candidate behind a direct-Anthropic primary receives messages already
    carrying system/conversation breakpoints (nodes.py formats once, with the
    primary's config). Scrubbing here makes the invariant hold per client
    instance, symmetric with the billing injection. Copy-on-write throughout:
    content blocks can be shared with graph state, and the direct primary
    still needs its breakpoints on its own next attempt.
    """

    def _without(block: Any) -> Any:
        if isinstance(block, dict) and "cache_control" in block:
            return {k: v for k, v in block.items() if k != "cache_control"}
        return block

    # Top-level auto-caching key (#240's bare-API injection, or a caller's
    # model_kwargs): pop it too, the zero-cache_control invariant covers
    # the whole payload, not only content blocks.
    payload.pop("cache_control", None)

    system = payload.get("system")
    if isinstance(system, list):
        payload["system"] = [_without(block) for block in system]
    messages = payload.get("messages")
    if isinstance(messages, list):
        rebuilt = []
        for message in messages:
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list) and any(
                isinstance(block, dict) and "cache_control" in block
                for block in content
            ):
                message = {
                    **message,
                    "content": [_without(block) for block in content],
                }
            rebuilt.append(message)
        payload["messages"] = rebuilt
    tools = payload.get("tools")
    if isinstance(tools, list):
        payload["tools"] = [_without(tool) for tool in tools]


def _apply_thinking_binding_override(payload: dict, *, direct: bool) -> None:
    """Add ``thinking.block_binding`` when the agent node asked for it.

    The agent node sets ``THINKING_PREFIX_MISMATCH_BEHAVIOR`` for a thread whose
    account rejected a stale replayed thinking block with a 400 (see
    ``thinking_binding``). The beta is added only on direct Anthropic routes:
    CLIProxy v8 computes the beta list itself and adds
    ``thinking-binding-controls`` whenever ``block_binding`` is present
    (measured 2026-10-15), while a caller beta there would ride the
    ``Anthropic-Beta`` default header Nymeria already sets.
    """
    from .thinking_binding import (
        THINKING_BINDING_BETA,
        THINKING_PREFIX_MISMATCH_BEHAVIOR,
    )

    behavior = THINKING_PREFIX_MISMATCH_BEHAVIOR.get()
    if not behavior:
        return
    thinking = payload.get("thinking")
    if not isinstance(thinking, dict) or thinking.get("type") not in (
        "adaptive",
        "enabled",
    ):
        return
    payload["thinking"] = {
        **thinking,
        "block_binding": {"prefix_mismatch_behavior": behavior},
    }
    if direct:
        betas = list(payload.get("betas") or [])
        if THINKING_BINDING_BETA not in betas:
            betas.append(THINKING_BINDING_BETA)
        payload["betas"] = betas


# Beta that makes ``thinking.display: "updates"`` a valid value. Without it
# the API answers 400, the same as for an unknown ``display`` value.
THINKING_DISPLAY_UPDATES_BETA = "thinking-display-updates-2026-08-18"
THINKING_DISPLAY_VALUES: tuple[str, ...] = ("summarized", "updates")


def thinking_display_updates_supported(
    provider: Any, model: Any, base_url: Any = None
) -> bool:
    """Whether ``thinking.display: "updates"`` can be requested for this route.

    Two conditions, both required. The MODEL must be one that writes progress
    updates (``anthropic_writes_progress_updates``): on any other model the
    value changes nothing a user could see, and an older one may reject it.
    The ROUTE must be one the beta is known to cross: Anthropic's own API, or
    CLIProxy (v8.0.29 forwarded it, measured 2026-12-08: HTTP 200, reasoning
    blocks empty). Every other gateway that speaks the Messages format counts
    as unsupported until measured, because an unrecognised beta or ``display``
    value fails the whole request rather than degrading.
    """
    from nymeria.config.model_capabilities import anthropic_writes_progress_updates

    if not anthropic_writes_progress_updates(str(model or "")):
        return False
    # The Anthropic factory is the only one that sends the value, so the
    # provider is checked first: a Claude model reached through CLIProxy's
    # OpenAI-compatible endpoint (provider "openai" or "custom" on the proxy
    # URL) never gets it, and saying "supported" there would report a mode
    # that is not in force.
    try:
        is_anthropic = normalize_llm_provider(str(provider or "")) == "anthropic"
    except Exception:  # noqa: BLE001 - an unknown provider is simply unsupported
        return False
    if not is_anthropic:
        return False
    url = str(base_url or "").strip()
    if url and looks_like_cliproxy_url(url):
        return True
    return _is_bare_anthropic_api_base(url or None)


def resolve_thinking_display(config: "LLMConfig") -> str:
    """The ``thinking.display`` value to send for ``config``: "updates" only
    when it was asked for AND the route supports it, else "summarized"."""
    wanted = str(getattr(config, "thinking_display", None) or "").strip().lower()
    if wanted == "updates" and thinking_display_updates_supported(
        config.provider, config.model, config.base_url
    ):
        return "updates"
    return "summarized"


def _stamp_thinking_display(model: Any, message: Any) -> None:
    """Record on a response that it was requested under ``display: "updates"``.

    Under that mode a thinking block with text is a note for the user and one
    without is reasoning, but nothing in the block says which mode produced
    it. The stream and the history projection read this stamp instead, per
    message, so a turn that swaps models mid-way or a thread that changes mode
    later still renders each message the way it was produced. Nothing is
    stamped for "summarized": those responses stay exactly as they were.
    The content blocks are never touched: they go back to the API unchanged.
    """
    thinking = getattr(model, "thinking", None)
    if (
        message is not None
        and isinstance(thinking, dict)
        and thinking.get("display") == "updates"
    ):
        message.response_metadata["thinking_display"] = "updates"


def _stop_details_of(source: Any) -> Optional[dict[str, Any]]:
    """Read ``stop_details`` (refusal category and explanation) off an SDK
    message or message-delta object; None when absent or empty.

    Same shape problem as ``input_transformations_of``: an SDK older than the
    field keeps it only in ``model_extra``.
    """
    raw = getattr(source, "stop_details", None)
    if raw is None:
        extra = getattr(source, "model_extra", None)
        if isinstance(extra, dict):
            raw = extra.get("stop_details")
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    return dict(raw) if isinstance(raw, dict) and raw else None


_CACHE_CREATION_TIER_KEYS = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def _cache_creation_tiers_of(message: Any) -> Optional[dict[str, int]]:
    """The per-lifetime split of what a response wrote to the prompt cache,
    read off an SDK message's ``usage.cache_creation``; None when the response
    named no tier or wrote nothing.

    Same shape problem as ``input_transformations_of``: an SDK older than the
    field keeps it only in ``model_extra``.
    """
    usage = getattr(message, "usage", None)
    raw = getattr(usage, "cache_creation", None)
    if raw is None:
        extra = getattr(usage, "model_extra", None)
        if isinstance(extra, dict):
            raw = extra.get("cache_creation")
    if hasattr(raw, "model_dump"):
        raw = raw.model_dump()
    if not isinstance(raw, dict):
        return None
    tiers: dict[str, int] = {}
    for key in _CACHE_CREATION_TIER_KEYS:
        value = raw.get(key)
        tiers[key] = value if isinstance(value, int) and value > 0 else 0
    return tiers if any(tiers.values()) else None


def _anthropic_chat_model_class_for_config(
    chat_model_cls: type[Any],
    config: LLMConfig,
) -> type[Any]:
    routes_via_cliproxy = bool(
        config.base_url and looks_like_cliproxy_url(config.base_url)
    )

    class NymeriaChatAnthropic(chat_model_cls):
        """Anthropic chat model with loop-local async HTTP clients.

        langchain-anthropic caches its default async httpx client globally by
        base URL/timeout. Nymeria can stream normal chat on the API event loop
        while synchronous callable/autonomous workers consume async streams on a
        bridge loop. Cached graph/model instances can be reused on both loops,
        so the SDK HTTP pool underneath each model wrapper must stay loop-local.
        """

        _nymeria_uses_instance_async_client = True

        def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict:
            payload = super()._get_request_payload(*args, **kwargs)
            _apply_thinking_binding_override(payload, direct=not routes_via_cliproxy)
            return payload

        # Preserved-thinking telemetry: the API reports what it did with each
        # replayed thinking block in ``input_transformations`` (stream:
        # ``message_start.message``; non-stream: the top-level response).
        # langchain-anthropic keeps neither, so lift it into
        # response_metadata where the agent node's ``thinking_binding``
        # review reads it.
        def _make_message_chunk_from_anthropic_event(
            self, event: Any, *args: Any, **kwargs: Any
        ) -> Any:
            result = super()._make_message_chunk_from_anthropic_event(
                event, *args, **kwargs
            )
            if getattr(event, "type", None) == "message_start":
                from .thinking_binding import input_transformations_of

                entries = input_transformations_of(getattr(event, "message", None))
                chunk = result[0] if isinstance(result, tuple) else result
                # [] is stored too: "nothing dropped" is the next response's
                # growth baseline, distinct from no report (thinking_binding).
                if entries is not None and chunk is not None:
                    chunk.response_metadata["input_transformations"] = entries
                # The cache lifetime a response wrote at (5m or 1h) is named
                # ONLY here on a stream: the closing message_delta repeats the
                # totals without the split, and langchain-anthropic takes its
                # usage from that closing event alone. Unlifted, every streamed
                # one-hour write is priced as a 5-minute one and the lifetime
                # the route granted is invisible (``cost_calc`` reads this
                # key; the non-stream path already gets the split through
                # ``usage_metadata``).
                tiers = _cache_creation_tiers_of(getattr(event, "message", None))
                if tiers is not None and chunk is not None:
                    chunk.response_metadata["cache_creation"] = tiers
                # On the opening chunk, so the stream knows the mode before
                # the first thinking delta of this call arrives.
                _stamp_thinking_display(self, chunk)
            elif getattr(event, "type", None) == "message_delta":
                # A refusal's category and explanation ride the closing delta;
                # langchain-anthropic keeps only stop_reason.
                details = _stop_details_of(getattr(event, "delta", None))
                chunk = result[0] if isinstance(result, tuple) else result
                if details is not None and chunk is not None:
                    chunk.response_metadata["stop_details"] = details
            return result

        def _format_output(self, data: Any, **kwargs: Any) -> Any:
            result = super()._format_output(data, **kwargs)
            from .thinking_binding import input_transformations_of

            entries = input_transformations_of(data)
            if entries is not None and result.generations:
                result.generations[0].message.response_metadata[
                    "input_transformations"
                ] = entries
            details = _stop_details_of(data)
            if details is not None and result.generations:
                result.generations[0].message.response_metadata["stop_details"] = details
            if result.generations:
                _stamp_thinking_display(self, result.generations[0].message)
            return result

        # No empty-assistant padding here, unlike the OpenAI funnel: a quiet
        # completion (nodes._turn_did_tool_work) checkpoints an EMPTY
        # assistant message, and langchain-anthropic's _format_messages
        # already drops a non-final assistant message with no content before
        # it reaches the wire (pinned by
        # tests/test_provider_max_tokens.py::test_anthropic_wire_drops_empty_assistant_turns).

        @property
        def _async_client(self) -> Any:
            import anthropic

            loop = _get_running_or_current_event_loop()
            loop_id = id(loop)
            with _anthropic_async_http_pool_lock:
                wrapper_cache = self.__dict__.setdefault(
                    "_nymeria_async_clients_by_loop",
                    {},
                )
                cached_client = wrapper_cache.get(loop_id)
                cached_http_client = getattr(cached_client, "_client", None)
                if cached_client is not None and not getattr(
                    cached_http_client,
                    "is_closed",
                    False,
                ):
                    return cached_client

                client_params = self._client_params
                http_client_timeout = client_params.get(
                    "timeout",
                    _ANTHROPIC_TIMEOUT_MISSING,
                )
                if http_client_timeout is None:
                    http_client_timeout = _ANTHROPIC_TIMEOUT_MISSING
                http_client = _get_loop_local_anthropic_http_client(
                    loop=loop,
                    base_url=client_params["base_url"],
                    timeout=http_client_timeout,
                    proxy=self.anthropic_proxy or None,
                )
                async_client_params = dict(client_params)
                if async_client_params.get("timeout") is None:
                    async_client_params.pop("timeout", None)
                async_client = anthropic.AsyncClient(
                    **async_client_params,
                    http_client=http_client,
                )
                wrapper_cache[loop_id] = async_client
                return async_client

    if not routes_via_cliproxy:
        # Direct Anthropic: inject cache_control on the last tool definition
        # so the full tool schema prefix is cached across turns, and (bare
        # API host only, #240) the top-level auto-caching key so the
        # breakpoint on the last block advances through agentic tool loops.
        bare_api = _is_bare_anthropic_api_base(config.base_url)

        class NymeriaChatAnthropicWithToolCaching(NymeriaChatAnthropic):
            def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict:
                payload = super()._get_request_payload(*args, **kwargs)
                _inject_tool_cache_control(payload)
                if bare_api:
                    _inject_top_level_cache_control(payload)
                return payload

        return NymeriaChatAnthropicWithToolCaching

    class CLIProxyBillingChatAnthropic(NymeriaChatAnthropic):
        # The symmetric case of the direct branch's tool-caching override at
        # the same fork: scrub stray cache_control (a fallback candidate can
        # inherit direct-path breakpoints), then inject the billing block.
        # Rationale lives on the two helpers.

        def _get_request_payload(self, *args: Any, **kwargs: Any) -> dict:
            payload = super()._get_request_payload(*args, **kwargs)
            _strip_cache_control_from_payload(payload)
            _inject_cliproxy_billing_block(payload)
            return payload

    use_adapter, reason = _should_use_cliproxy_context_management_adapter(
        chat_model_cls
    )
    if not use_adapter:
        logger.info("[LLM] CLIProxy context_management adapter not enabled: %s", reason)
        return CLIProxyBillingChatAnthropic

    logger.info("[LLM] Enabling CLIProxy context_management adapter: %s", reason)

    class CLIProxyCompatibleChatAnthropic(CLIProxyBillingChatAnthropic):
        def _make_message_chunk_from_anthropic_event(
            self,
            event: Any,
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            return super()._make_message_chunk_from_anthropic_event(
                _wrap_cliproxy_context_management_event(event),
                *args,
                **kwargs,
            )

    return CLIProxyCompatibleChatAnthropic


def _create_anthropic_llm(config: LLMConfig) -> BaseChatModel:
    """Create Anthropic Claude LLM."""
    try:
        from langchain_anthropic import ChatAnthropic
    except ImportError:
        raise ImportError(
            "langchain-anthropic is required for Anthropic provider. "
            "Install with: pip install langchain-anthropic"
        )

    api_key = config.api_key or os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError("Anthropic requires ANTHROPIC_API_KEY")

    kwargs = {
        "model": config.model,
        "api_key": api_key,
        "max_retries": 0,
    }

    is_cliproxy_base_url = bool(
        config.base_url and looks_like_cliproxy_url(config.base_url)
    )

    if config.base_url:
        kwargs["anthropic_api_url"] = config.base_url
        if is_cliproxy_base_url:
            # CLIProxy v6.9.36 to v7.1.61 skipped cloaking for a claude-cli
            # User-Agent and honoured this Anthropic-Beta list (it omits the
            # redact-thinking beta). v7.2+ ignores both: cloaking is off only
            # via the proxy's config keys, and it rebuilds the beta list,
            # keeping redact-thinking out only when the body sets
            # thinking.display. Kept for older proxies; CLIProxy routes only,
            # so direct Anthropic calls keep SDK defaults.
            # The maintainer's CLIProxy notes carry the full constraints.
            kwargs["default_headers"] = {
                "User-Agent": CLIPROXY_CLAUDE_USER_AGENT,
                "Anthropic-Beta": CLIPROXY_ANTHROPIC_BETA_HEADER,
            }

    # Determine model family for API compatibility
    model_name = (config.model or "").lower()
    from nymeria.config.model_capabilities import (
        ANTHROPIC_ADAPTIVE_THINKING_MIN_VERSION,
        ANTHROPIC_NO_SAMPLING_PARAMS_MIN_VERSION,
        anthropic_generation_at_least,
        anthropic_thinking_always_on,
    )

    # Two INDEPENDENT wire rules, each named where the CLI header and thread
    # overview also read it, so a boundary change lands on the wire and on the
    # labels together. They must not be collapsed into one check: 4.6 takes
    # adaptive thinking but still accepts sampling params, which is exactly the
    # gap between the two constants.
    #
    # 4.7+ removes sampling params (temperature, top_p, top_k) and explicit
    # thinking budgets. The 4.8 / fable / mythos generations share that surface,
    # as do future version bumps (ordinal check, not a marker list).
    is_47_plus = anthropic_generation_at_least(
        model_name, ANTHROPIC_NO_SAMPLING_PARAMS_MIN_VERSION
    )
    uses_adaptive = anthropic_generation_at_least(
        model_name, ANTHROPIC_ADAPTIVE_THINKING_MIN_VERSION
    )
    # fable/mythos and opus-5-5+ cannot disable thinking; effort "off"
    # degrades to "low".
    thinking_not_disableable = anthropic_thinking_always_on(model_name)

    # Sampling parameters — 4.7+ returns 400 for non-default values
    if not is_47_plus and config.temperature is not None:
        kwargs["temperature"] = config.temperature

    if config.request_timeout is not None:
        kwargs["timeout"] = config.request_timeout

    # Probe enabled: this is the route where a metadata-blind gateway (CLIProxy
    # fronting a Claude subscription) serves no capability data at all, so the
    # provider itself is the only source that can know a new model's ceiling.
    # The instance takes the non-streaming-safe clamp of that ceiling; the
    # streaming graph node opts back up per call. See instance_max_output_tokens.
    #
    # Do NOT omit max_tokens when no tier resolves one. Omitting it does not
    # send the request uncapped: langchain SUBSTITUTES a cap of its own, and a
    # cap we never see is a cap we never clamp. Measured: claude-opus-4-0 is
    # absent from every catalog, so resolve returned None, langchain invented
    # 32000, the SDK pins that model's non-streaming ceiling at 8192, and every
    # ainvoke raised ValueError before reaching the network. Reading langchain's
    # own number and clamping THAT is not a hardcoded catalog: it is the same
    # value that would have gone out anyway, made visible so the clamp applies.
    ceiling = resolve_max_output_tokens(config, probe=True)
    if ceiling is None:
        ceiling = langchain_fallback_max_tokens(config.model)
    resolved_max_tokens = instance_max_output_tokens(ceiling, config.model)
    if resolved_max_tokens is not None:
        kwargs["max_tokens"] = resolved_max_tokens
    if not is_47_plus and config.top_p is not None:
        kwargs["top_p"] = config.top_p
    if not is_47_plus and config.top_k is not None:
        kwargs["top_k"] = config.top_k

    # Extended thinking: use ChatAnthropic's first-class `thinking` parameter
    # (passing via model_kwargs triggers a deprecation warning)
    effort_text = str(config.reasoning_effort or "").strip().lower()
    if effort_text == "off" and not thinking_not_disableable:
        # Explicit off wins over extended_thinking: omit the thinking /
        # adaptive block entirely (4.6 and legacy disable the same way).
        pass
    elif (
        config.extended_thinking
        or config.reasoning_effort is not None
        or thinking_not_disableable
    ):
        # Always-on models take this branch even with no effort configured:
        # the API thinks regardless, so sending adaptive costs nothing, keeps
        # the summarized display (visible reasoning) and, load-bearing, makes
        # langchain's structured output drop the forced tool_choice these
        # models reject with a 400 (it only does so when `thinking` is set).
        #
        # Thinking tokens bill against max_tokens, and thinking blocks are
        # emitted FIRST, so a cap that cannot fit the reasoning does not
        # truncate the answer: it starves it entirely. The response arrives as
        # a lone thinking block with no text and no tool_use, which the graph
        # reads as a clean finish. Both branches below size against
        # ``effective_max_tokens`` for that reason.
        #
        # When no tier resolved a ceiling we send no max_tokens, but the
        # request does NOT go out uncapped: langchain substitutes its own
        # value. Size against that, so the budget invariant holds on every
        # path rather than only the paths where discovery happened to work.
        # `ceiling` is the pre-clamp number actually on the wire for the
        # streaming path; `resolved_max_tokens` is its non-streaming clamp.
        # Size the budget against the clamp, which is the smaller of the two,
        # so the invariant holds on BOTH paths.
        effective_max_tokens = resolved_max_tokens
        if effective_max_tokens is None:
            effective_max_tokens = langchain_fallback_max_tokens(config.model)
        thinking_budget_map = {
            "low": 1024,
            "medium": 4096,
            "high": 16384,
            "xhigh": 32768,
            "max": 49152,
        }
        if uses_adaptive:
            # Adaptive: Claude decides when/how much to think
            thinking_config = {"type": "adaptive"}
            # 4.7+ omits thinking content by default: opt in for streaming.
            # 4.6 shows it by default, but not through CLIProxy: v7.2+ adds the
            # redact-thinking beta to any thinking request that names no
            # display, and every block comes back blank. Off the proxy 4.6
            # keeps its default, so no gateway sees a field it may not know.
            # "updates" swaps visible reasoning for the notes the model writes
            # between tool calls, and needs its beta: as a payload beta on
            # Anthropic's own API, and appended to the Anthropic-Beta header
            # on CLIProxy, which is the path measured through v8.0.29 (it
            # forwards caller betas outside its managed set).
            if is_47_plus or is_cliproxy_base_url:
                display = resolve_thinking_display(config)
                thinking_config["display"] = display
                if display == "updates":
                    if is_cliproxy_base_url:
                        headers = dict(kwargs.get("default_headers") or {})
                        headers["Anthropic-Beta"] = ",".join(
                            [
                                headers.get(
                                    "Anthropic-Beta", CLIPROXY_ANTHROPIC_BETA_HEADER
                                ),
                                THINKING_DISPLAY_UPDATES_BETA,
                            ]
                        )
                        kwargs["default_headers"] = headers
                    else:
                        kwargs["betas"] = [THINKING_DISPLAY_UPDATES_BETA]
            kwargs["thinking"] = thinking_config
            effort_value = effort_text or None
            if effort_value == "off":
                # Only always-on models reach here with "off" (the branch
                # above omits thinking for the rest): lowest tier instead.
                effort_value = "low"
            elif effort_value == "xhigh" and not is_47_plus:
                # 4.6 has no xhigh tier; max is the next tier above.
                effort_value = "max"
            if effort_value is not None:
                kwargs["model_kwargs"] = {"output_config": {"effort": effort_value}}
            # Adaptive exposes no budget knob to clamp, so the only lever is a
            # cap large enough to fit the reasoning. Warn when it is not: the
            # legacy budget for the same effort is the closest available
            # estimate of what this tier will actually spend.
            likely_thinking = thinking_budget_map.get(effort_value or "medium", 4096)
            if (
                effective_max_tokens is not None
                and effective_max_tokens < likely_thinking + 1024
            ):
                logger.warning(
                    f"[LLM] max_tokens={effective_max_tokens} is too small for "
                    f"adaptive thinking at effort={effort_value or 'default'} "
                    f"(reasoning alone typically runs ~{likely_thinking} tokens "
                    f"on {config.model}). Thinking is billed against max_tokens "
                    f"and is emitted before any text, so this turn may return "
                    f"reasoning with no answer. Raise LLM_MAX_TOKENS or lower "
                    f"the reasoning effort."
                )
        else:
            # Legacy: explicit budget_tokens for older models (4.5, 3.7, etc.)
            effort = effort_text or "medium"
            budget = thinking_budget_map.get(effort, 4096)
            # budget_tokens must stay strictly below max_tokens. This guards
            # against the RESOLVED cap, not config.max_tokens: the latter is
            # None whenever the user left the setting unset, which is exactly
            # when the client library substitutes a low default and the budget
            # would otherwise exceed it.
            if effective_max_tokens is not None and budget >= effective_max_tokens:
                if effective_max_tokens <= MIN_THINKING_BUDGET_TOKENS:
                    # No valid pair exists: Anthropic floors budget_tokens at
                    # 1024 and requires it strictly below max_tokens. Clamping
                    # anyway would ship budget == max_tokens and 400 on every
                    # turn, so drop thinking and say so.
                    logger.warning(
                        f"[LLM] max_tokens={effective_max_tokens} cannot fit "
                        f"extended thinking on {config.model} (the minimum "
                        f"budget is {MIN_THINKING_BUDGET_TOKENS} and it must "
                        f"stay below max_tokens). Disabling thinking for this "
                        f"model. Raise LLM_MAX_TOKENS above "
                        f"{MIN_THINKING_BUDGET_TOKENS} to use it."
                    )
                    budget = None
                else:
                    clamped = max(
                        MIN_THINKING_BUDGET_TOKENS,
                        effective_max_tokens - MIN_THINKING_BUDGET_TOKENS,
                    )
                    # Say so. The user asked for a specific effort and is not
                    # getting it, and `thinking` (unlike `max_tokens`) cannot be
                    # opted back up per call: langchain applies `self.thinking`
                    # AFTER **kwargs, so the streaming path cannot recover this
                    # the way it recovers max_tokens. Silently delivering a
                    # fraction of a requested reasoning budget is the same
                    # species of quiet capability loss this pass exists to end.
                    logger.warning(
                        f"[LLM] Reasoning effort '{effort}' asks for a "
                        f"{budget}-token thinking budget on {config.model}, but "
                        f"max_tokens resolves to {effective_max_tokens}, so it "
                        f"is clamped to {clamped} (budget_tokens must stay "
                        f"below max_tokens)."
                    )
                    budget = clamped
            if budget is not None:
                budget_config: dict[str, Any] = {
                    "type": "enabled",
                    "budget_tokens": budget,
                }
                if is_cliproxy_base_url:
                    # Same redaction as the adaptive branch above.
                    budget_config["display"] = "summarized"
                kwargs["thinking"] = budget_config
                # Legacy thinking requires temperature=1
                if "temperature" in kwargs and kwargs["temperature"] != 1:
                    logger.warning(
                        "Extended thinking (type=enabled) requires temperature=1, "
                        f"overriding configured value of {kwargs['temperature']}"
                    )
                kwargs["temperature"] = 1

    chat_model_cls = _anthropic_chat_model_class_for_config(ChatAnthropic, config)
    return chat_model_cls(**kwargs)


# langchain-google-genai 4.x interprets max_retries=0 as "use the Google SDK
# default of 5 retries", not "disable retries". Setting it to 1 is the only way
# to actually defer retry policy to Nymeria's centralized stream retry logic.
# https://github.com/langchain-ai/langchain-google/discussions/1422
_GOOGLE_GENAI_DISABLE_RETRIES = 1


_GOOGLE_FAMILY_MODEL_MARKERS = ("gemini", "gemma")


def _google_foreign_provenance(message: Any) -> bool:
    """True when a history message is KNOWN to come from a non-Gemini model.

    Provenance is read from ``response_metadata``: the v1 ``model_provider``
    stamp when present, else the ``model_name``/``model`` stamp both
    langchain-anthropic and langchain-google-genai set. Unknown provenance
    (no stamp at all) deliberately reads as NOT foreign: wrongly dropping a
    genuine Gemini thinking block severs its thought-signature round-trip,
    which is the native route's whole purpose (gemini-3 tool follow-ups 4xx
    without it), while wrongly keeping a foreign block risks only what the
    strip below already guards case by case.
    """
    meta = getattr(message, "response_metadata", None) or {}
    provider = str(meta.get("model_provider") or "").strip().casefold()
    if provider:
        return "google" not in provider
    model = str(meta.get("model_name") or meta.get("model") or "").strip().casefold()
    if model:
        return not any(marker in model for marker in _GOOGLE_FAMILY_MODEL_MARKERS)
    return False


def _strip_foreign_reasoning_for_google(messages: List[Any]) -> List[Any]:
    """Drop reasoning artifacts the google-genai request builder cannot replay.

    The google route is the only provider route with no history sanitizer,
    and mixed-provider histories are first-class here (per-thread model
    switches, mid-turn fallback swaps), so foreign reasoning artifacts WILL
    reach it. Two failure classes, both real:

    - Nymeria's responses-wire capture stores reasoning as
      ``{"type": "reasoning", "summary": [...]}`` (no ``"reasoning"`` key).
      langchain-google-genai's ``_convert_to_parts`` does
      ``part["reasoning"]`` unconditionally, so ONE such block in history
      KeyErrors while building the request: every turn fails, including the
      compaction summary that would have rescued the thread (incident
      2026-08-09, Docker thread 00b626e8, gpt-5.5 history replayed to
      gemini-flash-5).
    - The builder base64-decodes any ``signature``/``extras.signature`` on
      thinking/reasoning blocks and sends it to Google as a
      ``thought_signature``. Anthropic thinking blocks are shape-identical
      to google's stored ones, so a claude-to-gemini switch would ship an
      Anthropic signature to Google.

    Rules: reasoning/thinking blocks from known-foreign messages are
    dropped; blocks missing the text key their google branch subscripts
    (``reasoning``/``thinking``) are dropped regardless of provenance; all
    other content passes through untouched. Messages are copied on change,
    never mutated (they are checkpointed state). A tool-call-free message
    whose content list empties entirely is dropped from the REQUEST (never
    the checkpoint): the library's ``_filter_messages`` removes only empty
    HumanMessages, so an empty assistant message would ship as
    ``Content(role="model", parts=[])``, the exact empty-parts 400 the
    2026-08-06 incident documented. A message WITH tool_calls survives with
    empty content (the builder emits its function-call parts).
    """
    sanitized: List[Any] = []
    for message in messages:
        content = getattr(message, "content", None)
        if (
            isinstance(message, AIMessage)
            and not getattr(message, "tool_calls", None)
            and _assistant_wire_content_is_empty(content)
        ):
            # A quiet completion (nodes._turn_did_tool_work) is checkpointed
            # empty; the builder would ship it as the empty-parts model
            # turn described above. Same drop as the emptied-by-strip case.
            continue
        if isinstance(message, AIMessage) and isinstance(content, list):
            foreign = _google_foreign_provenance(message)

            def _keep(block: Any) -> bool:
                if not isinstance(block, dict):
                    return True
                block_type = block.get("type")
                if block_type == "reasoning":
                    return (not foreign) and ("reasoning" in block)
                if block_type == "thinking":
                    return (not foreign) and ("thinking" in block)
                return True

            kept = [block for block in content if _keep(block)]
            if len(kept) != len(content):
                if not kept and not getattr(message, "tool_calls", None):
                    continue
                message = message.model_copy(update={"content": kept})
        sanitized.append(message)
    return sanitized


_SCHEMA_TYPE_HINT_KEYS = (
    "type",
    "$ref",
    "anyOf",
    "oneOf",
    "allOf",
    "enum",
    "properties",
    "items",
)


def _fill_untyped_array_items(schema: Any) -> None:
    """Give every array schema in ``schema`` typed ``items``, in place.

    Gemini hard-rejects an ARRAY schema without typed ``items``
    (INVALID_ARGUMENT "...properties[x].items: missing field"). Pydantic
    emits ``items: {}`` for a bare ``list`` type hint, and
    langchain-google-genai's converter DROPS a typeless ``items`` on the way
    to the wire, so the repair must key on missing OR typeless, never on
    missing alone (a missing-only predicate is a no-op against the real
    failure). Live incident 2026-08-10: `trigger_config.conditions` 400'd
    every turn on the antigravity route. Source annotations are fixed too;
    this net exists for arbitrary schemas (hot-loaded MCP tools).
    """
    if not isinstance(schema, dict):
        return
    if schema.get("type") == "array":
        items = schema.get("items")
        if not isinstance(items, dict) or not any(
            key in items for key in _SCHEMA_TYPE_HINT_KEYS
        ):
            schema["items"] = {"type": "string"}
    for prop in (schema.get("properties") or {}).values():
        _fill_untyped_array_items(prop)
    for defs_key in ("$defs", "definitions"):
        for definition in (schema.get(defs_key) or {}).values():
            _fill_untyped_array_items(definition)
    for union_key in ("anyOf", "oneOf", "allOf"):
        for variant in schema.get(union_key) or []:
            _fill_untyped_array_items(variant)
    for nested_key in ("items", "additionalProperties"):
        nested = schema.get(nested_key)
        if isinstance(nested, dict):
            _fill_untyped_array_items(nested)
    for prefix_item in schema.get("prefixItems") or []:
        _fill_untyped_array_items(prefix_item)


def _repair_tool_schemas_for_google(formatted_tools: List[dict]) -> List[dict]:
    """Copy-on-write repair of ``convert_to_openai_tool`` output for Gemini.

    Deep-copies each tool dict before repair: the source dicts can be shared
    with concurrently-bound non-google providers and must not be mutated.
    """
    repaired: List[dict] = []
    for tool in formatted_tools:
        tool = copy.deepcopy(tool)
        parameters = (tool.get("function") or {}).get("parameters")
        if isinstance(parameters, dict):
            _fill_untyped_array_items(parameters)
        repaired.append(tool)
    return repaired


def _create_google_genai_llm(config: LLMConfig) -> BaseChatModel:
    """Create a Google Gemini LLM using the dedicated partner package.

    Gemini 3+ returns thought signatures on its reasoning content blocks that
    must round-trip on every tool-call follow-up or the API returns 4xx. The
    OpenAI-compatible shim at https://generativelanguage.googleapis.com/v1beta/openai
    does not surface those signatures, so multi-turn agentic flows with
    reasoning enabled were silently broken. ``langchain-google-genai`` 4.x
    handles signature round-trip natively.

    Trade-off (accepted): the 4.0 release switched transport from gRPC to REST,
    which has been measured by the upstream community at a 50-90% latency
    increase on small Gemini Flash calls. That regression is the price of
    correctness for reasoning + tool-call interleaving on Gemini 3+.
    """
    try:
        from langchain_google_genai import ChatGoogleGenerativeAI
    except ImportError as exc:
        raise ImportError(
            "langchain-google-genai is required for the Google Gemini "
            "provider. Install with: pip install langchain-google-genai"
        ) from exc

    class _HistorySanitizingChatGoogleGenerativeAI(ChatGoogleGenerativeAI):
        """ChatGoogleGenerativeAI with the foreign-reasoning history strip.

        ``_prepare_request`` is the single seam every generate/stream path
        (sync and async) funnels through in langchain-google-genai 4.x, so
        sanitizing here covers graph turns, compaction summaries, and
        titling alike. Defined per factory call, mirroring the anthropic
        subclass shape above; LLM creation is not hot enough to warrant a
        cache.
        """

        def _prepare_request(self, messages: List[Any], **kwargs: Any) -> Any:
            return super()._prepare_request(
                _strip_foreign_reasoning_for_google(messages), **kwargs
            )

        def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
            """Repair untyped array schemas before the upstream bind.

            Upstream ``bind_tools`` runs ``convert_to_openai_tool`` on every
            tool and binds the dicts; this override performs the identical
            conversion first (the converter is idempotent on its own
            output), repairs untyped arrays, and hands the dicts to
            ``super()``. See ``_fill_untyped_array_items`` for why. A tool
            the converter cannot handle (upstream guards this with its own
            try/except for Google built-ins and proto declarations) binds
            unrepaired rather than erroring: the net must never reject what
            upstream would have accepted.
            """
            from langchain_core.utils.function_calling import (
                convert_to_openai_tool,
            )

            try:
                formatted = [convert_to_openai_tool(tool) for tool in tools]
            except Exception:  # noqa: BLE001 - mirror upstream's fallback.
                return super().bind_tools(tools, **kwargs)
            return super().bind_tools(
                _repair_tool_schemas_for_google(formatted), **kwargs
            )

    api_key = (
        config.api_key
        or os.getenv("GEMINI_API_KEY")
        or os.getenv("GOOGLE_GENERATIVE_AI_API_KEY")
    )
    if not api_key:
        raise ValueError(
            "Google Gemini requires GEMINI_API_KEY (or GOOGLE_GENERATIVE_AI_API_KEY)"
        )

    kwargs: dict[str, Any] = {
        "model": config.model,
        "google_api_key": api_key,
        "max_retries": _GOOGLE_GENAI_DISABLE_RETRIES,
    }

    if config.base_url:
        # Point the google-genai REST client at an alternate host. The
        # primary target is CLIProxy's native Gemini inbound surface: the
        # SDK appends /v1beta/models/{model}:generateContent to this base
        # and sends the key as x-goog-api-key, which CLIProxy checks
        # against its local api-keys list, so a bare host root (e.g.
        # http://localhost:8318) plus the CLIProxy local key in
        # config.api_key is the whole configuration. This is the lossless
        # antigravity route: real functionCall thoughtSignatures round-trip
        # verbatim (the proxy's gemini-inbound translator only substitutes
        # the bypass sentinel for missing/short signatures), where the
        # chat_completions shape structurally cannot carry them. Verified
        # live 2026-08-07 (shipped/07, the 2026-08-07 antigravity
        # native-Gemini route entry).
        # langchain-google-genai 4.x aliases base_url to client_options;
        # REST only, no gRPC implication.
        kwargs["base_url"] = config.base_url

    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    if config.top_p is not None:
        kwargs["top_p"] = config.top_p
    if config.top_k is not None:
        kwargs["top_k"] = config.top_k
    # Omitted when unset on purpose: see resolve_max_output_tokens.
    if config.max_tokens is not None:
        # Note: Gemini uses max_output_tokens, not max_tokens.
        kwargs["max_output_tokens"] = config.max_tokens
    if config.request_timeout is not None:
        kwargs["timeout"] = config.request_timeout

    # Gemini 3+ uses thinking_level (low/medium/high); Gemini 2.5 uses
    # thinking_budget (int tokens). Map Nymeria's reasoning_effort axis onto
    # whichever the model accepts. We pick thinking_level when extended
    # thinking is requested for any 3.x model, and thinking_budget for older
    # 2.x reasoning models.
    if config.extended_thinking or config.reasoning_effort is not None:
        model_name = (config.model or "").lower()
        is_gemini_3_plus = "gemini-3" in model_name or "gemini-4" in model_name
        effort = (str(config.reasoning_effort or "") or "medium").strip().lower()
        if is_gemini_3_plus:
            # thinking_level tops out at "high"; 3.x cannot fully disable
            # thinking, so "off" maps to the lowest listed level. The pro
            # line accepts low/high ONLY (the CLIProxy channel registries,
            # hermes-agent, and openclaw all clamp pro to low/high, 3-way
            # agreement recorded 2026-08-05; level validation is a hard
            # 400, never a clamp), so pro maps medium up to "high" the
            # same way the openai-path mirror and clamp_reasoning_effort
            # do. Flash keeps medium and floors at "minimal".
            if "pro" in model_name:
                level_map = {
                    "off": "low",
                    "low": "low",
                    "medium": "high",
                    "high": "high",
                    "xhigh": "high",
                    "max": "high",
                }
                kwargs["thinking_level"] = level_map.get(effort, "high")
            else:
                level_map = {
                    "off": "minimal",
                    "low": "low",
                    "medium": "medium",
                    "high": "high",
                    "xhigh": "high",
                    "max": "high",
                }
                kwargs["thinking_level"] = level_map.get(effort, "medium")
        elif effort == "off":
            # 2.5 flash/flash-lite disable with budget 0; 2.5 pro rejects 0
            # and uses 128 as its documented minimum.
            kwargs["thinking_budget"] = 128 if "pro" in model_name else 0
        else:
            budget_map = {
                "low": 1024,
                "medium": 4096,
                "high": 16384,
                "xhigh": 24576,
                "max": 32768,
            }
            budget = budget_map.get(effort, 4096)
            if "pro" not in model_name and budget > 24576:
                # 2.5 flash/flash-lite cap thinking_budget at 24576; only
                # 2.5 pro accepts up to 32768.
                budget = 24576
            kwargs["thinking_budget"] = budget
        if effort == "off":
            # Honest "off", native-path half: the level/budget maps above
            # already floor the effort at the lowest each line accepts
            # (3.x cannot fully disable thinking); hiding the thoughts is
            # the other reachable half, mirroring what the
            # chat_completions route gets from the proxy's explicit
            # "none" (ModeNone: floor the level, includeThoughts false).
            # thinking_level's Literal has no "none", so this pair is the
            # closest the typed field allows.
            kwargs["include_thoughts"] = False

    return _HistorySanitizingChatGoogleGenerativeAI(**kwargs)


def _create_bedrock_llm(config: LLMConfig) -> BaseChatModel:
    """Create an AWS Bedrock chat model via ChatBedrockConverse.

    Uses the Converse API (recommended over the legacy ChatBedrock) so the
    same ``thinking`` parameter shape works across all Bedrock models that
    support extended reasoning (Anthropic Claude, etc.). Credentials are
    resolved through boto3's default chain (env vars, ~/.aws/credentials,
    IAM role); Nymeria does not parse inline access-key/secret pairs.

    Future: detect ``model_id`` starting with ``anthropic.`` and specialize to
    ``ChatAnthropicBedrock`` for closer parity with native Anthropic feature
    flags. Out of scope for the Tier 1 adoption.
    """
    try:
        from langchain_aws import ChatBedrockConverse
    except ImportError as exc:
        raise ImportError(
            "langchain-aws is required for the AWS Bedrock provider. "
            "Install with: pip install langchain-aws"
        ) from exc

    kwargs: dict[str, Any] = {
        "model_id": config.model,
        "max_retries": 0,
    }

    region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
    if region:
        kwargs["region_name"] = region

    endpoint = config.base_url or os.getenv("AWS_BEDROCK_ENDPOINT_URL")
    if endpoint:
        kwargs["endpoint_url"] = endpoint

    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    if config.top_p is not None:
        kwargs["top_p"] = config.top_p
    # Omitted when unset on purpose: see resolve_max_output_tokens.
    if config.max_tokens is not None:
        kwargs["max_tokens"] = config.max_tokens
    if config.request_timeout is not None:
        # langchain-aws plumbs HTTP timeouts via the boto3 Config object,
        # not a top-level kwarg. Surface as a hint via additional_kwargs so
        # downstream wrappers can act on it without forcing a botocore import.
        kwargs.setdefault("additional_model_request_fields", {})

    return ChatBedrockConverse(**kwargs)


def _ollama_part_is_shippable(part: Any) -> bool:
    """What langchain-ollama 1.1.x's converter ACCEPTS, not what it dispatches
    on: a string; ``text``; ``tool_use`` (skipped, the calls ride
    ``tool_calls``); ``image_url`` with a string url or a ``{"url": str}``
    dict (a malformed one raises); a data block ONLY when it is a base64
    image (``_get_image_from_data_content_block`` raises on ``file``,
    ``audio``, ``video``, ``text-plain`` and on a URL-sourced image, though
    ``is_data_content_block`` is True for all of them). Anything else, a
    non-dict part included, fails in the converter."""
    if isinstance(part, str):
        return True
    if not isinstance(part, dict):
        return False
    kind = part.get("type")
    if kind in ("text", "tool_use"):
        return True
    if kind == "image_url":
        url = part.get("image_url")
        return isinstance(url, str) or (isinstance(url, dict) and isinstance(url.get("url"), str))
    if kind == "image":
        if isinstance(part.get("base64"), str):
            return True
        return part.get("source_type") == "base64" and isinstance(part.get("data"), str)
    return False


def _strip_unshippable_parts_for_ollama(messages: List[Any]) -> List[Any]:
    """Drop the AIMessage content parts langchain-ollama's converter rejects.

    ``ChatOllama._convert_messages_to_ollama_messages`` (1.1.x) raises on
    any part outside ``_ollama_part_is_shippable`` (``ValueError:
    Unsupported message content type`` for an unknown type, a different
    ``ValueError`` for a non-image data block or a malformed ``image_url``,
    ``AttributeError`` for a non-dict part). Mixed-provider histories are
    first-class here (per-thread model switches, mid-turn fallback swaps),
    so Anthropic ``thinking`` blocks and the responses-wire ``{"type":
    "reasoning", "summary": [...]}`` capture WILL reach this route, and one
    such block failed every turn, including the compaction summary that
    would have rescued the thread (#387; the same failure class as the
    google route's 2026-08-09 incident). The strip runs BEFORE the vendor's
    own v1 unpack (``_convert_from_v1_to_ollama``, which would turn a
    ``non_standard`` block into text); that path needs ``output_version ==
    "v1"``, which nothing here sets (the responses routes use
    ``responses/v1``), so nothing is lost today.

    No provenance rule, unlike ``_strip_foreign_reasoning_for_google``:
    Ollama's own reasoning rides ``additional_kwargs["reasoning_content"]``
    (shipped as ``thinking``), never a content part, and there is no
    signature round-trip to protect, so a reasoning part here is always
    unshippable whatever produced it. Messages are copied on change, never
    mutated (they are checkpointed state). Scope is AIMessage, as on the
    google route; a message that empties is the #384 subclass's business.
    """
    sanitized: List[Any] = []
    for message in messages:
        content = getattr(message, "content", None)
        if isinstance(message, AIMessage) and isinstance(content, list):
            kept = [part for part in content if _ollama_part_is_shippable(part)]
            if len(kept) != len(content):
                message = message.model_copy(update={"content": kept})
        sanitized.append(message)
    return sanitized


def _create_ollama_native_llm(config: LLMConfig) -> BaseChatModel:
    """Create an Ollama chat model speaking the native /api/chat protocol.

    ``langchain-ollama`` covers Ollama's native protocol only (port 11434,
    ``/api/chat`` and ``/api/generate``). Reasoning-capable Ollama builds
    (qwen3, deepseek-r1, gpt-oss) surface ``<think>`` content via the
    ``reasoning_content`` channel here, which round-trips natively.

    The OpenAI-compatible shim at ``/v1/chat/completions`` routes through
    ``_create_openai_compatible_llm`` when ``provider_route`` is
    ``openai_compat``. The default ``ollama`` route is native because that is
    the only route that preserves reasoning round-trip for qwen3, deepseek-r1,
    and gpt-oss.
    """
    try:
        from langchain_ollama import ChatOllama
    except ImportError as exc:
        raise ImportError(
            "langchain-ollama is required for the native Ollama provider. "
            "Install with: pip install langchain-ollama"
        ) from exc

    base_url = config.base_url or os.getenv("OLLAMA_BASE_URL") or "http://localhost:11434"
    # Strip trailing /v1 if present: the native protocol lives at the root, not
    # under /v1 (which is the OpenAI-compat shim).
    base_url = base_url.rstrip("/")
    if base_url.endswith("/v1"):
        base_url = base_url[: -len("/v1")]

    kwargs: dict[str, Any] = {
        "model": config.model,
        "base_url": base_url,
    }

    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    if config.top_p is not None:
        kwargs["top_p"] = config.top_p
    if config.top_k is not None:
        kwargs["top_k"] = config.top_k
    # Omitted when unset on purpose: see resolve_max_output_tokens.
    if config.max_tokens is not None:
        # Ollama uses num_predict (max tokens to generate).
        kwargs["num_predict"] = config.max_tokens
    if config.ollama_num_ctx is not None:
        kwargs["num_ctx"] = int(config.ollama_num_ctx)
    if config.request_timeout is not None:
        kwargs["timeout"] = config.request_timeout

    # Native Ollama exposes reasoning via the `reasoning` toggle (string for
    # gpt-oss, bool for qwen3/deepseek-r1). Map both onto reasoning_effort when
    # extended thinking is requested; let the ChatOllama default handle the
    # remaining models.
    if config.extended_thinking or config.reasoning_effort is not None:
        effort = str(config.reasoning_effort or "").strip().lower()
        model_name = (config.model or "").lower()
        if "gpt-oss" in model_name:
            # gpt-oss accepts low/medium/high only and cannot disable
            # reasoning: off degrades to low, xhigh/max to high.
            if effort == "off":
                effort = "low"
            elif effort in {"xhigh", "max"}:
                effort = "high"
            kwargs["reasoning"] = (
                effort if effort in {"low", "medium", "high"} else True
            )
        elif effort == "off":
            # Explicit off wins over extended_thinking.
            kwargs["reasoning"] = False
        else:
            kwargs["reasoning"] = True

    class _HistorySanitizingChatOllama(ChatOllama):
        """ChatOllama that drops empty assistant turns from the REQUEST.

        A quiet completion (``nodes._turn_did_tool_work``: a tool-only round
        the model ended without text) is checkpointed as an EMPTY assistant
        message. langchain-ollama 1.1.x ships it as ``{"role": "assistant",
        "content": ""}`` (pinned by
        ``test_ollama_vendor_still_ships_an_empty_assistant_turn``): Ollama
        does not reject it, but every later call replays a junk model turn
        into the chat template. Same treatment as the google route
        (``_strip_foreign_reasoning_for_google``): a tool-call-free empty
        AIMessage leaves the request, never the checkpoint; one WITH tool
        calls stays (the builder emits its tool_calls), and so does one
        carrying ``reasoning_content``: this route replays reasoning on
        every turn by design (``reasoning_passback``), and the vendor ships
        it as ``thinking`` beside the empty content, which Ollama accepts.
        Only a message with nothing at all is dropped. #384. Content parts
        the vendor converter would raise on are stripped first
        (``_strip_unshippable_parts_for_ollama``, #387).
        ``_convert_messages_to_ollama_messages`` is the single seam:
        ``_chat_params`` calls it for every generate and stream path, sync
        and async. Defined per factory call, like the google subclass.
        """

        def _convert_messages_to_ollama_messages(self, messages: Any) -> Any:
            # Unshippable parts first (#387), then the empty-turn drop: a
            # message the strip emptied is treated like any other empty one.
            kept = [
                message
                for message in _strip_unshippable_parts_for_ollama(list(messages))
                if not (
                    isinstance(message, AIMessage)
                    and not getattr(message, "tool_calls", None)
                    and not (getattr(message, "additional_kwargs", None) or {}).get(
                        "reasoning_content"
                    )
                    and _assistant_wire_content_is_empty(getattr(message, "content", None))
                )
            ]
            return super()._convert_messages_to_ollama_messages(kept)

    return _HistorySanitizingChatOllama(**kwargs)
