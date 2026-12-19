"""Plan an LLM provider switch: resolve, translate, test, and write NOTHING.

``/provider switch`` used to write one setting (``llm_provider``) and leave the
model, the base URL and the conversation's own override for the user to fix by
hand, so a switch typed on a phone produced a broken route and no words about
why (2026-12-17). A route is all four together. This module works out the whole
new route, proves it answers, and returns the patches for the command to write.

How it stays honest:

- The candidate route is resolved by ``get_llm_config_for_thread``, the SAME
  function the next turn uses, over a prospective copy of the settings and the
  thread config. Address, key, wire route and API mode are therefore the ones a
  turn will really get, and no second key ladder exists here to drift.
- The model tested is the one THIS conversation will run. Testing the global
  default instead is not neutral: on a proxy that pauses a whole login after one
  model's limit, a probe of the wrong model breaks the right one.
- A CLIProxy gatekeeper key never reaches a vendor's host, and an address is
  only given up on for the next one when it REFUSED the key (401/403). Anything
  else stops there, so a subscription route that is briefly down never turns
  into a pay-per-token one unannounced.

Both command client shapes reach :func:`plan_llm_route` (in process, or over
``POST /settings/llm/route-plan``), so the two cannot drift.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from ..config.llm_providers import (
    cliproxy_base_url_for_provider,
    get_llm_provider_spec,
    is_google_native_provider,
    is_openai_compatible_provider,
    normalize_llm_provider,
    provider_requires_api_key,
)
from ..config.model_tiers import is_model_role, split_provider_model
from ..config.vendor_keys import VENDOR_KEY_SLOTS
from .llm_provider_utils import (
    GOOGLE_NATIVE_BASE_URL,
    base_url_allows_no_api_key,
    gatekeeper_key_astray,
    global_cliproxy_key_for,
    is_vendor_address,
    proxy_address_for,
)

if TYPE_CHECKING:
    from ..api.schemas.settings import OpenAIApiMode
    from .agent_llm_config import LLMConfigHost

logger = logging.getLogger(__name__)

# The name a user types when they mean "back to my subscription proxy" rather
# than a vendor. Not a registry provider: it maps to the provider whose models
# the current model belongs to, restricted to the proxy's own address.
CLIPROXY_PSEUDO_PROVIDER = "cliproxy"

# Thread fields that belong to ONE provider's route. Moving a thread to another
# provider clears them; the model is translated instead.
THREAD_ROUTE_PINS = (
    "provider",
    "base_url",
    "api_key",
    "openai_api_mode",
    "provider_route",
)

MODEL_SUGGESTIONS = 12

# Well under the 30 s read timeout of both command HTTP clients (the command
# still has its writes to do), so a provider that
# hangs comes back as this module's own answer, not a transport error.
PLAN_DEADLINE_SECONDS = 20.0

# ── Model ids across providers ───────────────────────────────────────────────

_DATE_SUFFIX = re.compile(r"-(?:20\d{6}|20\d{2}-\d{2}-\d{2})$")


def model_key(model_id: str) -> str:
    """A spelling-independent key for one model (a ``:variant`` stays in it).

    The same model has a different id on every route: ``claude-opus-5-5`` on
    Anthropic and the proxy, ``anthropic/claude-opus-5.5`` on OpenRouter,
    ``models/gemini-...`` on Google. The vendor path, dot-or-dash versions, a
    ``-latest`` alias and a release date are spelling, so they drop out.
    """
    text = str(model_id or "").strip().casefold().rsplit("/", 1)[-1]
    text = re.sub(r"[._\s]+", "-", text)
    text = text.removesuffix("-latest")
    return _DATE_SUFFIX.sub("", text)


def _release_date(model_id: str) -> str:
    found = _DATE_SUFFIX.search(str(model_id or "").strip().casefold())
    return found.group(0).replace("-", "") if found else ""


def _vendor(model_id: str) -> str:
    """Whose model an id says it is (``openai/gpt-5``), "" when it does not.
    Google's ``models/`` is a collection, not an owner."""
    path = str(model_id or "").strip().casefold().rpartition("/")[0]
    owner = path.rpartition("/")[2]
    return "" if owner == "models" else owner


