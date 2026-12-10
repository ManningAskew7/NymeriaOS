"""Spawn and optionally delete conversation threads with per-thread config.

Lets the agent create a new thread that appears in the desktop sidebar with
its own appended instructions, tool selection, and optional LLM overrides.
Spawned threads are callable (invocable as tools) by default, so the parent
can re-invoke them later. Supports two actions:

  action="create" (default): Create a new thread. Optionally dispatches a
      prompt as a REQUEST (core/thread_requests): the child answers through
      reply_to_thread and the reply reaches the parent as a prompt, or
      inline when wait_seconds is set.
  action="delete": Remove a previously-spawned thread (metadata, config,
      checkpoints, notepad, and callable-tool registration). Only the thread
      that originally spawned it can delete it.

The tool exposes three ergonomic knobs over the raw thread config:
  * tool_queries: free-text intents resolved via the semantic tool search
    index (e.g. ["research"] selects web/RAG/wiki tools).
  * ttl_hours: single optional TTL (None = permanent, int = temporary with
    that many idle hours before the ticker sweeps it).
  * include_core_tools: when False, the child skips SEED_TOOLS and gets only
    the explicitly resolved/selected set.

It only exposes the *append* path for system prompts
(ThreadConfig.instructions); it cannot replace soul.md.
"""

import contextvars
from contextlib import contextmanager
import logging
import os
import threading
import time
import uuid
from typing import Annotated, Any, Dict, List, Optional, Set, Tuple

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from ..core.failure_text import summarize_failure
from .utils import get_thread_id_or_none, get_user_id

logger = logging.getLogger(__name__)

DEFAULT_MAX_SPAWN_DEPTH = 3
DEFAULT_MAX_SPAWNS_PER_HOUR = 10
RATE_WINDOW_SECONDS = 3600

VALID_MODES = ("fresh", "branched")
VALID_LIFETIMES = ("permanent", "temporary")
DEFAULT_IDLE_TIMEOUT_HOURS = 24
PLATFORM_META_LIFETIME = "lifetime"
PLATFORM_META_IDLE_TIMEOUT = "idle_timeout_hours"
PLATFORM_META_LAST_ACTIVE = "last_active_at"

# Process-local rate limiter: parent_thread_id -> list of spawn timestamps.
# Intentionally not persisted — process restart breaks any active spawn loop,
# and the depth limit (DEFAULT_MAX_SPAWN_DEPTH) is the hard guard against
# recursive chains. For single-process deployments this is sufficient; if
# horizontal scaling is ever added, move counters to Redis or the accounts DB.
# Reload-survivable (#277): a tools-package reload must not hand every
# spawn loop a fresh rate-limit window. Same idiom as tools/registry.py.
_spawn_rate_lock = globals().get("_spawn_rate_lock") or threading.Lock()
_spawn_counts: Dict[str, List[float]] = globals().get("_spawn_counts", {})


def _slug_from_title(title: str, max_len: int = 24) -> str:
    """Safe slug (hyphenated) for thread IDs."""
    safe = "".join(c if c.isalnum() else "-" for c in title.lower())
    safe = "-".join(filter(None, safe.split("-")))
    safe = safe[:max_len].rstrip("-")
    return safe or "thread"


def _callable_name_from_title(title: str) -> str:
    """Unique callable_name (snake_case + random suffix).

    Prefixed with 'spawned_' so auto-generated names don't collide with
    user-created callable threads or core tool names.
    """
    safe = "".join(c.lower() if c.isalnum() else "_" for c in title)
    safe = "_".join(filter(None, safe.split("_")))
    safe = safe[:24].strip("_") or "thread"
    return f"spawned_{safe}_{uuid.uuid4().hex[:8]}"


def _check_rate_limit(parent_thread_id: str) -> Optional[str]:
    """Return an error message if rate-limited, else None."""
    max_per_hour = int(
        os.environ.get("NYMERIA_MAX_SPAWNS_PER_HOUR", DEFAULT_MAX_SPAWNS_PER_HOUR)
    )
    now = time.time()
    with _spawn_rate_lock:
        timestamps = _spawn_counts.get(parent_thread_id, [])
        timestamps = [t for t in timestamps if now - t < RATE_WINDOW_SECONDS]
        if len(timestamps) >= max_per_hour:
            oldest = min(timestamps)
            wait = int(RATE_WINDOW_SECONDS - (now - oldest))
            return (
                f"[Error]: Spawn rate limit reached ({max_per_hour} per hour). "
                f"Wait ~{wait}s before spawning again."
            )
        timestamps.append(now)
        _spawn_counts[parent_thread_id] = timestamps
    return None


def _get_parent_spawn_depth(
    parent_thread_id: Optional[str], agent, user_id: str = "default"
) -> int:
    """Read parent's spawn_depth from thread metadata. Returns 0 if not set.

    Reads under the caller's ``user_id`` partition because spawn_thread saves
    metadata under the actual user_id (not always "default") since the
    multi-user refactor. A hardcoded "default" lookup here weakened the
    max-depth guard for non-default users.
    """
    if not parent_thread_id or not agent:
        return 0
    try:
        meta = agent.thread_metadata_manager.get_thread(user_id, parent_thread_id)
        if meta and meta.platform_meta:
            return int(meta.platform_meta.get("spawn_depth", "0"))
    except Exception:
        logger.warning("Failed to read parent spawn depth", exc_info=True)
    return 0


def _delete_checkpoints(thread_id: str) -> None:
    """Delete all checkpoint rows for a thread (SQLite or Postgres)."""
    from ..config.settings import get_settings
    from ..core.checkpoint_cleanup import delete_thread_checkpoints

    settings = get_settings()
    try:
        delete_thread_checkpoints(settings, thread_id)
    except Exception as e:
        logger.warning(f"spawn_thread: checkpoint delete failed for {thread_id}: {e}")


def _delete_spawned(
    agent,
    target_thread_id: str,
    user_id: str,
    caller_thread_id: Optional[str],
) -> str:
    """Delete a spawned thread (config, metadata, checkpoints, notepad)."""
    from ..core.event_bus import publish_sync_event

    if not target_thread_id or not target_thread_id.startswith("spawned-"):
        return (
            f"[Error]: Can only delete spawned threads (id must start with "
            f"'spawned-'). Got: {target_thread_id!r}"
        )

    target_meta = agent.thread_metadata_manager.get_thread(user_id, target_thread_id)
    target_config = agent.thread_config_manager.get_config(target_thread_id)
    if target_meta is None and target_config is None:
        return f"[Error]: Spawned thread not found: {target_thread_id}"

    spawn_parent = None
    if target_meta and target_meta.platform_meta:
        spawn_parent = target_meta.platform_meta.get("spawn_parent")

    # Only the spawning parent may delete. If metadata has no recorded parent
    # (old spawn), allow deletion from any thread as a fallback.
    if caller_thread_id and spawn_parent and spawn_parent != caller_thread_id:
        return (
            f"[Error]: Only the parent that spawned this thread can delete it. "
            f"Caller is {caller_thread_id!r}; spawn_parent is {spawn_parent!r}."
        )

    was_callable = bool(target_config and target_config.callable)

    try:
        agent.thread_metadata_manager.delete_thread(user_id, target_thread_id)
    except Exception as e:
        logger.warning(
            f"spawn_thread: metadata delete failed for {target_thread_id}: {e}"
        )

    _delete_checkpoints(target_thread_id)

    try:
        agent.thread_config_manager.delete_config(target_thread_id)
    except Exception as e:
        logger.warning(
            f"spawn_thread: config delete failed for {target_thread_id}: {e}"
        )

    try:
        agent.invalidate_thread_config_cache(target_thread_id)
    except Exception as e:
        logger.warning(
            f"spawn_thread: cache invalidate failed for {target_thread_id}: {e}"
        )

    if was_callable:
        try:
            agent.sync_agent_tools()
        except Exception as e:
            logger.warning(f"spawn_thread: sync_agent_tools failed after delete: {e}")

    try:
        from .thread_notes import delete_notepad

        delete_notepad(target_thread_id)
    except Exception as e:
        logger.warning(
            f"spawn_thread: notepad delete failed for {target_thread_id}: {e}"
        )

    try:
        publish_sync_event(
            event_type="thread_deleted",
            thread_id=target_thread_id,
            user_id=user_id,
            data={},
        )
    except Exception as e:
        logger.warning(f"spawn_thread: thread_deleted publish failed: {e}")

    logger.info(
        f"Deleted spawned thread {target_thread_id} (was_callable={was_callable})"
    )
    return f"[Deleted]: thread_id={target_thread_id}"


