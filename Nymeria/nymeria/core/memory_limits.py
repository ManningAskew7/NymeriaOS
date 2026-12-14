"""Character-budget helpers for persisted Nymeria memories."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


# Three budgets, one per store, each its own setting (they shared one
# MEMORY_CHAR_LIMIT until 2026-12-14). Global memory is reloaded into every
# thread, so it is the tightest; a notepad is seen by one thread, so it is the
# roomiest; team memory sits between.
DEFAULT_GLOBAL_MEMORY_CHAR_LIMIT = 22_000
DEFAULT_THREAD_MEMORY_CHAR_LIMIT = 42_000
DEFAULT_TEAM_MEMORY_CHAR_LIMIT = 32_000
MAX_MEMORY_CHAR_LIMIT = 2_000_000
# The character budgets are the size control; the entry cap is only a guard
# against a flood of tiny keys. 1000 keeps it clear of the default budgets
# (it binds first only when rows average under 22 characters); whether it
# should exist at all is backlog #709.
DEFAULT_MEMORY_MAX_ENTRIES = 1000
MAX_MEMORY_MAX_ENTRIES = 10_000
DEFAULT_MEMORY_VALUE_MAX_CHARS = 1000
MAX_MEMORY_VALUE_MAX_CHARS = 100_000


def _positive_int(value: Any, default: int, ceiling: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return default
    if normalized < 1:
        return default
    return min(normalized, ceiling)


def _limit_setting(settings: Any | None, name: str, default: int, ceiling: int) -> int:
    """Read one limit from Settings, a settings dict, or the live settings.

    A missing, unparsable or non-positive value is the default; anything above
    the ceiling is the ceiling.
    """
    if settings is None:
        from ..config import get_settings

        settings = get_settings()
    if isinstance(settings, Mapping):
        raw = settings.get(name, default)
    else:
        raw = getattr(settings, name, default)
    return _positive_int(raw, default, ceiling)


def get_memory_max_entries(settings: Any | None = None) -> int:
    """Resolve the global key-value memory entry cap."""
    return _limit_setting(
        settings, "memory_max_entries", DEFAULT_MEMORY_MAX_ENTRIES, MAX_MEMORY_MAX_ENTRIES
    )


def get_memory_value_max_chars(settings: Any | None = None) -> int:
    """Resolve the per-memory-value character cap."""
    return _limit_setting(
        settings,
        "memory_value_max_chars",
        DEFAULT_MEMORY_VALUE_MAX_CHARS,
        MAX_MEMORY_VALUE_MAX_CHARS,
    )


def memory_entries_full_error(limit: int) -> str:
    """Return the agent-facing error for the entry-count cap."""
    return (
        f"[Error]: Memory limit reached ({limit} memories). "
        "Delete or consolidate some first."
    )


def get_global_memory_char_limit(settings: Any | None = None) -> int:
    """Resolve the character budget for a user's global (profile) memory."""
    return _limit_setting(
        settings,
        "global_memory_char_limit",
        DEFAULT_GLOBAL_MEMORY_CHAR_LIMIT,
        MAX_MEMORY_CHAR_LIMIT,
    )


def get_team_memory_char_limit(settings: Any | None = None) -> int:
    """Resolve the character budget for shared team memory, applied per team."""
    return _limit_setting(
        settings,
        "team_memory_char_limit",
        DEFAULT_TEAM_MEMORY_CHAR_LIMIT,
        MAX_MEMORY_CHAR_LIMIT,
    )


def get_thread_memory_char_limit(settings: Any | None = None) -> int:
    """Resolve the default notepad budget a thread without an override uses."""
    return _limit_setting(
        settings,
        "thread_memory_char_limit",
        DEFAULT_THREAD_MEMORY_CHAR_LIMIT,
        MAX_MEMORY_CHAR_LIMIT,
    )


def get_effective_thread_memory_char_limit(
    thread_id: str,
    *,
    settings: Any | None = None,
    thread_config_manager: Any | None = None,
) -> int:
    """Resolve one thread's notepad limit: its override, else the thread default."""
    default_limit = get_thread_memory_char_limit(settings)
    manager = thread_config_manager
    if manager is None:
        try:
            from .agent import get_current_agent

            agent = get_current_agent()
            manager = getattr(agent, "thread_config_manager", None) if agent else None
        except Exception:  # noqa: BLE001
            manager = None

    if manager is None or not thread_id:
        return default_limit

    try:
        tc = manager.get_config(thread_id)
    except Exception:  # noqa: BLE001
        return default_limit
    override = getattr(tc, "memory_char_limit", None) if tc else None
    if override is None:
        return default_limit
    return _positive_int(override, default_limit, MAX_MEMORY_CHAR_LIMIT)


