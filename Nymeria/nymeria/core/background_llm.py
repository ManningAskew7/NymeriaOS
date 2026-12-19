"""The background model's call route (the optional ``background`` role).

One builder for every one-shot background call (``extraction_prompt``, Outlook
attachment reading, RAG blurbs and rerank, thread titles, ``nym.llm``'s
default), so the route rules live in one place:

- an explicit ``LLM_BACKGROUND_BASE_URL`` wins;
- a model on the main provider inherits ``LLM_BASE_URL`` verbatim (this keeps
  CLIProxy working: the proxy is reached through the generic base URL, not a
  provider-specific env var);
- a cross-provider model derives the matching CLIProxy path when the main
  endpoint is CLIProxy, else uses that provider's own endpoint
  (:func:`cross_provider_endpoint`, shared with ``nym.llm`` model overrides).

Background jobs are simple by design, so a weak or local model can do them: the
config pins the lowest reasoning effort the model's ladder allows, binds no
tools, and carries no sampling overrides (several current models reject them).

Background is optional. When it is unset the builder raises
:class:`~nymeria.config.model_tiers.BackgroundModelNotConfigured`; there is no
fallback to the main model or a built-in default, because either would spend the
user's money or compute without asking. Callers turn that into their own error
(:func:`background_unset_error` for tools) or take a non-LLM path.
"""

from __future__ import annotations

import logging
from typing import Any, NamedTuple, Optional

from ..config.model_tiers import (
    BACKGROUND,
    BACKGROUND_SET_HOW,
    BackgroundModelNotConfigured,
    background_configured,
    resolve_role,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BackgroundModelNotConfigured",
    "BackgroundResult",
    "background_configured",
    "background_unset_error",
    "build_background_llm_config",
    "cross_provider_endpoint",
    "invoke_background",
    "response_text",
]


def background_unset_error(needs: str, instead: str = "") -> str:
    """The ``[Error]:`` string a tool returns when a background-only feature runs unset.

    ``needs`` names the feature ("extraction_prompt"); ``instead`` is the
    non-background way forward for the agent, so it can carry on without one.
    """
    parts = [f"[Error]: {needs} needs a background model, and none is set."]
    if instead:
        parts.append(instead.strip())
    parts.append(f"The user can set one with {BACKGROUND_SET_HOW}.")
    return " ".join(parts)


def cross_provider_endpoint(settings: Any, provider: str) -> dict:
    """Endpoint, key and route for a provider OTHER than the main one.

    When the main endpoint is CLIProxy, the matching proxy path is derived (one
    container fronts the Anthropic and OpenAI paths); otherwise the provider's
    own configured or default endpoint is used. A configured Anthropic base URL
    means a proxy, so it takes the proxy key rather than the direct one.
    """
    from ..config.llm_providers import (
        cliproxy_base_url_for_provider,
        resolve_provider_base_url,
        resolve_provider_route,
    )

    from .llm_provider_utils import gatekeeper_base_url, stored_llm_key_for

    base_url = cliproxy_base_url_for_provider(
        provider, settings.llm_base_url
    ) or resolve_provider_base_url(provider, settings=settings)
    api_key = stored_llm_key_for(provider, base_url, settings=settings)
    base_url = gatekeeper_base_url(provider, base_url, api_key, settings=settings)
    return {
        "base_url": base_url,
        "api_key": api_key,
        "provider_route": resolve_provider_route(
            provider, global_route=getattr(settings, "llm_provider_route", None)
        ),
    }


# Extra output budget added to a capped background call on a model whose
# thinking cannot be disabled (the clamp returns a level above "off").
THINKING_HEADROOM_TOKENS = 2048


