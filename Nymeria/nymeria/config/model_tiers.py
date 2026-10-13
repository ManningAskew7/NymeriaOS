"""Model roles: ``main`` and ``background`` (the fallback chain is separate).

A role is a name that stands for a configured model wherever a model string is
accepted (``spawn_thread``, ``nym.llm``, ``nym.thread``, kit thread templates):

- ``main``: the global primary model (``LLM_PROVIDER`` + ``LLM_MODEL``).
- ``background``: the OPTIONAL user-chosen model for utility work (extraction,
  attachment reading, thread titles, workflow LLM steps) and cheap sub-agents
  (``LLM_BACKGROUND_MODEL``, plus the optional ``LLM_BACKGROUND_BASE_URL``).
  Global only. When it is unset nothing picks a model on the user's behalf:
  resolving it raises :class:`BackgroundModelNotConfigured`, whose message tells
  the user how to set one, and every consumer either errors with that message or
  falls back to a non-LLM path. The platform never depends on it.

Legacy spellings are still accepted so stored kits, workflows and agent habits
keep working: ``default`` and ``smart`` mean ``main``; ``fast`` means
``background``. All spellings are reserved: none can be stored as a model id.

A role ref uses the fallback chain's model syntax: a bare ``model`` inherits the
GLOBAL provider, ``provider:model`` targets another provider with its own
credentials. Both roles resolve against global settings only; a calling
thread's provider override never changes what a role means.

Resolution is eager: callers write the resolved provider + model (+ base URL)
onto a thread's LLM config or a one-shot ``LLMConfig``, so the runtime choke
point keeps seeing literal model ids.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple, Optional

from .llm_providers import ALL_LLM_PROVIDERS, normalize_llm_provider

MAIN = "main"
BACKGROUND = "background"

# Every accepted spelling, mapped to its canonical role.
_ROLE_SPELLINGS: dict[str, str] = {
    MAIN: MAIN,
    "default": MAIN,
    "smart": MAIN,
    BACKGROUND: BACKGROUND,
    "fast": BACKGROUND,
}

# Reserved names: a value matching one of these is never a literal model id
# (used to reject e.g. `/background set main`).
ROLE_NAMES = frozenset(_ROLE_SPELLINGS)

# Known provider prefixes for splitting ``provider:model`` refs. Mirrors
# ``_FALLBACK_PROVIDER_PREFIXES`` in core/agent_llm_config.py.
_PROVIDER_PREFIXES = {"custom", *ALL_LLM_PROVIDERS.keys()}

# How a user sets the background model, for every unset message.
BACKGROUND_SET_HOW = (
    "`/background set <model>` (or the Background model field in Settings, or "
    "LLM_BACKGROUND_MODEL)"
)


class BackgroundModelNotConfigured(ValueError):
    """Raised when the background role is requested but no model is set."""

    def __init__(self, message: Optional[str] = None) -> None:
        super().__init__(message or f"No background model is set. Set one with {BACKGROUND_SET_HOW}.")


class RoleRef(NamedTuple):
    """A resolved role: the concrete route a caller writes onto a config.

    ``base_url`` is set only for ``background`` with ``LLM_BACKGROUND_BASE_URL``
    configured; ``None`` means "the provider's normal endpoint" (the global
    ``LLM_BASE_URL`` for the global provider, the derived CLIProxy path or the
    provider default otherwise).
    """

    provider: str
    model: str
    base_url: Optional[str] = None


def split_provider_model(value: str, default_provider: str) -> tuple[str, str]:
    """Split a ``provider:model`` ref, preserving model IDs that contain colons.

    Only a recognized provider prefix is treated as a provider; anything else
    (e.g. a model ID with a colon) is returned whole against ``default_provider``.
    """
    prefix, separator, remainder = str(value or "").partition(":")
    provider = normalize_llm_provider(prefix.strip().casefold())
    if separator and provider in _PROVIDER_PREFIXES and remainder.strip():
        return provider, remainder.strip()
    return (
        normalize_llm_provider(str(default_provider or "").strip()),
        str(value or "").strip(),
    )


def canonical_role(value: Any) -> Optional[str]:
    """The canonical role (``main``/``background``) a spelling names, else None."""
    return _ROLE_SPELLINGS.get(str(value or "").strip().casefold())


def is_model_role(value: Any) -> bool:
    """True when ``value`` is a role name or a legacy spelling of one."""
    return canonical_role(value) is not None


def _setting(settings: Any, key: str) -> Any:
    """Read a settings value from either a Mapping or an attribute object."""
    if isinstance(settings, Mapping):
        return settings.get(key)
    return getattr(settings, key, None)


def _background_value(settings: Any) -> str:
    return str(_setting(settings, "llm_background_model") or "").strip()


def background_configured(settings: Any) -> bool:
    """True when a usable background model is set (the role can be resolved).

    A role name stored as the background model (``main``, ``background``,
    a legacy spelling) is not a model id, so it counts as unset: every
    background feature then says how to fix it instead of calling a model
    literally named ``main``.
    """
    value = _background_value(settings)
    return bool(value) and not is_model_role(value)


def resolve_role(role: Any, settings: Any) -> Optional[RoleRef]:
    """Resolve a role name to a concrete :class:`RoleRef`.

    Returns ``None`` when ``role`` is not a role name (callers treat the value
    as a literal model ref). Raises :class:`BackgroundModelNotConfigured` when
    the background role is requested and no background model is set.
    """
    canonical = canonical_role(role)
    if canonical is None:
        return None

    global_provider = normalize_llm_provider(str(_setting(settings, "llm_provider") or ""))
    if canonical == MAIN:
        return RoleRef(global_provider, str(_setting(settings, "llm_model") or "").strip())

    raw = _background_value(settings)
    if not raw:
        raise BackgroundModelNotConfigured()
    if is_model_role(raw):
        raise BackgroundModelNotConfigured(
            f"The background model is set to {raw!r}, which is a role name, not a model id. "
            f"Set a model with {BACKGROUND_SET_HOW}."
        )
    provider, model = split_provider_model(raw, global_provider)
    base_url = str(_setting(settings, "llm_background_base_url") or "").strip() or None
    return RoleRef(provider, model, base_url)