def _clash(one: str, other: str) -> bool:
    return bool(one and other and one != other)


def match_model(wanted: str, available: Iterable[str]) -> str | None:
    """The id in ``available`` that names the same model as ``wanted``.

    Exact first, then ignoring case, then by :func:`model_key`. A ``:variant``
    id (``...:free``, ``...:thinking``) is a different product, so it matches
    only a request that named a variant. So are two different release dates,
    and two different owners. Returns None when nothing matches and also when
    two different models would: a guess here silently changes which model a
    conversation runs.
    """
    wanted = str(wanted or "").strip()
    ids = [str(item) for item in available if str(item or "").strip()]
    if not wanted:
        return None
    if wanted in ids:
        return wanted
    folded = [item for item in ids if item.casefold() == wanted.casefold()]
    if len(folded) == 1:
        return folded[0]

    base, _, variant = wanted.partition(":")
    key, date, owner = model_key(base), _release_date(base), _vendor(base)
    hits = []
    for item in ids:
        item_base, _, item_variant = item.partition(":")
        if (
            item_variant.casefold() == variant.casefold()
            and model_key(item_base) == key
            and not _clash(_release_date(item_base), date)
            and not _clash(_vendor(item_base), owner)
        ):
            hits.append(item)
    if len({_vendor(item) for item in hits}) > 1:
        return None
    # The same release beats one that merely does not say which it is.
    same_release = [item for item in hits if _release_date(item.partition(":")[0]) == date]
    hits = same_release or hits
    return hits[0] if len(hits) == 1 else None


def suggest_models(
    wanted: str, available: Sequence[str], *, related_only: bool = False
) -> list[str]:
    """Up to ``MODEL_SUGGESTIONS`` ids to offer when ``wanted`` has no match:
    closest names first, then its family, then whatever is listed.
    ``related_only`` stops at the closest names (a typo's correction)."""
    import difflib

    by_key: dict[str, str] = {}
    # A plain id speaks for its model ahead of any ``:variant`` of it.
    for item in sorted(available, key=lambda item: ":" in item):
        by_key.setdefault(model_key(item), item)
    picks = [
        by_key[key]
        for key in difflib.get_close_matches(model_key(wanted), list(by_key), n=5, cutoff=0.6)
    ]
    if related_only:
        return picks
    family = model_key(wanted).split("-", 1)[0]
    if family:
        picks += [item for key, item in by_key.items() if key.split("-", 1)[0] == family]
    picks += list(by_key.values())
    return list(dict.fromkeys(picks))[:MODEL_SUGGESTIONS]


_KEY_SHAPE = re.compile(
    r"^(?:sk-|cpx-|gsk_|xai-|AIza|nvapi-|pplx-|hf_|r8_|fw_)|[A-Za-z0-9]{32,}"
)
_FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z_-]{0,40}=")


def looks_like_api_key(text: str) -> bool:
    """Whether a token typed where a model id goes is really a pasted key.

    ``/provider switch groq gsk_...`` is an easy slip on a phone. A key has a
    vendor's prefix or one long unbroken run; no model id has either. What
    people wrap one in (``api_key=...``, quotes, the ``<>`` of a copied hint)
    is looked through.
    """
    bare = _FIELD_NAME.sub("", str(text or "").strip().strip("<>\"'`"))
    return bool(_KEY_SHAPE.search(bare.strip("<>\"'`")))


# ── Addresses ────────────────────────────────────────────────────────────────


class AddressCandidate(NamedTuple):
    """One value ``llm_base_url`` could take for the new provider. ``""`` means
    the provider's own address."""

    base_url: str
    is_proxy: bool


def address_candidates(
    provider: str, settings: Any, *, proxy_only: bool = False
) -> list[AddressCandidate]:
    """Addresses to try for a server-wide switch to ``provider``, best first.

    The configured address belongs to the provider it was set for, so it is
    reused only when ``provider`` is already the active one, or when it is a
    CLIProxy that also fronts ``provider``. Carrying it along for anyone else
    is the bug this module exists for.
    """
    from ..vendor.react_agent.cliproxy import looks_like_cliproxy_url

    current = str(getattr(settings, "llm_base_url", None) or "").strip().rstrip("/")
    proxy = proxy_address_for(provider, settings)
    found: list[AddressCandidate] = []
    same_provider = provider == normalize_llm_provider(getattr(settings, "llm_provider", None))
    if same_provider and current and not looks_like_cliproxy_url(current) and not proxy_only:
        found.append(AddressCandidate(current, False))
    if proxy:
        found.append(AddressCandidate(proxy, True))
    if not proxy_only:
        found.append(AddressCandidate("", False))
    return found