def build_background_llm_config(
    settings: Any,
    *,
    max_tokens: Optional[int],
    request_timeout: int = 90,
) -> Any:
    """An ``LLMConfig`` for one background call.

    ``max_tokens`` None leaves the output cap to the provider factory's
    per-model default. Raises ``BackgroundModelNotConfigured`` when no
    background model is set.
    """
    from ..config.llm_providers import (
        normalize_llm_provider,
        resolve_provider_base_url,
        resolve_provider_route,
    )
    from ..config.model_capabilities import clamp_reasoning_effort
    from ..vendor.react_agent.config import LLMConfig
    from .llm_provider_utils import gatekeeper_base_url

    ref = resolve_role(BACKGROUND, settings)
    if ref is None:  # pragma: no cover - BACKGROUND is always a role name
        raise BackgroundModelNotConfigured()
    provider, model, override_base_url = ref
    main_provider = normalize_llm_provider(settings.llm_provider or "")
    # The route for THIS provider: the global route when the provider supports
    # it, else the provider's own default (an ollama background model on an
    # anthropic deployment must not inherit anthropic's route).
    provider_route = resolve_provider_route(
        provider, global_route=getattr(settings, "llm_provider_route", None)
    )

    if override_base_url:
        # Explicit override always wins (a local model server, a specific proxy).
        base_url = resolve_provider_base_url(
            provider,
            configured_base_url=override_base_url,
            provider_route=provider_route,
            settings=settings,
        )
        from .llm_provider_utils import stored_llm_key_for

        # An override that spells the global CLIProxy itself is the same
        # proxy, so it takes the same key as the derived arm below.
        api_key = stored_llm_key_for(provider, base_url, settings=settings)
    elif provider == main_provider:
        # Same provider as main: inherit the main base_url and key verbatim.
        base_url = settings.llm_base_url
        if provider == "anthropic":
            api_key = (
                settings.anthropic_api_key
                if base_url
                else (settings.anthropic_direct_api_key or settings.anthropic_api_key)
            )
        else:
            api_key = {
                "openai": settings.openai_api_key,
                "openrouter": settings.openrouter_api_key,
            }.get(provider) or settings.get_api_key_for_provider()
        base_url = gatekeeper_base_url(provider, base_url, api_key, settings=settings)
    else:
        endpoint = cross_provider_endpoint(settings, provider)
        base_url = endpoint["base_url"]
        api_key = endpoint["api_key"]

    # The lowest effort the model accepts: "off" where thinking can be
    # disabled, else the bottom of its ladder. A simple job never pays for
    # provider-default thinking (backlog #150's effortless-caller finding).
    effort = clamp_reasoning_effort(provider, model, "off", provider_route)
    if max_tokens is not None and effort not in (None, "off"):
        # Thinking cannot be switched off on this model, and it is billed
        # against max_tokens and emitted first, so a small answer budget (a
        # title's 40 tokens) could be spent before any text. The headroom
        # is a ceiling, not a cost: a low-effort answer stops when done.
        max_tokens += THINKING_HEADROOM_TOKENS

    return LLMConfig(
        provider=provider,
        model=model,
        api_key=api_key,
        base_url=base_url,
        temperature=None,
        max_tokens=max_tokens,
        provider_route=provider_route,
        openai_api_mode=settings.openai_api_mode,
        request_timeout=request_timeout,
        stream_max_retries=0,
        reasoning_effort=effort,
        extended_thinking=False,
    )


class BackgroundResult(NamedTuple):
    """What one background call produced, and whether the model was cut mid-output.

    ``truncated`` is the #198 completeness signal: True when the response's
    own metadata says generation stopped at the output ceiling
    (finish_reason length/max_tokens, stop_reason max_tokens, or the
    Responses-API status=incomplete), judged provider-blind by
    ``vendor.react_agent.nodes.is_truncated_metadata``. Callers render it
    beside their attribution (``[Extracted by ...]``, ``[Transcribed by ...]``) so a cut table cannot
    read as a complete one. Error results carry ``truncated=False``: the
    error string is the whole story there.
    """

    text: str
    model: str
    truncated: bool = False


def response_text(content: Any) -> str:
    """A chat response's text: list content (thinking, tool-use and text
    blocks, as langchain-anthropic returns whenever thinking ran) keeps only
    the text parts; anything else is stringified. Stripped."""
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            value = part.get("text") if isinstance(part, dict) else part
            if isinstance(value, str) and value:
                parts.append(value)
        return " ".join(parts).strip()
    return str(content or "").strip()


# Backoff before the single transient-fault retry in invoke_background. Short on
# purpose: this runs inside a user-facing tool call.
_RETRY_DELAY_SECONDS = 1.0