def refresh_thread_activity(agent, user_id: str, thread_id: str) -> None:
    """Reset the idle-timeout clock for a temporary-lifetime spawned thread.

    Called when the thread is invoked or runs a turn. No-op if the thread
    is not flagged as temporary, so callers don't need to check first.
    """
    try:
        meta = agent.thread_metadata_manager.get_thread(user_id, thread_id)
    except Exception:
        return
    if meta is None or not meta.platform_meta:
        return
    if meta.platform_meta.get(PLATFORM_META_LIFETIME) != "temporary":
        return

    from ..core.time_utils import utc_now as _utc_now

    updated = dict(meta.platform_meta)
    updated[PLATFORM_META_LAST_ACTIVE] = _utc_now().isoformat()
    try:
        agent.thread_metadata_manager.upsert_thread(
            user_id, thread_id, platform_meta=updated
        )
    except Exception:
        logger.debug(
            f"refresh_thread_activity: upsert failed for {thread_id}",
            exc_info=True,
        )


def _delete_temporary_thread(agent, target_thread_id: str, user_id: str) -> bool:
    """Delete any temporary-lifetime thread, including spawned and dream threads."""
    from ..config.settings import get_settings
    from ..core.event_bus import publish_sync_event
    from ..core.thread_deletion import ThreadDeletionBusy, cascade_delete_thread

    try:
        cascade_delete_thread(
            agent,
            get_settings(),
            user_id,
            target_thread_id,
            lock_timeout_seconds=1.0,
        )
    except ThreadDeletionBusy:
        logger.info(
            "Temporary thread %s is busy; idle cleanup will retry later",
            target_thread_id,
        )
        return False
    except Exception:
        logger.warning(
            "Temporary thread cleanup failed for %s",
            target_thread_id,
            exc_info=True,
        )
        return False

    try:
        publish_sync_event(
            event_type="thread_deleted",
            thread_id=target_thread_id,
            user_id=user_id,
            data={},
        )
    except Exception as e:
        logger.warning("temporary thread_deleted publish failed: %s", e)

    logger.info("Deleted temporary thread %s", target_thread_id)
    return True


def sweep_idle_spawned_threads(agent) -> int:
    """Delete temporary-lifetime threads whose idle window has elapsed.

    Iterates every user's thread metadata store, identifies threads flagged
    ``lifetime=temporary`` whose ``last_active_at`` is older than their
    ``idle_timeout_hours``, and deletes them via the standard cascade cleanup
    path (config, metadata, checkpoints, notepad, callable registration).

    Returns the number of threads deleted. Intended to be called periodically
    from the Ticker's housekeeping executor.
    """
    from datetime import datetime, timezone

    from ..core.time_utils import utc_now as _utc_now

    deleted = 0
    try:
        metadata_dir = agent.thread_metadata_manager.metadata_dir
    except AttributeError:
        return 0
    if not metadata_dir.exists():
        return 0

    now = _utc_now()
    for path in sorted(metadata_dir.glob("*.json")):
        user_id = path.stem
        if not user_id:
            continue
        try:
            store = agent.thread_metadata_manager.get_store(user_id)
        except Exception:
            logger.debug(
                f"sweep_idle_spawned_threads: failed to load store for {user_id}",
                exc_info=True,
            )
            continue

        for thread_id, meta in list(store.threads.items()):
            if not meta.platform_meta:
                continue
            if meta.platform_meta.get(PLATFORM_META_LIFETIME) != "temporary":
                continue
            try:
                idle_hours = int(
                    meta.platform_meta.get(PLATFORM_META_IDLE_TIMEOUT, "0")
                )
            except (TypeError, ValueError):
                continue
            if idle_hours < 1:
                continue

            last_active_str = meta.platform_meta.get(PLATFORM_META_LAST_ACTIVE)
            if last_active_str:
                try:
                    last_active = datetime.fromisoformat(last_active_str)
                except (TypeError, ValueError):
                    continue
                if last_active.tzinfo is None:
                    last_active = last_active.replace(tzinfo=timezone.utc)
            else:
                last_active = meta.created_at
                if last_active.tzinfo is None:
                    last_active = last_active.replace(tzinfo=timezone.utc)

            elapsed_hours = (now - last_active).total_seconds() / 3600.0
            if elapsed_hours < idle_hours:
                continue

            if _delete_temporary_thread(agent, thread_id, user_id):
                deleted += 1

    return deleted


def _resolve_semantic_tools(
    queries: List[str],
    top_k: int,
    *,
    agent,
    user_id: str,
    user_role: str,
    parent_thread_id: Optional[str],
) -> Tuple[Set[str], List[dict]]:
    """Resolve free-text intents to optional tool names via the search index.

    Returns (set_of_optional_tool_names, sorted_resolution_records). Each
    record is {"name": str, "score": float, "query": str}, deduped by name
    keeping the highest score across queries. Core tools (in SEED_TOOLS) are
    excluded since they're inherited by default; unknown names and names not
    accepted as optional/registry tools are skipped. Admin/dev-only tools are
    filtered by the search index when user_role is passed.
    """
    from . import SEED_TOOLS, CATALOG_TOOLS
    from ..core.tool_search_index import search_tools

    core_names = {t.name for t in SEED_TOOLS}
    best: Dict[str, dict] = {}
    for raw_query in queries:
        query = (raw_query or "").strip()
        if not query:
            continue
        try:
            response = search_tools(
                query,
                user_id=user_id or "default",
                user_role=user_role or "user",
                agent=agent,
                thread_id=parent_thread_id,
                top_k=max(1, int(top_k)),
                include_status=False,
            )
        except Exception:
            logger.warning(
                "spawn_thread: semantic search failed for query %r",
                query,
                exc_info=True,
            )
            continue

        for result in getattr(response, "results", []) or []:
            name = getattr(result, "name", None)
            if not name or name in core_names:
                continue
            is_optional = name in CATALOG_TOOLS
            is_registry = bool(
                getattr(agent, "tool_registry", None)
                and agent.tool_registry.get_tool(name)
            )
            if not (is_optional or is_registry):
                continue
            score = float(getattr(result, "score", 0.0) or 0.0)
            current = best.get(name)
            if current is None or score > current["score"]:
                best[name] = {"name": name, "score": score, "query": query}

    records = sorted(best.values(), key=lambda r: r["score"], reverse=True)
    return set(best.keys()), records