def pseudo_proxy_provider(model: str) -> str:
    """The provider ``cliproxy`` stands for, from the model in use."""
    key = model_key(model)
    if key.startswith(("gpt", "o1", "o3", "o4", "codex")):
        return "openai"
    if key.startswith("gemini"):
        return "google"
    return "anthropic"


def _proxy_family(provider: str, models: Iterable[str]) -> list[str]:
    """The ids among ``models`` that belong on ``provider``'s route at the proxy.

    The proxy lists EVERY login's models whichever provider asks, so "it is
    listed" does not mean "it is this provider's": a switch to OpenAI found the
    Claude model there and kept it, on the one route that skips the Claude
    login's treatment (``CLAUDE_VIA_OPENAI_ROUTE_WARNING``). The OpenAI wire is
    the proxy's common one, so everything that is neither Claude nor Gemini
    (GPT, Kimi, Grok...) is served there.
    """

    def home(model: str) -> str:
        key = model_key(model)
        if key.startswith("claude"):
            return "anthropic"
        return "google" if key.startswith("gemini") else "openai"

    return [model for model in models if home(model) == provider]


# ── The plan ─────────────────────────────────────────────────────────────────


class _ProspectiveHost:
    """The agent, seen with settings and one thread config it does not have yet.

    ``get_llm_config_for_thread`` reads both off its host, so this is what lets
    the real resolver answer "what would the next turn use" before anything is
    saved. Only ever used with ``ignore_active_fallback=True``, the resolver's
    pure-read path.
    """

    def __init__(self, host: Any, settings: Any, thread_config: Any | None) -> None:
        self._host = host
        self.settings = settings
        self.thread_config_manager = SimpleNamespace(
            get_config=lambda _thread_id: thread_config
        )

    def __getattr__(self, name: str) -> Any:
        return getattr(self._host, name)


def _thread_llm(thread_config: Any) -> Any | None:
    return getattr(thread_config, "llm_config", None) if thread_config is not None else None


def _with_thread_llm(thread_config: Any, thread_id: str, patch: Mapping[str, Any]) -> Any:
    from .thread_config import ThreadConfig, ThreadLLMConfig

    base = (
        thread_config.model_copy(deep=True)
        if thread_config is not None
        else ThreadConfig(thread_id=thread_id)
    )
    if base.llm_config is None:
        base.llm_config = ThreadLLMConfig()
    for key, value in patch.items():
        setattr(base.llm_config, key, value)
    return base


async def _resolve(
    host: Any, settings: Any, thread_config: Any | None, thread_id: str, user_id: str | None
) -> Any:
    from .agent_llm_config import get_llm_config_for_thread

    # Off the loop: the resolver may probe a local model server synchronously.
    return await asyncio.to_thread(
        get_llm_config_for_thread,
        # Structural through `__getattr__`, which a checker cannot see.
        cast("LLMConfigHost", _ProspectiveHost(host, settings, thread_config)),
        thread_id,
        user_id,
        ignore_active_fallback=True,
    )


def _effective_base_url(cfg: Any, settings: Any) -> str:
    """Where the route really goes; "" for a provider with no address of its
    own that nobody configured (Azure, say)."""
    from ..config.llm_providers import resolve_provider_base_url

    if cfg.base_url:
        return str(cfg.base_url)
    resolved = resolve_provider_base_url(
        cfg.provider, provider_route=cfg.provider_route, settings=settings
    )
    if not resolved and is_google_native_provider(cfg.provider):
        resolved = GOOGLE_NATIVE_BASE_URL
    return resolved or ""


# What each vendor's own keys start with. A key like this at the CLIProxy is a
# certain refusal, and a vendor's secret sent where it does not belong.
_VENDOR_KEY_PREFIX = {
    "anthropic": "sk-ant-",
    **{slot.vendor: slot.key_prefix for slot in VENDOR_KEY_SLOTS.values()},
}