def _is_transient_background_error(error: Exception) -> bool:
    """True for faults worth one quick in-tool retry.

    Inherits the chat path's ``is_retryable_llm_error`` classification (5xx,
    timeouts, connection drops, and its 408/409/425 statuses) MINUS rate
    limits: on a CLIProxy route a 429 means a subscription quota window
    measured in hours, where retrying inside a tool call adds latency for
    nothing (#161: a user turn is worth the wait; a tool sub-call is not).
    The 429 exclusion checks status and text independently on purpose: the
    text guard stays correct even if the upstream predicate ever grows a
    rate-limit text marker.
    """
    from .agent_results import extract_http_status_code
    from ..vendor.react_agent.nodes import is_retryable_llm_error

    if extract_http_status_code(error) == 429:
        return False
    text = str(error).casefold()
    if "rate limit" in text or "rate_limit" in text:
        return False
    return is_retryable_llm_error(error)


def invoke_background(
    config, messages, *, label: str = "Extraction", retry: bool = True
) -> BackgroundResult:
    """Run one background-model call and return its text, model and truncation.

    Shared by ``run_extraction``, the Outlook attachment reader and thread
    titles so the call discipline lives in one place: callbacks severed, one retry on transient
    faults only, list content flattened to text, the #198 truncation witness
    read from the response's own metadata, and a failure rendered as an
    ``[Error]: {label} step failed: ...`` string with no URLs or keys (a
    CLIProxy quota hint is appended when it applies). On any failure ``model``
    is empty, so callers branch on ``text.startswith("[Error]:")``.

    ``retry=False`` skips the transient-fault retry, for callers with their
    own fallback and a time budget (the Outlook reader falls back to a PDF's
    text layer rather than wait out a second timeout).
    """
    import time

    from ..vendor.react_agent.providers import create_llm

    try:
        llm = create_llm(config)
        # callbacks=[] severs this nested call from the parent agent's
        # astream_events stream, so the result lands ONLY in the tool result
        # and never leaks token-by-token into the live transcript (mirrors the
        # callbacks=[] isolation used for chat()-from-inside-a-tool in agent.py).
        # One deliberate retry on transient faults only; see
        # _is_transient_background_error for why 429 is excluded.
        result = None
        for attempt in (0, 1):
            try:
                result = llm.invoke(messages, config={"callbacks": []})
                break
            except Exception as invoke_error:
                if retry and attempt == 0 and _is_transient_background_error(invoke_error):
                    logger.warning(
                        "%s background call transient failure (%s); retrying once",
                        label,
                        type(invoke_error).__name__,
                    )
                    time.sleep(_RETRY_DELAY_SECONDS)
                    continue
                raise
        text = response_text(getattr(result, "content", ""))
        if not text:
            return BackgroundResult(f"[Error]: {label} model returned no content.", "")
        from ..vendor.react_agent.nodes import is_truncated_metadata

        # The response's own stop reason is the one deterministic witness of
        # an output-ceiling cut (#198): the text of a mid-table cut looks
        # complete, which is the whole defect.
        truncated = is_truncated_metadata(getattr(result, "response_metadata", None) or {})
        return BackgroundResult(text, (config.model or ""), truncated)
    except Exception as e:  # noqa: BLE001 - never leak provider URLs/keys from the exception text
        logger.error("%s background call failed: %s", label, e, exc_info=True)
        detail = f"{type(e).__name__} (see server logs)"
        hint = ""
        try:
            # Shared canned CLIProxy copy, no URLs or keys (#148/#161): before
            # this, a documented quota-window condition surfaced as a bare
            # exception class name and read as a mystery provider bug.
            from .agent_results import extract_http_status_code
            from .llm_provider_utils import cliproxy_failure_hint

            hint = cliproxy_failure_hint(
                getattr(config, "base_url", None) or "",
                str(e),
                status_code=extract_http_status_code(e),
            )
        except Exception:  # noqa: BLE001 - the hint must never break error reporting
            hint = ""
        if hint:
            detail = f"{detail}. {hint}"
        return BackgroundResult(f"[Error]: {label} step failed: {detail}", "")
