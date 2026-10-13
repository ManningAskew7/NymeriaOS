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

from typing import Any, Optional

from ..config.model_tiers import (
    BACKGROUND,
    BACKGROUND_SET_HOW,
    BackgroundModelNotConfigured,
    background_configured,
    resolve_role,
)

__all__ = [
    "BackgroundModelNotConfigured",
    "background_configured",
    "background_unset_error",
    "build_background_llm_config",
    "cross_provider_endpoint",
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
        resolve_provider_api_key,
        resolve_provider_base_url,
        resolve_provider_route,
    )

    base_url = cliproxy_base_url_for_provider(
        provider, settings.llm_base_url
    ) or resolve_provider_base_url(provider, settings=settings)
    if provider == "anthropic":
        api_key = (
            settings.anthropic_api_key
            if base_url
            else (settings.anthropic_direct_api_key or settings.anthropic_api_key)
        )
    else:
        api_key = resolve_provider_api_key(provider, settings=settings)
    return {
        "base_url": base_url,
        "api_key": api_key,
        "provider_route": resolve_provider_route(
            provider, global_route=getattr(settings, "llm_provider_route", None)
        ),
    }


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
        resolve_provider_api_key,
        resolve_provider_base_url,
    )
    from ..config.model_capabilities import clamp_reasoning_effort
    from ..vendor.react_agent.config import LLMConfig

    ref = resolve_role(BACKGROUND, settings)
    if ref is None:  # pragma: no cover - BACKGROUND is always a role name
        raise BackgroundModelNotConfigured()
    provider, model, override_base_url = ref
    main_provider = normalize_llm_provider(settings.llm_provider or "")
    provider_route = getattr(settings, "llm_provider_route", None)

    if override_base_url:
        # Explicit override always wins (a local model server, a specific proxy).
        base_url = resolve_provider_base_url(
            provider, configured_base_url=override_base_url, settings=settings
        )
        if provider == "anthropic":
            api_key = settings.anthropic_api_key
        else:
            api_key = resolve_provider_api_key(provider, settings=settings)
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
    else:
        endpoint = cross_provider_endpoint(settings, provider)
        base_url = endpoint["base_url"]
        api_key = endpoint["api_key"]
        provider_route = endpoint["provider_route"]

    # The lowest effort the model accepts: "off" where thinking can be
    # disabled, else the bottom of its ladder. A simple job never pays for
    # provider-default thinking (backlog #150's effortless-caller finding).
    effort = clamp_reasoning_effort(provider, model, "off", provider_route)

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