def _key_problem(cfg: Any, address: str) -> str:
    """Why this route cannot authenticate, decided before anything is sent."""
    from ..vendor.react_agent.cliproxy import looks_like_cliproxy_url

    key = str(cfg.api_key or "")
    if gatekeeper_key_astray(cfg.provider, address, key):
        return "gatekeeper_key"
    at_proxy = bool(address) and looks_like_cliproxy_url(address)
    prefix = _VENDOR_KEY_PREFIX.get(cfg.provider)
    if at_proxy and prefix and key.startswith(prefix):
        return "vendor_key"
    if not key and (
        # A proxy on localhost is not a keyless local model server.
        at_proxy
        or (provider_requires_api_key(cfg.provider) and not base_url_allows_no_api_key(address))
    ):
        return "missing_api_key"
    return ""


# The two calls below go out with exactly the address and key the resolver
# chose. Both doors they use would otherwise fill in a missing one from the
# server's settings or the caller's own credential record, and a pair put
# together from two sources mails one party's key to the other: a non-admin
# could have a server key sent to an address of their choosing, one the turn
# itself refuses (found in review, 2026-12-17). Hence an explicit address, a
# key that is never empty, and no vault.
_NO_KEY = "not-needed"


async def _list_models(cfg: Any, settings: Any, address: str) -> list[str]:
    from ..api.routers.settings import _available_models
    from ..config.llm_providers import resolve_provider_base_url

    if cfg.provider_route == "anthropic_messages" and not cfg.base_url:
        # A gateway's Anthropic endpoint lists nothing; its usual one does.
        address = resolve_provider_base_url(cfg.provider, settings=settings) or address
    if not address:
        return []
    try:
        rows = await _available_models(
            provider=cfg.provider,
            base_url=address,
            api_key=cfg.api_key or _NO_KEY,
            vault=None,
            owner_user_id=None,
            settings=settings,
        )
    except Exception:  # noqa: BLE001 - no listing is an answer, not a failure.
        logger.info("route plan: model listing failed for %s", cfg.provider, exc_info=True)
        return []
    return [str(row.get("id") or "") for row in rows if row.get("id")]


async def _test_route(cfg: Any, settings: Any, address: str) -> dict[str, Any]:
    """One tiny real request on the resolved route, as a plain dict."""
    from ..api.routers.settings import _test_llm_provider_config
    from ..api.schemas.settings import LLMProviderTestRequest
    from ..config.llm_providers import provider_default_api_mode
    from .llm_provider_utils import cliproxy_failure_hint

    if not _testable(cfg):
        return {"ok": False, "error_type": "untestable"}
    if not address:
        spec = get_llm_provider_spec(cfg.provider)
        names = spec.base_url_env_vars if spec is not None else ()
        return {
            "ok": False,
            "message": f"{_label(cfg.provider)} has no address of its own; set one first"
            + (f" ({names[0]})" if names else ""),
            "status_code": None,
            "error_type": "no_address",
        }
    response = await _test_llm_provider_config(
        LLMProviderTestRequest(
            llm_provider=cfg.provider,
            llm_model=str(cfg.model),
            api_key=cfg.api_key or _NO_KEY,
            llm_base_url=address,
            provider_route=cfg.provider_route,
            # Unset means the provider's own default, as it does for a turn.
            openai_api_mode=cast(
                "OpenAIApiMode",
                cfg.openai_api_mode or provider_default_api_mode(cfg.provider),
            ),
        ),
        settings=settings,
    )
    result = {
        "ok": response.ok,
        "message": response.message,
        "status_code": response.status_code,
        "error_type": response.error_type,
    }
    if not response.ok:
        result["hint"] = cliproxy_failure_hint(
            address, response.message, status_code=response.status_code
        )
    return result


def _public_route(cfg: Any, address: str) -> dict[str, Any]:
    from ..vendor.react_agent.cliproxy import looks_like_cliproxy_url

    return {
        "provider": cfg.provider,
        "model": str(cfg.model or ""),
        "base_url": address,
        "via_cliproxy": bool(address) and looks_like_cliproxy_url(address),
    }