def profile_memory_text_from_records(records: Iterable[Any]) -> str:
    """Render stored profile memory rows into the counted text shape."""
    lines: list[str] = []
    for record in records:
        if isinstance(record, Mapping):
            key = record.get("key", "")
            value = record.get("value", "")
        else:
            key = getattr(record, "key", "")
            value = getattr(record, "value", "")
        if key:
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


def profile_memory_char_count(profile: Any) -> int:
    """Count persisted global memory characters, excluding personality prefs."""
    return len(profile_memory_text_from_records(getattr(profile, "memories", [])))


def proposed_profile_memory_char_count(
    profile: Any,
    key: str,
    value: str,
    *,
    max_value_chars: int | None = None,
) -> int:
    """Count global memory characters after upserting ``key`` to ``value``."""
    records: list[dict[str, str]] = []
    replaced = False
    if max_value_chars is None:
        max_value_chars = int(getattr(profile, "MAX_VALUE_LENGTH", 1000))
    stored_value = value[:max_value_chars]

    for mem in getattr(profile, "memories", []):
        mem_key = getattr(mem, "key", "")
        mem_value = getattr(mem, "value", "")
        if mem_key == key:
            records.append({"key": key, "value": stored_value})
            replaced = True
        else:
            records.append({"key": mem_key, "value": mem_value})
    if not replaced:
        records.append({"key": key, "value": stored_value})
    return len(profile_memory_text_from_records(records))


def memory_full_error(label: str, limit: int, proposed_chars: int) -> str:
    """Return the agent-facing memory-full error."""
    return (
        f"[Error]: {label} is full: character limit {limit} exceeded "
        f"(would be {proposed_chars}). Consolidate or remove older memories "
        "to make room. If you are mid-task, schedule a TODO if needed, "
        "then continue the current task."
    )


def validate_profile_memory_write(
    profile: Any,
    *,
    key: str,
    value: str,
    limit: int,
    max_entries: int | None = None,
    max_value_chars: int | None = None,
) -> str | None:
    """Return an error if a global memory upsert would exceed any cap.

    Checks the aggregate character budget and, when ``max_entries`` is given,
    the entry-count cap (only for new keys; upserts of existing keys pass).
    """
    if max_entries is not None and profile.get_memory(key) is None:
        if len(getattr(profile, "memories", [])) >= max_entries:
            return memory_entries_full_error(max_entries)
    current_chars = profile_memory_char_count(profile)
    proposed_chars = proposed_profile_memory_char_count(
        profile, key, value, max_value_chars=max_value_chars
    )
    if proposed_chars > limit and proposed_chars > current_chars:
        return memory_full_error("Global memory", limit, proposed_chars)
    return None


def validate_team_memory_write(
    team: Any,
    *,
    key: str,
    value: str,
    limit: int,
    max_entries: int | None = None,
    max_value_chars: int | None = None,
) -> str | None:
    """Return an error if a team memory upsert would exceed any cap.

    Team memory has its own aggregate char budget (``team_memory_char_limit``)
    and shares the entry-count and per-value caps with global memory, all
    applied PER TEAM (backlog #100 phase 3): entry-count cap for new keys,
    per-value char cap, and the aggregate budget over the team's entries. ``team`` is a
    ``core.team_manager.Team`` (duck-typed: ``get_memory`` + ``memories``,
    the same surface ``UserProfile`` exposes, so the counting helpers above
    are shared).
    """
    if max_entries is not None and team.get_memory(key) is None:
        if len(getattr(team, "memories", [])) >= max_entries:
            return memory_entries_full_error(max_entries)
    current_chars = profile_memory_char_count(team)
    proposed_chars = proposed_profile_memory_char_count(
        team, key, value, max_value_chars=max_value_chars
    )
    if proposed_chars > limit and proposed_chars > current_chars:
        return memory_full_error("Team memory", limit, proposed_chars)
    return None


def validate_text_memory_write(
    *,
    label: str,
    current_text: str,
    proposed_text: str,
    limit: int,
) -> str | None:
    """Return an error if text memory would grow beyond the limit."""
    current_chars = len(current_text)
    proposed_chars = len(proposed_text)
    if proposed_chars > limit and proposed_chars > current_chars:
        return memory_full_error(label, limit, proposed_chars)
    return None