def _reconcile_lifetime(
    ttl_hours: Optional[int],
    lifetime: Optional[str],
    idle_timeout_hours: Optional[int],
) -> Tuple[Optional[int], List[str], Optional[str]]:
    """Resolve the ttl_hours / legacy lifetime+idle_timeout_hours knobs.

    Returns ``(ttl_hours_resolved, warnings, error)``. ``ttl_hours_resolved`` is
    None for a permanent thread. On a validation failure ``error`` is the
    agent-facing ``"[Error]: ..."`` string and the caller returns it immediately
    (the other fields are then unused).
    """
    pre_warnings: List[str] = []
    if lifetime is not None:
        lifetime_norm = (lifetime or "permanent").strip().lower()
        if lifetime_norm not in VALID_LIFETIMES:
            return None, pre_warnings, (
                f"[Error]: Unknown lifetime '{lifetime}'. Use "
                f"{' or '.join(repr(value) for value in VALID_LIFETIMES)}."
            )
        if ttl_hours is not None:
            pre_warnings.append(
                "legacy lifetime/idle_timeout_hours ignored because ttl_hours is set"
            )
        elif lifetime_norm == "temporary":
            ttl_hours = (
                DEFAULT_IDLE_TIMEOUT_HOURS
                if idle_timeout_hours is None
                else idle_timeout_hours
            )
        elif idle_timeout_hours is not None:
            pre_warnings.append(
                "idle_timeout_hours ignored when lifetime='permanent'; use ttl_hours for temporary cleanup"
            )
    elif idle_timeout_hours is not None and ttl_hours is None:
        pre_warnings.append(
            "idle_timeout_hours ignored without lifetime='temporary'; use ttl_hours for temporary cleanup"
        )

    if ttl_hours is None:
        return None, pre_warnings, None
    try:
        ttl_hours_int = int(ttl_hours)
    except (TypeError, ValueError):
        return None, pre_warnings, (
            f"[Error]: ttl_hours must be an integer; got {ttl_hours!r}."
        )
    if ttl_hours_int < 1:
        return None, pre_warnings, (
            "[Error]: ttl_hours must be >= 1 (or None for a permanent thread)."
        )
    return ttl_hours_int, pre_warnings, None


def _resolve_spawn_tools(
    agent,
    *,
    user_id: str,
    parent_thread_id: Optional[str],
    tool_queries: Optional[List[str]],
    tool_query_top_k: int,
    tool_categories: Optional[List[str]],
    optional_tools: Optional[List[str]],
    disabled_tools: Optional[List[str]],
    include_core_tools: bool,
    pre_warnings: List[str],
) -> Tuple[Set[str], List[str], List[dict], List[str], Optional[str]]:
    """Resolve the child's enabled/disabled tool sets from the spawn knobs.

    Runs the three resolution passes (tool_queries -> tool_categories ->
    optional_tools), the admin/developer-only gate, the disabled_tools pass, and
    the ``include_core_tools=False`` funnel, threading ``warnings`` from
    ``pre_warnings``. Returns ``(enabled_set, disabled_list,
    tool_resolution_records, warnings, error)``. On the admin/developer gate
    ``error`` is the agent-facing ``"[Error]: ..."`` string and the caller
    returns it immediately (no thread is created; the other fields are unused).
    """
    from . import (
        CATALOG_TOOLS,
        SEED_TOOLS,
        filter_admin_only_tools,
        filter_developer_only_tools,
    )
    from .metadata import get_all_categories, get_category_tools_summary

    warnings: List[str] = list(pre_warnings)
    enabled_set: Set[str] = set()
    tool_resolution_records: List[dict] = []

    user = agent.accounts_repo.get_user_by_id(user_id) if user_id else None
    user_role = user.role if user else "user"

    if tool_queries:
        resolved_names, tool_resolution_records = _resolve_semantic_tools(
            tool_queries,
            tool_query_top_k,
            agent=agent,
            user_id=user_id,
            user_role=user_role,
            parent_thread_id=parent_thread_id,
        )
        enabled_set |= resolved_names
        unmatched_queries = [
            q.strip()
            for q in tool_queries
            if q
            and q.strip()
            and not any(r["query"] == q.strip() for r in tool_resolution_records)
        ]
        if unmatched_queries:
            warnings.append(
                f"tool_queries with no matches: {', '.join(unmatched_queries)}"
            )

    if tool_categories:
        cat_summary = get_category_tools_summary()
        valid_cats = set(get_all_categories())
        unknown_cats: List[str] = []
        for cat in tool_categories:
            cat_norm = cat.lower().strip().replace("-", "_")
            if cat_norm not in valid_cats:
                unknown_cats.append(cat)
                continue
            for name in cat_summary.get(cat_norm, []):
                if name in CATALOG_TOOLS:
                    enabled_set.add(name)
        if unknown_cats:
            warnings.append(f"unknown categor(ies): {', '.join(unknown_cats)}")

    if optional_tools:
        all_known = {t.name for t in SEED_TOOLS} | set(CATALOG_TOOLS.keys())
        unknown_tools: List[str] = []
        for name in optional_tools:
            if name in CATALOG_TOOLS:
                enabled_set.add(name)
            elif name in all_known or (
                agent.tool_registry and agent.tool_registry.get_tool(name)
            ):
                enabled_set.add(name)
            else:
                unknown_tools.append(name)
        if unknown_tools:
            warnings.append(f"unknown tool(s): {', '.join(unknown_tools)}")

    # Admin-only gate. Mirror the REST gate at PATCH /threads/{id}/config and
    # the tool_search gate; without this, a non-admin could spawn a child
    # thread seeded with reload_all/claude_code/self_modify and escalate via
    # the child. Block category-expansion AND named optional_tools.
    _, blocked = filter_admin_only_tools(enabled_set, user_role)
    if blocked:
        return enabled_set, [], tool_resolution_records, warnings, (
            f"[Error]: Admin-only tools cannot be enabled on a spawned thread "
            f"by this user: {sorted(blocked)}. Drop them from optional_tools / "
            f"tool_categories or ask an administrator to spawn the thread."
        )
    _, blocked = filter_developer_only_tools(enabled_set, user_role)
    if blocked:
        return enabled_set, [], tool_resolution_records, warnings, (
            f"[Error]: Developer-only diagnostic tools cannot be enabled on a "
            f"spawned thread by this user: {sorted(blocked)}. Drop them from "
            f"optional_tools / tool_categories or ask an administrator to "
            f"spawn the thread."
        )

    disabled_list: List[str] = []
    if disabled_tools:
        # disabled_tools is authoritative subtraction at graph-build and can
        # target ANY bound tool, seed or catalog (optional) or dynamic, not just
        # seed tools. Mirror the optional_tools validation above: accept any
        # known tool name and warn only for genuinely unknown ones (the old code
        # checked SEED_TOOLS alone, mislabeling valid optional names as
        # "unknown core tool(s)").
        all_known = {t.name for t in SEED_TOOLS} | set(CATALOG_TOOLS.keys())
        unknown_disabled: List[str] = []
        for name in disabled_tools:
            if name in all_known or (
                agent.tool_registry and agent.tool_registry.get_tool(name)
            ):
                disabled_list.append(name)
            else:
                unknown_disabled.append(name)
        if unknown_disabled:
            warnings.append(
                f"unknown tool(s) to disable: {', '.join(unknown_disabled)}"
            )

    if not include_core_tools:
        # Funnel every core tool name into disabled_list so the graph builder
        # filters them out. Dedupe in case the caller also named some explicitly.
        # reply_to_thread is the one exception: it is how the child ANSWERS a
        # request (spawn_thread(prompt=...) and every callable invocation are
        # requests), so stripping it produced a helper that could never reply
        # and whose callers all timed out [NoReply]. A caller that names it in
        # disabled_tools still gets it disabled, explicitly.
        explicit = set(disabled_list)
        from ..core.thread_requests import REPLY_TOOL_NAME

        funnel = {t.name for t in SEED_TOOLS if t.name != REPLY_TOOL_NAME}
        disabled_list = sorted(explicit | funnel)
        if REPLY_TOOL_NAME not in explicit:
            # Not disabling it is not the same as the child having it: the
            # tool reaches a thread through the owner's default tools, and a
            # profile from before it became a default does not list it. Name
            # it on the child so "keeps reply_to_thread" is true for everyone.
            enabled_set.add(REPLY_TOOL_NAME)

    return enabled_set, disabled_list, tool_resolution_records, warnings, None