def _testable(cfg: Any) -> bool:
    """Whether the provider test speaks this route's wire at all (it does not
    for Ollama's own API, nor for Bedrock's signed one)."""
    return (
        cfg.provider == "anthropic"
        or is_google_native_provider(cfg.provider)
        or is_openai_compatible_provider(cfg.provider)
        or cfg.provider_route == "openai_compat"
    )


def _verdict(plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    if result["error_type"] == "untestable":
        return plan | {"status": "untestable", "tested": False}
    return plan | result | {"status": "ready" if result["ok"] else "failed", "tested": True}


def _pays_beside_the_proxy(provider: str, route: Mapping[str, Any], settings: Any) -> bool:
    """Whether a conversation lands on a vendor's paid API although this
    deployment also holds the CLIProxy's key and address for that provider. The
    resolver picks the direct key for a route with no address, so nothing but
    the address in the reply would tell."""
    from ..vendor.react_agent.cliproxy import looks_like_cliproxy_gatekeeper_key

    return (
        provider == "anthropic"
        and not route["via_cliproxy"]
        and looks_like_cliproxy_gatekeeper_key(
            str(getattr(settings, "anthropic_api_key", None) or "")
        )
        and proxy_address_for(provider, settings) is not None
    )


def _left_behind(manager: Any, available: Sequence[str]) -> dict[str, str]:
    """``{thread_id: model}`` for conversations naming a model of their own that
    the new default provider does not list under that name. They follow the
    default, so their next message would ask it for the old provider's id."""
    own = manager.list_model_only_overrides()
    return {name: model for name, model in own.items() if model not in available}


def _follow_the_provider(
    settings: Any, old_provider: str, address: str, available: Sequence[str]
) -> tuple[dict[str, Any], list[str]]:
    """Patches (and what to say about them) for the settings whose meaning
    would change with the server default."""
    from ..vendor.react_agent.cliproxy import looks_like_cliproxy_url
    from .agent_llm_config import _parse_llm_fallback_models

    patch: dict[str, Any] = {}
    notes: list[str] = []
    old_label = _label(old_provider)

    def unprefixed(ref: str) -> bool:
        return split_provider_model(ref, old_provider)[1] == ref and not is_model_role(ref)

    # An unprefixed fallback means "on whichever provider the conversation
    # runs", and conversations pinned to the old one are still there: no bare id
    # is right for both. Spelling the provider out keeps every entry meaning
    # what it meant, and needs no undoing on the way back.
    chain = _parse_llm_fallback_models(getattr(settings, "llm_fallback_models", None))
    bare = [ref for ref in chain if unprefixed(ref)]
    if bare:
        patch["llm_fallback_models"] = ",".join(
            f"{old_provider}:{ref}" if ref in bare else ref for ref in chain
        )
        notes.append(
            f"Fallback models stay on {old_label}: {', '.join(bare)}."
            " To change them: /fallback"
        )

    # The background model has one meaning server-wide, so it can move along.
    # One with an address of its own stays with the provider that address is for.
    background = str(getattr(settings, "llm_background_model", None) or "").strip()
    if background and unprefixed(background):
        own_address = getattr(settings, "llm_background_base_url", None)
        found = None if own_address else match_model(background, available)
        patch["llm_background_model"] = found or f"{old_provider}:{background}"
        if patch["llm_background_model"] == background:
            del patch["llm_background_model"]
        elif not found:
            notes.append(
                f"The background model stays on {old_label}: {background}."
                " To change it: /background"
            )

    # Leaving the proxy: its address was the default's, and is what every route
    # still holding the proxy's key needs (and the way back). Recorded where the
    # rest of the code looks once the default no longer names it.
    old_address = str(getattr(settings, "llm_base_url", None) or "").strip()
    if (
        looks_like_cliproxy_url(old_address)
        and not looks_like_cliproxy_url(address)
        and not getattr(settings, "cliproxy_management_url", None)
    ):
        patch["cliproxy_management_url"] = cliproxy_base_url_for_provider(
            "anthropic", old_address
        )
    return patch, notes


async def plan_llm_route(
    host: Any,
    settings: Any,
    *,
    provider: str | None = None,
    model: str | None = None,
    scope: str = "both",
    thread_id: str | None = None,
    user_id: str | None = None,
    force: bool = False,
    show_address: bool = True,
) -> dict[str, Any]:
    """:func:`_plan_route` under one deadline (see it for the contract).

    ``show_address`` False is for a caller who may not read the settings: the
    address is given only when it is the provider's public one.
    """
    if provider and get_llm_provider_spec(provider) is None and (
        str(provider).strip().casefold() != CLIPROXY_PSEUDO_PROVIDER
    ):
        # An unregistered name resolves to the generic key and OpenAI's host.
        return {
            "status": "failed",
            "route": {"provider": provider, "model": model or ""},
            "message": "No such provider.",
            "error_type": "unknown_provider",
        }
    try:
        async with asyncio.timeout(PLAN_DEADLINE_SECONDS):
            plan = await _plan_route(
                host,
                settings,
                provider=provider,
                model=model,
                scope=scope,
                thread_id=thread_id,
                user_id=user_id,
                force=force,
            )
        route = plan.get("route") or {}
        if not show_address and not is_vendor_address(
            route.get("provider"), route.get("base_url")
        ):
            route["base_url"] = ""
        return plan
    except TimeoutError:
        return {
            "status": "failed",
            "route": {"provider": provider or "", "model": model or ""},
            "message": f"No answer within {PLAN_DEADLINE_SECONDS:.0f} seconds.",
            "error_type": "timeout",
        }


async def _plan_route(
    host: Any,
    settings: Any,
    *,
    provider: str | None,
    model: str | None,
    scope: str,
    thread_id: str | None,
    user_id: str | None,
    force: bool,
) -> dict[str, Any]:
    """The route a conversation has, or would have after a provider switch.

    ``provider`` None checks the CURRENT route. Otherwise ``scope`` says what
    moves: ``global`` (the server default), ``thread`` (this conversation), or
    ``both``. Returns a JSON-safe dict whose ``status`` is:

    - ``ready``: the route answered (or ``force`` skipped asking); ``settings``
      and ``thread`` are the patches to write, either of which may be empty;
    - ``choose_model``: the new provider does not offer this model; ``models``
      is what to pick from, ``default_model`` the provider's usual one;
    - ``no_key`` / ``failed``: the route cannot authenticate (``problem``) or
      did not answer (``message``, maybe ``hint``).
    - ``untestable``: no check of ours speaks this provider's wire, so nothing
      was asked and only ``force`` makes it a switch;
    - ``no_proxy``: ``cliproxy`` was asked for and no proxy address is known.

    ``force`` skips the test and the missing-key refusal, never the gatekeeper
    one: that route is known to hand the proxy's key to a vendor. Where the
    provider lists nothing either, it needs the model named: the old
    provider's id would be a guess nothing checks.

    Writes nothing in every case.
    """
    from .agent_llm_config import configured_provider_model

    thread_id = thread_id or ""
    if scope == "both" and not thread_id:
        scope = "global"
    stored = host.thread_config_manager.get_config(thread_id) if thread_id else None

    if not provider:
        cfg = await _resolve(host, settings, stored, thread_id, user_id)
        address = _effective_base_url(cfg, settings)
        plan = {
            "route": _public_route(cfg, address),
            "settings": {},
            "thread": {},
            "testable": _testable(cfg),
        }
        problem = _key_problem(cfg, address)
        if problem:
            return plan | {"status": "no_key", "problem": problem}
        return _verdict(plan, await _test_route(cfg, settings, address))

    # Read, not resolved: resolving may ask a local model server about itself,
    # and the one being left may be the one that stopped answering.
    was_provider, was_model = configured_provider_model(_thread_llm(stored), settings)
    proxy_only = str(provider).strip().casefold() == CLIPROXY_PSEUDO_PROVIDER
    if proxy_only:
        provider = pseudo_proxy_provider(model or was_model)
    provider = normalize_llm_provider(provider)

    if scope == "thread":
        # The address is the resolver's own decision for a thread override.
        candidates = [AddressCandidate("", False)]
    else:
        candidates = address_candidates(provider, settings, proxy_only=proxy_only)
        if not candidates:
            return {"status": "no_proxy", "route": {"provider": provider}}

    plan: dict[str, Any] = {}
    refused_keys: set[str] = set()
    for candidate in candidates:
        attempt = await _plan_candidate(
            host,
            settings,
            stored,
            provider=provider,
            model=model,
            scope=scope,
            thread_id=thread_id,
            user_id=user_id,
            force=force,
            address=candidate.base_url,
            current_model=was_model,
            current_provider=was_provider,
            refused_keys=refused_keys,
            proxy_only=proxy_only,
        )
        if attempt is None:
            # The key another address already refused: it is that address's, and
            # no business of this one's.
            continue
        plan = attempt
        if not plan.pop("key_refused", False):
            break
    # Where the default and this conversation were, for the way back.
    plan["previous"] = {
        "provider": normalize_llm_provider(getattr(settings, "llm_provider", None)),
        "model": str(getattr(settings, "llm_model", None) or ""),
        "own_provider": was_provider,
        "own_model": was_model,
    }
    if plan["status"] in ("no_key", "failed") and scope != "thread":
        # A conversation beside the global route can still ride that route's
        # proxy login (`global_cliproxy_key_for`); the default cannot.
        plan["thread_rides_proxy"] = bool(
            global_cliproxy_key_for(
                provider,
                cliproxy_base_url_for_provider(provider, getattr(settings, "llm_base_url", None)),
                settings=settings,
            )
        )
    return plan


async def _plan_candidate(
    host: Any,
    settings: Any,
    stored: Any,
    *,
    provider: str,
    model: str | None,
    scope: str,
    thread_id: str,
    user_id: str | None,
    force: bool,
    address: str,
    current_model: str,
    current_provider: str,
    refused_keys: set[str],
    proxy_only: bool,
) -> dict[str, Any] | None:
    old_provider = normalize_llm_provider(getattr(settings, "llm_provider", None))
    old_address = str(getattr(settings, "llm_base_url", None) or "").strip()
    old_model = str(getattr(settings, "llm_model", None) or "").strip()
    thread_llm = _thread_llm(stored)
    thread_model = str(getattr(thread_llm, "model", None) or "").strip()

    # 1. The route, before any model is settled: enough for the key checks and
    # the listing, neither of which depends on the model.
    prospective = settings
    thread_patch: dict[str, Any] = {}
    if scope != "thread":
        prospective = settings.model_copy(
            update={"llm_provider": provider, "llm_base_url": address}
        )
    if scope != "global" and thread_id:
        pinned = {name: getattr(thread_llm, name, None) for name in THREAD_ROUTE_PINS}
        moves = normalize_llm_provider(pinned["provider"] or old_provider) != provider
        if scope == "both":
            # Follow the server default: no pin of its own survives.
            thread_patch = {name: None for name, value in pinned.items() if value is not None}
        elif moves:
            thread_patch = {name: None for name, value in pinned.items() if value is not None}
            thread_patch["provider"] = provider
        elif pinned["provider"] is None:
            thread_patch = {"provider": provider}

    subject_thread = thread_id if scope != "global" else ""

    async def resolve_now() -> Any:
        config = (
            _with_thread_llm(stored, thread_id, thread_patch)
            if subject_thread and (thread_patch or stored is not None)
            else None
        )
        return await _resolve(host, prospective, config, subject_thread, user_id)

    cfg = await resolve_now()
    where = _effective_base_url(cfg, prospective)
    if cfg.api_key and cfg.api_key in refused_keys:
        return None
    plan: dict[str, Any] = {
        "route": _public_route(cfg, where),
        "settings": {},
        "thread": {},
        "notes": [],
        "testable": _testable(cfg),
    }
    if proxy_only and not plan["route"]["via_cliproxy"]:
        # "cliproxy" means the subscription. A conversation's address is the
        # resolver's choice, and with a pay-per-token key stored that choice
        # can be the vendor: not what was asked for.
        return plan | {"status": "no_proxy"}
    problem = _key_problem(cfg, where)
    if problem and not (force and problem == "missing_api_key"):
        return plan | {"status": "no_key", "problem": problem, "key_refused": True}

    # 2. The models, each by the new provider's own id.
    offered = (
        []
        if problem
        else await _list_models(cfg, prospective, where)
    )
    available = (
        _proxy_family(provider, offered) if plan["route"]["via_cliproxy"] else offered
    )

    def translate(wanted: str) -> str | None:
        # Without a listing the test below is the judge of the id.
        return match_model(wanted, available) if offered else wanted

    runs = model or (thread_model or current_model if scope != "global" else old_model)
    chosen = translate(runs) if runs else None
    came_from = old_provider if scope == "global" else current_provider
    if (
        not model
        and not offered
        and provider != came_from
        and (force or not plan["testable"])
    ):
        # Neither a list nor a test would catch the old provider's id.
        chosen = None
    if chosen is None and model and force:
        chosen = model
    if chosen is None:
        spec = get_llm_provider_spec(provider)
        usual = str(spec.default_model or "") if spec is not None else ""
        return plan | {
            "status": "choose_model",
            "wanted": runs,
            # The registry's default for this provider, if it is still offered.
            "default_model": match_model(usual, available) or "",
            "models": suggest_models(runs, available),
            "model_count": len(available),
        }

    if scope == "thread":
        if model or thread_model or provider != old_provider:
            thread_patch["model"] = chosen
        if _pays_beside_the_proxy(provider, plan["route"], settings):
            plan["notes"].append(
                f"This uses {_label(provider)}'s own API and the pay-per-token"
                " key stored for it, not the CLIProxy. For the CLIProxy, move"
                f" the server default too: /provider switch {provider}"
            )
    else:
        default_model = chosen if model or not old_model else translate(old_model)
        if default_model is None:
            default_model = chosen
            plan["notes"].append(
                f"{old_model} is not offered there, so the server default is {chosen} too."
            )
        patch: dict[str, Any] = {}
        if getattr(settings, "llm_provider", None) != provider:
            patch["llm_provider"] = provider
        if default_model != old_model:
            patch["llm_model"] = default_model
        if address != old_address.rstrip("/"):
            patch["llm_base_url"] = address
        if provider != old_provider:
            followers, said = _follow_the_provider(
                settings, old_provider, address, available
            )
            patch.update(followers)
            plan["notes"] += said
            behind = await asyncio.to_thread(
                _left_behind, host.thread_config_manager, available
            )
            here = behind.pop(thread_id, "")
            if here and scope == "global":
                plan["notes"].append(
                    f"This conversation has a model of its own ({here}) that"
                    f" {_label(provider)} does not list under that name."
                    f" Move it too: /provider switch {provider} thread"
                )
            if behind:
                one = len(behind) == 1
                plan["notes"].append(
                    f"{len(behind)} other conversation{'' if one else 's'}"
                    f" {'has' if one else 'have'} a model of"
                    f" {'its' if one else 'their'} own that {_label(provider)}"
                    " does not list under that name. Type"
                    f" /provider switch {provider} thread in"
                    f" {'it' if one else 'each'} to move it."
                )
        prospective = prospective.model_copy(update=patch)
        plan["settings"] = patch
        if scope == "both" and thread_model:
            thread_patch["model"] = chosen

    if scope != "global":
        # Only what actually changes: an unchanged field is not a write.
        plan["thread"] = {
            name: value
            for name, value in thread_patch.items()
            if getattr(thread_llm, name, None) != value
        }

    # 3. Ask the route to answer, with the model that will really run on it.
    cfg = await resolve_now()
    where = _effective_base_url(cfg, prospective)
    plan["route"] = _public_route(cfg, where)
    if scope != "thread" and old_address and address != old_address.rstrip("/"):
        after = settings.model_copy(update=plan["settings"])
        restorable = [item.base_url for item in address_candidates(old_provider, after)]
        if old_address.rstrip("/") not in restorable:
            plan["previous_base_url"] = old_address
    if force:
        return plan | {"status": "ready", "tested": False}
    result = _verdict(plan, await _test_route(cfg, prospective, where))
    if result.get("status_code") in (401, 403) and not offered:
        # An address that listed its models took the key: what it passes on
        # then is the login BEHIND it (a lapsed subscription), and the next
        # address would turn that into a bill.
        refused_keys.add(str(cfg.api_key or ""))
        result["key_refused"] = True
    return result


def _label(provider: str) -> str:
    spec = get_llm_provider_spec(provider)
    return spec.label if spec is not None else provider
