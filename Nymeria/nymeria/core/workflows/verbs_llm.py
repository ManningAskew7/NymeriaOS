"""``nym.llm``: a one-shot configured LLM call, the safest AI primitive.

No thread, no lock, no recursion (plan: "The SDK surface"). The model
defaults to the user's BACKGROUND model: workflow glue steps (triage,
classify, extract) are the economic case for a one-shot. Background is
optional, so an unset one is a VerbError that names the fix; an author who
wants thread-grade quality passes ``model="main"`` or a ``provider:model`` ref.

Heavy imports are function-local (the repo circular-import idiom); the small
module-level aliases are deliberate monkeypatch seams for tests (the
``service_integration_base`` pattern).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Any, Optional

from .registry import VerbContext, VerbError, register_verb
from .structured import ainvoke_structured, normalize_message_content

logger = logging.getLogger(__name__)

# The role nym.llm runs on when the caller names no model.
DEFAULT_LLM_MODEL = "background"


def _current_agent() -> Optional[Any]:
    """Seam: the active agent runtime."""
    from ...tools.utils import current_agent

    return current_agent()


def _create_llm(config: Any) -> Any:
    """Seam: the provider factory."""
    from ...vendor.react_agent.providers import create_llm

    return create_llm(config)


def build_llm_for_thread(
    agent: Any,
    thread_id: str,
    model: Optional[str],
    acting_user_id: Optional[str] = None,
) -> Any:
    """A configured chat model for ``thread_id`` with an optional model override.

    ``model`` accepts a role (``main``/``background``, or a legacy spelling), a
    ``provider:model`` ref, or a bare model name on the thread's provider.

    - ``background`` runs the canonical background route
      (``core/background_llm.build_background_llm_config``: its own endpoint,
      the base URL override, the lowest effort), never the thread's endpoint.
      Unset raises a VerbError naming the fix; there is no fallback to main.
    - Anything else starts from the per-thread accessor (per-thread overrides
      and the reasoning-effort clamp already applied). A same-provider swap
      keeps the thread's endpoint and key; a cross-provider swap resolves that
      provider's endpoint and key from settings
      (``background_llm.cross_provider_endpoint``). The reasoning effort is
      re-clamped for the new model: the thread's value was clamped for the
      ORIGINAL model's ladder.

    ``acting_user_id`` (the workflow run's user) is the credential-owner
    fallback for unclaimed threads (dev-todo #76), so a scheduled workflow
    running on a synthetic thread id resolves user-owned vault LLM
    credentials exactly like an interactive turn.
    """
    from ...config.model_tiers import (
        BACKGROUND,
        BackgroundModelNotConfigured,
        canonical_role,
        resolve_role,
        split_provider_model,
    )

    wanted = str(model or "").strip()
    if canonical_role(wanted) == BACKGROUND:
        from ..background_llm import build_background_llm_config

        try:
            cfg = build_background_llm_config(agent.settings, max_tokens=None)
        except BackgroundModelNotConfigured as exc:
            raise VerbError(
                f"nym.llm runs on the background model by default. {exc} "
                'Or pass model="main" to use the main model.'
            ) from None
        return _create_llm(cfg)

    if acting_user_id:
        cfg = agent.get_llm_config_for_thread(thread_id, acting_user_id)
    else:
        cfg = agent.get_llm_config_for_thread(thread_id)
    if wanted:
        ref = resolve_role(wanted, agent.settings)
        if ref is not None:
            provider, model_name = ref.provider, ref.model
        else:
            provider, model_name = split_provider_model(wanted, cfg.provider)
        if model_name and (provider != cfg.provider or model_name != cfg.model):
            if provider == cfg.provider:
                cfg = replace(cfg, model=model_name)
            else:
                cfg = replace(
                    cfg,
                    provider=provider,
                    model=model_name,
                    **_cross_provider_overrides(agent.settings, provider),
                )
            cfg = replace(
                cfg,
                reasoning_effort=_reclamp_effort(
                    provider, model_name, cfg.reasoning_effort, cfg.provider_route
                ),
            )
    if not cfg.model:
        raise VerbError("no LLM model is configured for this thread")
    return _create_llm(cfg)


def _cross_provider_overrides(settings: Any, provider: str) -> dict:
    """Endpoint/key/route for a provider OTHER than the thread's own (seam)."""
    from ..background_llm import cross_provider_endpoint

    return cross_provider_endpoint(settings, provider)


def _reclamp_effort(provider: str, model: str, effort: Any, provider_route: Any) -> Any:
    from ..agent_llm_config import _clamp_reasoning_effort_for_model

    return _clamp_reasoning_effort_for_model(provider, model, effort, provider_route)


@register_verb(
    "llm",
    ai=True,
    positional=("prompt",),
    description="One-shot configured LLM call; schema= returns validated JSON.",
)
async def _llm_verb(ctx: VerbContext, verb: str, args: dict) -> Any:
    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        raise VerbError("nym.llm requires a non-empty prompt")
    schema = args.get("schema")
    model = args.get("model", DEFAULT_LLM_MODEL)

    agent = _current_agent()
    if agent is None:
        raise VerbError("no agent runtime is available for nym.llm")

    # Config assembly reads thread/account stores (sync file/DB I/O); keep it
    # off the event loop like every other sync surface these verbs touch.
    llm = await asyncio.to_thread(
        build_llm_for_thread, agent, ctx.thread_id, model, ctx.user_id
    )

    if schema is not None:
        return await ainvoke_structured(llm, prompt, schema)

    # callbacks=[] severs this nested call from any parent stream (the
    # llm_extract idiom): the reply belongs to the workflow, not a transcript.
    reply = await llm.ainvoke(prompt, config={"callbacks": []})
    text = normalize_message_content(reply)
    if not text:
        raise VerbError("the model returned no content")
    return text