def _spawn_team_line(
    *,
    child_team_id: Optional[str],
    child_team_display: Optional[str],
    team_source: Optional[str],
    parent_team_display: Optional[str],
) -> Optional[str]:
    """The receipt's team line: inherited, explicit, opted out, or absent."""
    if child_team_id:
        origin = (
            "(inherited from the spawning thread)."
            if team_source == "inherited"
            else "(set via team=)."
        )
        return f"Team: {child_team_display or child_team_id} {origin}"
    if team_source == "opted_out":
        return (
            "Team: none (opted out of the spawning thread's team "
            f"'{parent_team_display}')."
        )
    return None


def _build_spawn_preamble(
    *,
    new_thread_id: str,
    mode_norm: str,
    parent_thread_id: Optional[str],
    ttl_hours_resolved: Optional[int],
    make_callable: bool,
    callable_name: Optional[str],
    tool_resolution_records: List[dict],
    include_core_tools: bool,
    enabled_tools: List[str],
    disabled_tools: List[str],
    warnings: List[str],
    kit_line: Optional[str] = None,
    team_line: Optional[str] = None,
    child_teamed: bool = False,
) -> str:
    """Render the ``[Spawned]`` preamble (everything before the optional child
    response)."""
    preamble_lines = [f"[Spawned]: thread_id={new_thread_id}"]
    if mode_norm == "branched":
        preamble_lines.append(
            f"Mode: branched from {parent_thread_id} (inherits checkpoint history)."
        )
    if team_line:
        preamble_lines.append(team_line)
    if ttl_hours_resolved is not None:
        preamble_lines.append(
            f"Lifetime: temporary (auto-deletes after "
            f"{ttl_hours_resolved}h of inactivity)."
        )
    if make_callable and callable_name:
        # Keyed on the child's actual team membership, not the team_line
        # (an opted-out spawn renders a team line but is unteamed).
        invoke_scope = (
            "Same-team threads can invoke this."
            if child_teamed
            else "Any unteamed thread can invoke this."
        )
        preamble_lines.append(
            f'Callable as: {callable_name}(task="..."). {invoke_scope}'
        )
    if kit_line:
        preamble_lines.append(kit_line)
    if tool_resolution_records:
        head = tool_resolution_records[:6]
        rendered = ", ".join(
            f'{r["name"]} ({r["score"]:.2f} <- "{r["query"]}")' for r in head
        )
        if len(tool_resolution_records) > len(head):
            rendered += f", +{len(tool_resolution_records) - len(head)} more"
        preamble_lines.append(f"[Resolved tools]: {rendered}")
    if not include_core_tools:
        from ..core.thread_requests import REPLY_TOOL_NAME

        # The reply tool is named on the child by the funnel; it is reported
        # in this line, not as one of the caller's optional picks.
        enabled_tools = [t for t in (enabled_tools or []) if t != REPLY_TOOL_NAME]
        if REPLY_TOOL_NAME in (disabled_tools or []):
            reply_part = (
                f"{REPLY_TOOL_NAME} is disabled too (you named it in "
                "disabled_tools), so this child cannot answer a request. It "
                "has"
            )
        else:
            reply_part = f"The child keeps {REPLY_TOOL_NAME},"
        preamble_lines.append(
            "Core tools: disabled (include_core_tools=False). "
            f"{reply_part} the tools listed here, and the user's non-core "
            "default tools (name those in disabled_tools to drop them)."
        )
    if enabled_tools:
        preamble_lines.append(
            f"Enabled optional tools: {', '.join(enabled_tools)}"
        )
    if disabled_tools and include_core_tools:
        preamble_lines.append(
            f"Disabled core tools: {', '.join(disabled_tools)}"
        )
    if warnings:
        preamble_lines.append(f"[Warning]: {'; '.join(warnings)}")
    preamble_lines.append(
        f'To delete later: spawn_thread(action="delete", '
        f'delete_thread_id="{new_thread_id}")'
    )
    return "\n".join(preamble_lines)


@tool
def spawn_thread(
    title: Optional[str] = None,
    instructions: Optional[str] = None,
    tool_queries: Optional[List[str]] = None,
    tool_query_top_k: int = 8,
    optional_tools: Optional[List[str]] = None,
    tool_categories: Optional[List[str]] = None,
    disabled_tools: Optional[List[str]] = None,
    include_core_tools: bool = True,
    make_callable: bool = True,
    llm_provider: Optional[str] = None,
    llm_model: Optional[str] = None,
    llm_temperature: Optional[float] = None,
    llm_max_tokens: Optional[int] = None,
    llm_extended_thinking: Optional[bool] = None,
    llm_reasoning_effort: Optional[str] = None,
    kit: Optional[str] = None,
    team: Optional[str] = None,
    prompt: Optional[str] = None,
    wait_seconds: int = 0,
    action: str = "create",
    delete_thread_id: Optional[str] = None,
    mode: str = "fresh",
    ttl_hours: Optional[int] = None,
    lifetime: Optional[str] = None,
    idle_timeout_hours: Optional[int] = None,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Create or delete a conversation thread with scoped configuration.

    Two actions via the `action` parameter:

      action="create" (default): Create a new thread. It appears in the
          desktop sidebar inside a "Spawned by Nymeria" folder. By default
          the thread is CALLABLE: it becomes a tool, under the
          auto-generated name in the result, for the user's threads in the
          same callable team. Teams are isolated bubbles in both
          directions: a teamed thread sees only same-team callables, an
          unteamed thread only unteamed ones. The child inherits the
          spawning thread's team unless team= overrides, so by default its
          parent can call it; a child spawned into a different team (or
          "none" from a teamed parent) cannot be called by its parent
          afterwards, though the reply to a prompt= sent at spawn still
          arrives. Set make_callable=False to opt out.

      action="delete": Remove a previously-spawned thread. Only the thread
          that originally spawned it can delete it. Cleans up metadata,
          config, checkpoints, notepad, and (if callable) removes its
          tool from every thread that had it.

    Args (create mode):
        title: Required for create. User-visible thread title shown in the
            sidebar. Truncated to 80 chars.
        instructions: Extra system-prompt instructions APPENDED to the
            default personality (soul.md). Max 5000 chars. Cannot replace
            the base personality. Its first 500 chars also become the
            callable tool's DESCRIPTION, which is all a calling thread sees
            when deciding to use it: open with what the helper does and
            what to send it.
        tool_queries: Free-text intents (e.g. ["research", "browser
            automation"]). Each query is resolved via the semantic tool
            search index and the top matches are merged into enabled_tools.
            Faster than enumerating exact tool names. Mix freely with
            optional_tools/tool_categories. A query that lands nothing
            (no match, or the search index is unavailable) is named in a
            [Warning] line; check the [Resolved tools] line in the response
            to see what landed.
        tool_query_top_k: Max matches kept per query before deduping across
            queries. Default 8. Increase for broader nets, decrease for
            tighter focus.
        optional_tools: Lower-level escape hatch when a specific tool name
            is known (e.g. ["memory_clear_all", "browser_navigate"]). Use
            tool_queries first; this only when semantic search misses or
            you want surgical control. Names can be discovered with
            Skill(name="tool-management", ttl="1h") + tool_search(query="...").
        tool_categories: Category names (e.g. ["email", "browser"]) to
            bulk-enable every optional tool in that category. Merged with
            optional_tools and tool_queries results.
        disabled_tools: Tool names to EXCLUDE for this child, core or not
            (e.g. ["bash_execute"] for a sandboxed child). A disabled name
            wins over every way of adding it.
        include_core_tools: If True (default), the child gets every core
            tool (shell, files, memory, TODOs, spawning, and so on). Set
            False to strip them all except reply_to_thread, which the child
            needs to answer you. The tools you add through tool_queries/
            optional_tools/tool_categories still apply, and so do the
            user's non-core default tools (web search and fetch, typically):
            name those in disabled_tools to drop them too. Tools are only
            ever ADDED on top of the defaults, so this flag and
            disabled_tools are the only ways to narrow a child. Useful for
            a tight sub-agent that should not write memory, spawn, or touch
            files.
        make_callable: If True (default), the new thread becomes a callable
            tool (see above for who sees it). The tool's name is auto-derived
            from the title
            with a random suffix (e.g. 'spawned_research_a3f21c9d') and
            printed in the response so you can invoke it later. Set False
            if this thread should be single-use.
        llm_provider, llm_model, llm_temperature, llm_max_tokens,
        llm_extended_thinking, llm_reasoning_effort: Optional LLM overrides
            for this thread. Omit to inherit global settings. llm_model also
            accepts the model roles "main" (the user's primary model) and
            "background" (the user's cheap or local model, which may route to a
            different provider), so you can pick a model without naming an
            exact ID. A background thread suits a narrow, fully specified task:
            put everything it needs in the prompt, since it may be a small
            model. "background" is optional: when the user has not set one,
            the spawn is refused before anything is created; spawn with "main"
            instead.
        kit: Optional skill or Skill Kit name to activate on the new
            thread (e.g. "browser-control"). The skill is added to the
            child's enabled_skills; if it is a Skill Kit, its
            required_tools are also bound for the kit's declared TTL
            ONLY (2h for most kits). After that the child still lists the
            kit and can re-activate it, but no longer holds its tools: for
            a standing helper, also name the tools it must always have in
            optional_tools, which binds them permanently. A kit that only
            offers other kits (a family parent such as
            "email-management") binds nothing: name the child kit the
            helper needs instead. An unknown kit name or a failed tool
            binding aborts the spawn.
        team: Callable-team override for the new thread. Omit to inherit
            the spawning thread's team (the default). Pass "none" (or "")
            to spawn an unteamed child from a teamed parent, or a team id
            or name (see team_manage(action="list")) to spawn into that
            team. An unknown ref errors without creating a thread. Works
            in both modes; in branched mode it overrides the cloned team.
        prompt: If provided, sends this message to the new thread as a
            REQUEST, the same contract as calling a callable thread: the
            child receives it under a [Request Metadata] block naming this
            thread as the source, and answers with its reply_to_thread tool;
            that reply reaches you exactly once, as a new prompt on this
            thread (you may end your turn), or inline when wait_seconds is
            set. Nothing else the child says is delivered to you. The tool
            returns the [Spawned] preamble plus a [Requested] receipt with
            the request_id (use wait_for_reply to wait or check progress).
        wait_seconds: With prompt, also wait up to this many seconds for the
            child's reply and return it inline when it lands in time (else a
            [Waiting] status; the request stays open). 0 (default) returns
            the receipt at once. Clamped to the server maximum (default
            600); set it above the time the task should take.
        mode: 'fresh' (default) creates an empty thread. 'branched' forks
            the calling thread's checkpoint history and configuration via
            branch_thread(); the new thread starts with the parent's full
            conversation context, then your overrides are layered on top.
        ttl_hours: Optional thread lifetime. None (default) = permanent.
            Any positive integer marks the thread temporary; a periodic
            sweep (about every 30 minutes) deletes it once it has gone
            that many hours without activity (no callable invocations and
            no own turns). Activity is refreshed automatically on each turn
            and each callable invoke.
        lifetime: Deprecated compatibility alias. Use ttl_hours instead.
            If set to "temporary" and ttl_hours is omitted, uses
            idle_timeout_hours or the default 24-hour idle TTL.
        idle_timeout_hours: Deprecated compatibility alias for ttl_hours
            when lifetime="temporary".

    Args (delete mode):
        delete_thread_id: Required for delete. The spawned thread's ID
            (must start with "spawned-"). Only valid if the calling thread
            is the one that originally spawned it.

    Returns (create):
        Preamble with the new thread_id, the callable tool name (if
        make_callable=True), the [Resolved tools] line when tool_queries
        was used, and, if prompt was provided, the [Requested] receipt
        (plus the child's reply or a [Waiting] status when wait_seconds
        is set).

    Returns (delete):
        "[Deleted]: thread_id=spawned-..." on success.

    Limits (create):
        - Spawn depth capped at 3 by default (NYMERIA_MAX_SPAWN_DEPTH env).
        - 10 spawns per parent per hour (NYMERIA_MAX_SPAWNS_PER_HOUR); a
          spawn refused later (bad tool, unknown kit) still uses one.
        - instructions max 5000 chars; title truncated to 80 chars.
        - ttl_hours must be >= 1 when set.
    """
    from ..config.model_tiers import (
        BackgroundModelNotConfigured,
        is_model_role,
        resolve_role,
    )
    from ..core.agent import get_current_agent
    from ..core.event_bus import publish_sync_event
    from ..core.thread_config import ThreadConfig, ThreadLLMConfig

    agent = get_current_agent()
    if agent is None:
        return "[Error]: No active agent; cannot spawn thread."

    user_id = get_user_id(config)
    parent_thread_id = get_thread_id_or_none(config)

    action_norm = (action or "create").strip().lower()

    # === Delete action ===
    if action_norm == "delete":
        if not delete_thread_id or not delete_thread_id.strip():
            return "[Error]: delete_thread_id is required when action='delete'."
        return _delete_spawned(
            agent=agent,
            target_thread_id=delete_thread_id.strip(),
            user_id=user_id,
            caller_thread_id=parent_thread_id,
        )

    if action_norm != "create":
        return f"[Error]: Unknown action '{action}'. Use 'create' or 'delete'."

    # === Create action ===
    if not title or not title.strip():
        return "[Error]: title is required when action='create' and cannot be empty."
    # Checked here for BOTH modes, before anything is created or a spawn slot
    # is spent. Fresh mode would catch it when it builds the ThreadConfig, but
    # branched mode copies the parent's config without validating, saved the
    # over-long value, and the child's whole config was then quarantined as
    # unloadable on its next read.
    # No fallback number on purpose: if the field ever loses its limit this
    # raises (and a test fails) instead of enforcing a made-up one.
    max_instructions = next(
        m.max_length
        for m in ThreadConfig.model_fields["instructions"].metadata
        if hasattr(m, "max_length")
    )
    if instructions and len(instructions.strip()) > max_instructions:
        return (
            f"[Error]: instructions is {len(instructions.strip())} characters; the "
            f"limit is {max_instructions}. Shorten it: keep the standing role "
            "here and send task detail in the request, or put long procedure "
            "in a skill the helper loads."
        )
    title = title.strip()[:80]

    # Resolve the kit BEFORE creating anything, so a typo'd name fails fast
    # without burning spawn rate limit or leaving a thread to roll back.
    kit_skill = None
    if kit and kit.strip():
        skill_manager = getattr(agent, "skill_manager", None)
        if skill_manager is None:
            return "[Error]: Skill manager unavailable; cannot bind a kit."
        try:
            kit_skill = skill_manager.get(kit.strip(), user_id=user_id)
        except Exception as e:
            return f"[Error]: Skill lookup failed for kit '{kit.strip()}': {e}"
        if kit_skill is None:
            return (
                f"[Error]: Kit '{kit.strip()}' not found. Find installed "
                'skills and kits with skill_manage(action="search") '
                "(skill-management kit)."
            )

    # Backlog #97 + #100 phase 2: children join the spawning thread's
    # callable-team bubble by default so a teamed parent can invoke what it
    # spawns under full team isolation; team= overrides ("none"/"" opts out,
    # anything else is a team id or name resolved against the user's store).
    # Resolved HERE, before the rate limit, so an unknown ref fails fast
    # without burning a spawn slot (mirroring the kit resolution above).
    # Only the id is written (the name is deprecated on configs, backlog
    # #100); display names resolve from the team store, then a surviving
    # legacy config name, then the id.
    parent_team_id: Optional[str] = None
    parent_team_display: Optional[str] = None
    if parent_thread_id:
        parent_tc = agent.thread_config_manager.get_config(parent_thread_id)
        if parent_tc is not None:
            parent_team_id = getattr(parent_tc, "callable_team_id", None) or None
            if parent_team_id:
                team_manager = getattr(agent, "team_manager", None)
                store_name = None
                if team_manager is not None:
                    try:
                        store_name = team_manager.resolve_team_name(
                            user_id, parent_team_id
                        )
                    except Exception:  # noqa: BLE001 - display-only, never
                        # fail the spawn over a team-name lookup
                        logger.debug(
                            "spawn_thread team-name resolution failed",
                            exc_info=True,
                        )
                parent_team_display = (
                    store_name
                    or getattr(parent_tc, "callable_team_name", None)
                    or parent_team_id
                )

    child_team_id: Optional[str] = parent_team_id
    child_team_display: Optional[str] = parent_team_display
    team_source: Optional[str] = "inherited" if parent_team_id else None
    if team is not None:
        wanted_team = team.strip()
        if wanted_team.lower() in ("", "none"):
            child_team_id = None
            child_team_display = None
            team_source = "opted_out" if parent_team_id else None
        else:
            from ..core.team_manager import resolve_team_ref

            resolved_team = resolve_team_ref(agent, user_id, wanted_team)
            if resolved_team is None:
                return (
                    f"[Error]: Unknown team '{wanted_team}'. Pass a team id or "
                    'name (see team_manage(action="list")), or "none" to '
                    "spawn unteamed."
                )
            child_team_id = resolved_team.id
            child_team_display = resolved_team.name
            team_source = "explicit"

    mode_norm = (mode or "fresh").strip().lower()
    if mode_norm not in VALID_MODES:
        return f"[Error]: Unknown mode '{mode}'. Use {' or '.join(repr(m) for m in VALID_MODES)}."

    ttl_hours_resolved, pre_warnings, ttl_error = _reconcile_lifetime(
        ttl_hours, lifetime, idle_timeout_hours
    )
    if ttl_error:
        return ttl_error

    try:
        wait_seconds = int(wait_seconds or 0)
    except (TypeError, ValueError):
        return "[Error]: wait_seconds must be a whole number of seconds (0 for no wait)."
    if wait_seconds < 0:
        return "[Error]: wait_seconds must be 0 or a positive number of seconds."
    if wait_seconds and not (prompt and prompt.strip()):
        pre_warnings.append("wait_seconds ignored without prompt")

    if mode_norm == "branched" and not parent_thread_id:
        return "[Error]: mode='branched' requires a parent thread; call this from inside a thread."

    # Expand a model role ("main"/"background", or a legacy spelling) into a
    # concrete provider + model (+ the background base URL override) so the
    # child carries real ids; the runtime resolves a cross-provider ref's
    # credentials through the existing machinery. Resolved before the rate
    # limit records this spawn, so an unset background refuses without
    # spending a slot or creating anything.
    llm_base_url: Optional[str] = None
    if is_model_role(llm_model):
        try:
            role_ref = resolve_role(llm_model, agent.settings)
        except BackgroundModelNotConfigured:
            from ..core.background_llm import background_unset_error

            return background_unset_error(
                f"llm_model={str(llm_model).strip()!r}",
                'Spawn with llm_model="main" (or a model id) instead.',
            )
        if role_ref is not None:
            llm_provider, llm_model, llm_base_url = role_ref

    max_depth = int(
        os.environ.get("NYMERIA_MAX_SPAWN_DEPTH", DEFAULT_MAX_SPAWN_DEPTH)
    )
    parent_depth = _get_parent_spawn_depth(parent_thread_id, agent, user_id=user_id)
    new_depth = parent_depth + 1
    if new_depth > max_depth:
        return (
            f"[Error]: Spawn depth limit reached ({max_depth}). "
            f"Parent thread is already at depth {parent_depth}. "
            f"Override via NYMERIA_MAX_SPAWN_DEPTH if intentional."
        )

    if parent_thread_id:
        err = _check_rate_limit(parent_thread_id)
        if err:
            return err

    enabled_set, disabled_list, tool_resolution_records, warnings, tool_error = (
        _resolve_spawn_tools(
            agent,
            user_id=user_id,
            parent_thread_id=parent_thread_id,
            tool_queries=tool_queries,
            tool_query_top_k=tool_query_top_k,
            tool_categories=tool_categories,
            optional_tools=optional_tools,
            disabled_tools=disabled_tools,
            include_core_tools=include_core_tools,
            pre_warnings=pre_warnings,
        )
    )
    if tool_error:
        return tool_error

    llm_config = None
    if any(
        v is not None
        for v in [
            llm_provider,
            llm_model,
            llm_temperature,
            llm_max_tokens,
            llm_extended_thinking,
            llm_reasoning_effort,
        ]
    ):
        llm_config = ThreadLLMConfig(
            provider=llm_provider,
            model=llm_model,
            temperature=llm_temperature,
            max_tokens=llm_max_tokens,
            extended_thinking=llm_extended_thinking,
            reasoning_effort=llm_reasoning_effort,
            base_url=llm_base_url,
        )

    slug = _slug_from_title(title)
    rand_suffix = uuid.uuid4().hex[:8]
    new_thread_id = f"spawned-{slug}-{rand_suffix}"

    callable_name: Optional[str] = None
    callable_description: Optional[str] = None
    if make_callable:
        callable_name = _callable_name_from_title(title)
        if instructions and instructions.strip():
            callable_description = instructions.strip()[:500]
        else:
            callable_description = f"Invoke the '{title}' spawned thread"

    if mode_norm == "branched":
        from ..core.thread_branch import ThreadBranchError, branch_thread
        from ..config.settings import get_settings

        assert parent_thread_id is not None  # guarded by mode_norm == "branched" check above
        try:
            branch_thread(
                agent=agent,
                settings=get_settings(),
                user_id=user_id,
                source_thread_id=parent_thread_id,
                title=title,
                new_thread_id=new_thread_id,
            )
        except ThreadBranchError as e:
            return f"[Error]: Failed to branch parent thread: {e}"
        except Exception as e:
            logger.exception("spawn_thread: branched-mode branch failed")
            return f"[Error]: Failed to branch parent thread: {e}"

        cloned = agent.thread_config_manager.get_config(new_thread_id)
        if cloned is None:
            return "[Error]: Branched thread config missing after branch."

        merged_enabled = sorted(set(cloned.enabled_tools or []) | enabled_set)
        merged_disabled = sorted(
            set(cloned.disabled_tools or []) | set(disabled_list)
        )
        try:
            tc = cloned.model_copy(
                update={
                    "thread_id": new_thread_id,
                    "instructions": (
                        instructions.strip()
                        if instructions
                        else cloned.instructions
                    ),
                    "enabled_tools": merged_enabled,
                    "disabled_tools": merged_disabled,
                    "llm_config": llm_config if llm_config else cloned.llm_config,
                    "callable": bool(make_callable),
                    "callable_name": callable_name if make_callable else None,
                    "callable_description": (
                        callable_description if make_callable else None
                    ),
                    # team= overrides the cloned membership; without it this
                    # re-writes the inherited id (a no-op). The deprecated
                    # name is already None on clones (backlog #100).
                    "callable_team_id": child_team_id,
                    "callable_team_name": None,
                }
            )
        except Exception as e:
            return f"[Error]: Invalid branched configuration overrides: {str(e)}"

        if not agent.thread_config_manager.save_config(tc):
            return "[Error]: Failed to save branched thread config."
    else:
        try:
            tc = ThreadConfig(
                thread_id=new_thread_id,
                instructions=instructions.strip() if instructions else None,
                enabled_tools=sorted(enabled_set),
                disabled_tools=sorted(disabled_list),
                llm_config=llm_config,
                callable=bool(make_callable),
                callable_name=callable_name,
                callable_description=callable_description,
                callable_team_id=child_team_id,
            )
        except Exception as e:
            return f"[Error]: Invalid configuration: {str(e)}"

        if not agent.thread_config_manager.save_config(tc):
            return "[Error]: Failed to save thread config."

    # Kit activation runs after the config exists (bind_tools_for_thread
    # reads it by thread_id) and before metadata/ownership, so a strict-bind
    # failure (e.g. an admin-blocked required tool for this user) rolls back
    # with a single config delete: no half-configured thread leaks.
    kit_line: Optional[str] = None
    if kit_skill is not None:
        from ..core.command_service import activate_skill_kit

        kit_ok, kit_message = activate_skill_kit(
            agent=agent,
            thread_id=new_thread_id,
            user_id=user_id,
            skill_name=kit_skill.name,
            reason=f"spawn_thread kit binding for {new_thread_id}",
        )
        if not kit_ok:
            try:
                agent.thread_config_manager.delete_config(new_thread_id)
            except Exception:
                logger.warning(
                    "Failed to rollback thread config after kit-bind failure",
                    exc_info=True,
                )
            if mode_norm == "branched":
                # branch_thread already copied checkpoint history; a config
                # delete alone would orphan those rows.
                _delete_checkpoints(new_thread_id)
            return (
                f"[Error]: Failed to activate kit '{kit_skill.name}' on the "
                f"spawned thread: {kit_message}"
            )
        if getattr(kit_skill, "is_skill_kit", False):
            kit_parts = []
            if kit_skill.required_tools:
                kit_parts.append(
                    f"tools: {', '.join(kit_skill.required_tools)}, "
                    f"TTL {kit_skill.tool_ttl}"
                )
            required_skills = getattr(kit_skill, "required_skills", [])
            if required_skills:
                kit_parts.append(f"skills: {', '.join(required_skills)}")
            child_skills = getattr(kit_skill, "child_skills", [])
            if child_skills:
                kit_parts.append(
                    f"offers, not activated: {', '.join(child_skills)}"
                )
            detail = f" ({'; '.join(kit_parts)})" if kit_parts else ""
            kit_line = f"Kit: {kit_skill.name}{detail}"
        else:
            kit_line = f"Skill: {kit_skill.name} enabled"

    platform_meta: Dict[str, str] = {"spawn_depth": str(new_depth)}
    if parent_thread_id:
        platform_meta["spawn_parent"] = parent_thread_id
    if ttl_hours_resolved is not None:
        from ..core.time_utils import utc_now as _utc_now

        platform_meta[PLATFORM_META_LIFETIME] = "temporary"
        platform_meta[PLATFORM_META_IDLE_TIMEOUT] = str(ttl_hours_resolved)
        platform_meta[PLATFORM_META_LAST_ACTIVE] = _utc_now().isoformat()

    try:
        agent.thread_metadata_manager.upsert_thread(
            user_id,
            new_thread_id,
            title=title,
            title_source="callable",
            platform="callable",
            platform_meta=platform_meta,
        )
    except Exception as e:
        try:
            agent.thread_config_manager.delete_config(new_thread_id)
        except Exception:
            logger.warning("Failed to rollback thread config after error", exc_info=True)
        return f"[Error]: Failed to save thread metadata: {str(e)}"

    # Claim ownership for the spawning user. Without this, callable spawns
    # land in the "legacy unowned" bucket and the per-user graph filter drops
    # them, so the parent thread's LLM gets told the new tool exists but can't
    # actually invoke it. The runtime gate in tool_factory.py checks this row.
    try:
        agent.accounts_repo.claim_thread(new_thread_id, user_id)
    except Exception as e:
        logger.warning(f"spawn_thread: claim_thread failed for {new_thread_id}: {e}")

    agent.invalidate_thread_config_cache(new_thread_id)

    if make_callable:
        try:
            agent.sync_agent_tools()
        except Exception as e:
            logger.warning(
                f"spawn_thread: sync_agent_tools failed after create: {e}"
            )

    try:
        publish_sync_event(
            event_type="thread_created",
            thread_id=new_thread_id,
            user_id=user_id,
            data={
                "title": title,
                "title_source": "callable",
                "platform": "callable",
                "platform_meta": platform_meta,
            },
        )
    except Exception as e:
        logger.warning(f"spawn_thread: thread_created publish failed: {e}")

    if child_team_id:
        # Sidebar team groupings come from /thread-teams; nudge GUIs so a
        # teamed spawn appears in its team live (best-effort, never raises).
        from ..core.team_manager import publish_teams_changed

        publish_teams_changed(user_id, team_id=child_team_id, reason="membership")

    preamble = _build_spawn_preamble(
        new_thread_id=new_thread_id,
        mode_norm=mode_norm,
        parent_thread_id=parent_thread_id,
        ttl_hours_resolved=ttl_hours_resolved,
        make_callable=make_callable,
        callable_name=callable_name,
        tool_resolution_records=tool_resolution_records,
        include_core_tools=include_core_tools,
        enabled_tools=tc.enabled_tools,
        disabled_tools=tc.disabled_tools,
        warnings=warnings,
        kit_line=kit_line,
        team_line=_spawn_team_line(
            child_team_id=child_team_id,
            child_team_display=child_team_display,
            team_source=team_source,
            parent_team_display=parent_team_display,
        ),
        child_teamed=bool(child_team_id),
    )

    if not prompt or not prompt.strip():
        return preamble

    response = _invoke_spawned(
        agent=agent,
        child_thread_id=new_thread_id,
        parent_thread_id=parent_thread_id,
        title=title,
        task=prompt.strip(),
        user_id=user_id,
        callable_tool_name=callable_name if make_callable else None,
        wait_seconds=wait_seconds,
    )
    return f"{preamble}\n\n{response}"


# The ``nym.thread`` workflow verb spawns FRESH threads synchronously: a
# workflow script is its own waiter and reads the child's text directly
# (``schema=`` extraction runs on it). Set for the duration of that call, it
# keeps the parent lineage and trigger label but skips the request model.
_SYNCHRONOUS_SPAWN: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "nymeria_spawn_synchronous", default=False
)


@contextmanager
def synchronous_spawn():
    """Run ``spawn_thread(prompt=...)`` as a blocking child turn whose text is
    returned directly, even under a parent thread (the workflow verb's seam)."""
    token = _SYNCHRONOUS_SPAWN.set(True)
    try:
        yield
    finally:
        _SYNCHRONOUS_SPAWN.reset(token)


def _invoke_spawned(
    agent,
    child_thread_id: str,
    parent_thread_id: Optional[str],
    title: str,
    task: str,
    user_id: str,
    callable_tool_name: Optional[str] = None,
    wait_seconds: int = 0,
) -> str:
    """Dispatch the initial message to the spawned thread.

    With a parent thread this is a REQUEST (``core/thread_requests``): the
    child gets the task under a ``[Request Metadata]`` block, its first turn
    runs on a worker thread, and it answers through ``reply_to_thread``; the
    ``[Requested]`` receipt returns at once, or after an inline wait of
    ``wait_seconds`` (the reply inline when it lands in time). Without a parent
    (no turn context) the child's turn runs synchronously and its text is
    returned. Publishes autonomous events either way so the frontend can
    stream the child's activity live. ``callable_tool_name`` is the generated
    tool name when the child is callable (None when ``make_callable=False``);
    it names the request's target in the ledger and receipts.
    """
    from ..core import thread_requests as tr
    from ..core.autonomous_turn import AutonomousTurnEmitter
    from ..core.stream_bridge import stream_and_collect
    from ..core.thread_agent_executor import target_can_reply

    task_id = f"spawned-{uuid.uuid4().hex[:8]}"

    parent_name = parent_thread_id or "unknown"
    if parent_thread_id:
        try:
            parent_meta = agent.thread_metadata_manager.get_thread(
                user_id, parent_thread_id
            )
            if parent_meta and parent_meta.title:
                parent_name = parent_meta.title
        except Exception:
            logger.debug("Failed to resolve parent thread title")

    # Under a parent the child's prompt carries the request contract (id,
    # source, "reply with reply_to_thread"); a parentless dispatch has no
    # thread to reply to and sends the bare task.
    req = None
    child_message = task
    if parent_thread_id and not _SYNCHRONOUS_SPAWN.get():
        req = tr.open_request(
            caller_thread_id=parent_thread_id,
            caller_user_id=user_id,
            caller_name=parent_name,
            target_thread_id=child_thread_id,
            callable_name=callable_tool_name or title,
            task=task,
            task_id=task_id,
            target_can_reply=target_can_reply(
                agent, child_thread_id, fallback_user_id=user_id
            ),
        )
        child_message = tr.format_request_prompt(task=task, req=req)

    # Bound before the parent-title resolution (which is internally guarded) so
    # the error handler below can always publish the task_completed event.
    # Note: unlike background_bash, spawn intentionally does NOT force
    # task_started before task_completed; it only fires task_started from a
    # streamed chunk (via emitter.handle_chunk). Do not add an
    # emitter.publish_started() call on the success/error paths here without
    # intending to change spawn's SSE contract.
    emitter = AutonomousTurnEmitter(
        thread_id=child_thread_id,
        user_id=user_id,
        task_id=task_id,
        started_data={
            "prompt": task,
            "callable_name": title,
            "trigger": "spawn_thread",
        },
        meta_event_types=("queued", "prompt_queued"),
    )

    def _run() -> str:
        """The child's first turn; runs on the worker (or inline, parentless)."""

        def _on_chunk(chunk, collection) -> None:
            emitter.handle_chunk(chunk, collection)
            if req is not None:
                req.progress.observe(chunk)

        try:
            trigger_override = f'SpawnedBy("{parent_thread_id}", "{parent_name}")'

            def stream_error_message(chunk: Dict[str, Any]) -> str:
                content = chunk.get("content")
                return str(content) if content else "spawned thread stream error"

            result = stream_and_collect(
                agent,
                astream_kwargs={
                    "message": child_message,
                    "thread_id": child_thread_id,
                    "user_id": user_id,
                    "_is_self_invoke": True,
                    "_trigger_override": trigger_override,
                    "source": "callable",
                    "source_id": task_id,
                    "source_label": title,
                },
                on_chunk=_on_chunk,
                error_message_factory=stream_error_message,
            )

            response_text = result.response_text()

            iteration_limit_hit = result.iteration_limit_hit
            if iteration_limit_hit and response_text:
                response_text += (
                    "\n\n[Note: Spawned thread was stopped at iteration limit; "
                    "result may be incomplete.]"
                )
            elif iteration_limit_hit and not response_text:
                response_text = (
                    "[Spawned thread hit iteration limit without producing a response.]"
                )

            emitter.publish_completed(
                {"content": response_text, "callable_name": title}
            )
            return response_text or "[Spawned thread returned no content.]"

        except Exception as e:
            logger.error(
                f"spawn_thread dispatch failed for {child_thread_id}: {e}", exc_info=True
            )
            if req is not None:
                # The child's turn died before it could reply: tell the parent
                # now (inline to its wait, else a [NoReply] wake-up).
                try:
                    # fail_request keeps 400 characters on one line: the
                    # provider quote gives way so the hint survives the cut.
                    reason = summarize_failure(e, total_chars=370, joiner=" ")
                    tr.fail_request(req, f"initial message failed: {reason}", agent)
                except Exception:  # noqa: BLE001
                    logger.warning("spawn request failure notice failed", exc_info=True)
            try:
                emitter.publish_completed(
                    {
                        "error": True,
                        "error_message": summarize_failure(e),
                        "content": f"Task failed: {summarize_failure(e)}",
                        "callable_name": title,
                    }
                )
            except Exception:
                logger.warning("Failed to publish task-completed error event", exc_info=True)
            return f"[Error]: Initial message failed: {str(e)}"

    # The child's turn (inline, or on a worker that copies THIS context) crosses
    # stream_bridge.iter_agent_astream, whose _detached_langchain_run_context
    # keeps the child's graph run from leaking token events into the parent's
    # stream.
    # A spawn that waits registers its waiter before the child is dispatched,
    # so a reply landing at once is still handed inline.
    seconds = (
        tr.clamp_wait(wait_seconds, waiter_thread_id=parent_thread_id)
        if req is not None
        else 0.0
    )
    waiter = None
    if req is not None and parent_thread_id and seconds > 0:
        waiter = tr.begin_wait(req, parent_thread_id, agent)
    registered_wait = False
    try:
        if req is None or not parent_thread_id:
            return _run()

        try:
            threading.Thread(
                target=contextvars.copy_context().run,
                args=(_run,),
                name=f"NymeriaSpawnRequest-{req.id[-8:]}",
                daemon=True,
            ).start()
        except Exception:
            # Never dispatched: nothing owed, waited on, or nudged.
            tr.discard_request(req)
            raise
        receipt = tr.request_receipt(req)
        if waiter is None:
            return receipt
        if isinstance(waiter, str):
            return f"{receipt}\n\n{waiter}"
        # The parent is actively waiting: its /stop cascades into the child for
        # the duration of the wait (the callable-tool rule).
        try:
            agent.register_callable_invocation(parent_thread_id, child_thread_id)
            registered_wait = True
        except Exception:  # noqa: BLE001 - the cascade edge is best-effort
            logger.debug("spawn wait: invocation registration failed", exc_info=True)
        outcome = tr.finish_wait(req, waiter, seconds=seconds, agent=agent)
        return tr.waited_result(req, receipt, outcome)
    finally:
        if registered_wait and parent_thread_id:
            agent.unregister_callable_invocation(parent_thread_id, child_thread_id)


def _spawn_delivers_a_prompt(args: Dict[str, Any]) -> bool:
    """Only a spawn that delivers a first prompt can wait inline; a blank
    ``prompt`` delivers nothing, exactly as the tool body reads it."""
    return bool(str((args or {}).get("prompt") or "").strip())


def _spawn_inline_wait_timeout(args: Dict[str, Any]) -> Optional[float]:
    """SafeToolNode's per-call kill for a spawn that waits inline for the
    child's reply (``prompt=`` with ``wait_seconds``): the clamped wait plus a
    margin. Other spawns keep the node's default."""
    if not _spawn_delivers_a_prompt(args):
        return None
    from ..core.thread_requests import wait_kill_timeout

    return wait_kill_timeout((args or {}).get("wait_seconds"))


def _spawn_inline_wait_budget(args: Dict[str, Any]) -> Optional[float]:
    """The budget shown on the call's tool card when the spawn waits inline."""
    if not _spawn_delivers_a_prompt(args):
        return None
    from ..core.thread_requests import wait_display_budget

    return wait_display_budget((args or {}).get("wait_seconds"))


spawn_thread.metadata = {
    "inline_wait_timeout": _spawn_inline_wait_timeout,
    "inline_wait_budget": _spawn_inline_wait_budget,
}


# Kept as a named list for the category metadata mapping
# (metadata._CATEGORY_GROUPS) and existing imports; deliberately NOT
# registered as a catalog ToolGroup: spawn_thread was promoted into
# ``SEED_TOOLS`` (2026-08-30, per core-toolset-plan Section A), and the seed
# and catalog sets stay disjoint (see tools/__init__.py). One transient
# exception: an in-session ``reload_all`` keeps the pre-removal group in the
# reload-surviving registry (tools/registry.py #277), so seed and catalog
# briefly both carry spawn_thread until the next real restart; harmless, the
# catalog object wins the merge.
SPAWN_THREAD_TOOLS = [spawn_thread]
