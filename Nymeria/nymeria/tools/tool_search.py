"""Tool search, discovery, and per-thread binding for Nymeria.

``tool_search`` is intentionally search-only. ``tool_manage`` owns the
thread-binding mutations that used to live behind ``tool_search(action=...)``.

In dynamic-binding mode, enabling a tool with a TTL returns normal tool text;
the next model step resolves the updated tool set without a graph rebuild. In
legacy rebuild mode, the turn finishes the current graph invocation, rebuilds
a fresh graph, and resumes via an internal `tool_reload_resume` message. See
`core/agent.py::_do_tool_reload` for the legacy orchestration and
`docs/tools.md` for the full flow.
"""
from .registry import ToolGroup, register_tool_group

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Dict,
    List,
    Literal,
    Optional,
    Set,
    Tuple,
    Union,
)

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, InjectedToolCallId, tool
from langgraph.types import Command

from ..core.capability_usage import collect_stale_names, compute_prune_window
from ..core.time_utils import (
    TOOL_TTL_FORMAT_HINT,
    ensure_aware_utc,
    parse_tool_ttl,
    utc_now,
)
from ..core.tool_reload import should_emit_reload_command, tool_reload_command
from .utils import caller_role, get_thread_id, get_user_id

if TYPE_CHECKING:
    from ..core.thread_config import ExpiredToolEntry, TemporaryToolEntry, ThreadConfig

logger = logging.getLogger(__name__)


DEFAULT_TTL = "2h"
# Tools that reconfigure the agent's own capability or policy surface. Members
# must be bound to the thread to be callable: the by-name paths (`tool_invoke`,
# permissive direct unbound calls, `self_invoke_tool` and the `nym.tools.*`
# workflow verb) refuse them outright, so a turn cannot reach one by name
# without it first being part of the thread's tool set. Enforced in the one
# shared by-name gate, `core/tool_execution.py::by_name_gate_refusals`.
#
# `hook_config` is here because the lifecycle-hook store is the policy plane:
# `require_approval` and `block_if_matches` are the guardrails a user authors
# when they specifically do not trust the agent with some action, so reaching
# the tool that edits them without binding it is a disable-then-act route.
# Its read-only sibling `hook_info` is deliberately NOT here (its "test" action
# is a dry-run render that never fires a hook), because blocking a read-only
# tool from the deferred path costs capability and buys nothing.
#
# Note the bound: this closes the *unbound* call only. An agent on a thread
# that legitimately has `hook_config` bound can still edit hooks. Constraining
# that is the per-tool permission layer's job, and once tool dispatch is
# unified a user can also author a `require_approval` hook on `hook_config`
# itself and have it fire on every path.
PROTECTED_MANAGEMENT_TOOL_NAMES = frozenset(
    {
        "tool_search",
        "tool_manage",
        "skill_manage",
        "skill_write",
        "skill_edit",
        "manage_mcp",
        "api_discover",
        "http_request",
        "tool_create",
        "hook_config",
    }
)


@dataclass
class ToolBindingResult:
    ok: bool
    text: str
    reload_tools: List[str] = field(default_factory=list)
    ttl_key: str = DEFAULT_TTL
    ttl_seconds: Optional[int] = None
    cap_hit: bool = False
    source: str = "tool_search"
    skill_name: Optional[str] = None
    reason: Optional[str] = None


@dataclass
class _BindingDelta:
    """Outcome of classifying requested tools against current thread state."""

    newly_added: List[str]
    refreshed: List[str]
    promoted: List[str]
    already_default: List[str]
    already_permanent: List[str]
    un_disabled: List[str]
    new_enabled: Set[str]
    new_temporary: Dict[str, "TemporaryToolEntry"]
    new_disabled: Set[str]
    original_enabled: List[str]
    original_disabled: List[str]
    original_temporary: Dict[str, "TemporaryToolEntry"]
    prior_count: int
    new_count: int


@dataclass
class _ReloadDecision:
    """Per-turn reload accounting for a successful binding."""

    will_reload: bool
    cap_hit: bool
    reload_tools: List[str]
    current_reloads: int
    reload_cap: int


def _format_remaining(expires_at: datetime) -> str:
    from ..core.time_utils import format_remaining

    return format_remaining(expires_at)


def _short_desc(desc: str, max_len: int = 60) -> str:
    """Truncate a description to ~max_len chars, breaking on the last word
    boundary and appending an ellipsis. Avoids cutting mid-word or leaking
    embedded newlines into the status view."""
    if not desc:
        return ""
    # Collapse whitespace/newlines so truncated descriptions stay on one line.
    cleaned = " ".join(desc.split())
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[: max_len - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "…"


def _build_catalog() -> Dict[str, dict]:
    """Build a searchable catalog from ALL tools (core + optional + dynamic)."""
    from . import static_tool_catalog
    from .metadata import (
        CUSTOM_TOOL_METADATA,
        MCP_SERVER_TOOL_METADATA,
        get_all_tool_metadata,
    )

    catalog = {}

    all_tools = static_tool_catalog()

    for name, tool_obj in all_tools.items():
        meta = get_all_tool_metadata(name)
        desc = tool_obj.description or ""
        if meta and meta.description:
            desc = meta.description
        catalog[name] = {
            "name": name,
            "description": desc,
            "category": meta.category.value if meta else "unknown",
            "security_level": meta.security_level.value if meta else "moderate",
        }

    for registry in (MCP_SERVER_TOOL_METADATA, CUSTOM_TOOL_METADATA):
        for name, meta in registry.items():
            if name not in catalog:
                catalog[name] = {
                    "name": name,
                    "description": meta.description,
                    "category": meta.category.value,
                    "security_level": meta.security_level.value,
                }

    return catalog


def _build_discovery_catalog(user_role: str) -> Dict[str, dict]:
    """Build the catalog shown to a caller in search/category views."""
    from . import filter_discoverable_catalog_tool_names

    catalog = _build_catalog()
    visible = filter_discoverable_catalog_tool_names(catalog.keys(), user_role)
    return {name: entry for name, entry in catalog.items() if name in visible}


def _resolve_tool_object(name: str, agent) -> Optional[Any]:
    """Return the actual tool object that would be bound at graph-build time.

    Mirrors the resolution logic in agent._build_graph_with_prompt so that
    enable-time validation matches what the rebuild actually does. Returns
    None if the name is in the searchable catalog (metadata only) but has
    no live tool object (typically MCP server tools whose backing server
    is installed but disabled).
    """
    from . import static_tool_catalog

    all_tools_dict = static_tool_catalog()
    if name in all_tools_dict:
        return all_tools_dict[name]
    if agent is not None and getattr(agent, "tool_registry", None):
        return agent.tool_registry.get_tool(name)
    return None


def _format_unloadable_error(unloadable: List[str]) -> str:
    """Build a helpful error for tools that exist in the catalog but can't be bound."""
    mcp_servers = set()
    other = []
    for name in unloadable:
        if name.startswith("mcp__"):
            parts = name.split("__", 2)
            if len(parts) >= 2:
                mcp_servers.add(parts[1])
            else:
                other.append(name)
        else:
            other.append(name)
    lines = [
        f"[Error]: Cannot enable {len(unloadable)} tool(s); "
        "they appear in search results but their backing source is not active:"
    ]
    if mcp_servers:
        lines.append(
            f"  MCP server(s) installed but disabled: {', '.join(sorted(mcp_servers))}"
        )
        lines.append(
            "  Activate them via manage_mcp(action=\"install\", ...) or the "
            "Settings → MCP UI before retrying enable."
        )
    if other:
        lines.append(f"  Other unresolved: {', '.join(other)}")
    lines.append(f"  Names: {', '.join(unloadable)}")
    return "\n".join(lines)


def _get_thread_status(thread_id: str) -> Tuple[set, dict, set]:
    """Return (enabled_permanent, temporary_tools_map, disabled) for a thread."""
    from ..core.agent import get_current_agent

    agent = get_current_agent()
    if agent is None:
        return set(), {}, set()

    tc = agent.thread_config_manager.get_config(thread_id)
    if tc is None:
        return set(), {}, set()
    return set(tc.enabled_tools), dict(tc.temporary_tools), set(tc.disabled_tools)


def _render_result_schema(name: str, agent) -> str:
    """Render a search result's args schema line, or '' when unavailable.

    Resolves the live tool object (the search index holds no args schema) and
    renders it compactly for deferred use via ``tool_invoke``. Best-effort: any
    failure yields an empty string so the search result still renders.
    """
    try:
        from .schema_render import render_tool_args_schema

        tool_obj = _resolve_tool_object(name, agent)
        if tool_obj is None:
            return ""
        schema = render_tool_args_schema(tool_obj)
        if not schema:
            return ""
        return f"\n    Schema: {schema}"
    except Exception:  # noqa: BLE001 - schema rendering is optional enrichment
        logger.debug("Failed to render schema for %r", name, exc_info=True)
        return ""


def _search(
    query: str,
    category: str,
    thread_id: str,
    user_role: str = "user",
    *,
    top_k: int = 15,
    include_status: bool = True,
    include_schemas: bool = False,
) -> str:
    if not query and not category:
        return "[Error]: Provide a query, a category, or both."

    from ..core.agent import get_current_agent
    from ..core.tool_search_index import search_tools

    agent = get_current_agent()
    user_id = "default"
    try:
        if agent and thread_id:
            user_id = agent.accounts_repo.get_thread_owner(thread_id) or "default"
    except Exception:
        user_id = "default"

    response = search_tools(
        query,
        category=category,
        user_id=user_id,
        user_role=user_role,
        agent=agent,
        thread_id=thread_id,
        top_k=top_k,
        include_status=include_status,
    )

    if not response.results:
        if category:
            cat_key = category.lower().strip().replace("-", "_")
            try:
                from .metadata import get_all_categories

                known_categories = set(get_all_categories()) | {"callable"}
                if cat_key not in known_categories:
                    cats = ", ".join(sorted(known_categories))
                    return f"[No results]: Unknown category '{category}'. Available: {cats}"
            except Exception:
                logger.debug("Failed to inspect tool categories", exc_info=True)
        return f"[No results]: No tools matched '{query}'." + (
            f" (category filter: {category})" if category else ""
        )

    lines = [f"[Tool Search]: {len(response.results)} result(s)" + (
        f" in category '{category}'" if category else ""
    ) + f" ({response.mode})"]
    if response.warning:
        lines.append(f"[Warning]: {response.warning}")
    for c in response.results:
        status = ""
        # disabled_tools is authoritative — check it first so a disabled
        # tool with a preserved enabled/TTL entry doesn't get labeled ENABLED.
        if include_status and c.status:
            if c.status == "disabled":
                status = " [DISABLED]"
            elif c.status == "enabled_permanent":
                status = " [ENABLED permanent]"
            elif c.status.startswith("enabled_ttl:"):
                status = f" [ENABLED {c.status.split(':', 1)[1]}]"
            elif c.status == "default_enabled":
                # A default-bound tool is bound; without a marker it read as
                # unbound next to its [ENABLED] neighbours (#415, adjacent).
                status = " [ENABLED default]"
        lines.append(
            f"  {c.name} ({c.category}, {c.security_level}){status}"
            f"\n    {c.description}"
            + _server_line(c)
            + f"\n    Enable hint: {c.enable_hint}"
            + _auth_line(c)
            + (_render_result_schema(c.name, agent) if include_schemas else "")
        )

    if include_schemas:
        lines.append(
            "\n[Deferred vs bind]: run any result once via "
            "tool_invoke(name, arguments) without binding it (cache-safe); "
            "bind repeat-use tools first-class with tool_manage(action=\"enable\") "
            "(a bind misses the prompt cache and, depending on the LLM "
            "provider, may strip your earlier reasoning in this thread)."
        )

    return "\n".join(lines)


_AUTH_LINE_BY_STATUS = {
    "connected": "credential saved",
    "pending": "credential setup pending (user has not finished saving it)",
    "needs_setup": "no credential saved; request_credential or the credential-management kit sets one up",
    "optional": "works without a credential (optional override available)",
}

# MCP servers have no credential provider; their "auth" axis is really whether
# the server is configured and reachable, so the copy differs from the
# credential wording above.
_MCP_SETUP_LINE_BY_STATUS = {
    "connected": "server configured and ready",
    "needs_setup": "server needs configuration before its tools can run",
}


def _server_line(c: Any) -> str:
    """Render the origin-server provenance line for an MCP-server result."""
    if getattr(c, "tool_type", "") != "mcp_server":
        return ""
    server = getattr(c, "server_name", None) or getattr(c, "server_id", None)
    if not server:
        return ""
    return f"\n    Server: {server} (MCP)"


def _auth_line(c: Any) -> str:
    """Render the per-result credential / setup axis; absent = nothing needed."""
    status = getattr(c, "auth_status", None)
    if not status:
        return ""
    if getattr(c, "tool_type", "") == "mcp_server":
        detail = _MCP_SETUP_LINE_BY_STATUS.get(status, status)
        return f"\n    Setup: {status} ({detail})"
    detail = _AUTH_LINE_BY_STATUS.get(status, status)
    return f"\n    Auth: {c.auth_provider} {status} ({detail})"


def _validate_and_gate_tools(
    tool_names: List[str],
    *,
    strict: bool,
    user_role: str,
    agent: Any,
) -> Tuple[List[str], List[str], List[str], List[str], Optional[str]]:
    """Validate requested tool names and apply the admin/developer gates.

    Returns ``(valid, invalid, unloadable, warnings, gate_error_text)``. When
    ``gate_error_text`` is not None the caller must abort with that message
    (wrapped via the caller's ``_fail`` so the ttl/source/skill_name/reason
    fields are filled). On the success path ``valid`` is already filtered to the
    admin/developer-allowed subset, so ``len(valid)`` is the request total the
    result header reports.
    """
    from .metadata import get_all_tool_metadata, SecurityLevel
    from . import filter_admin_only_tools, filter_developer_only_tools

    catalog = _build_catalog()
    all_known = set(catalog.keys())
    valid: List[str] = []
    invalid: List[str] = []
    unloadable: List[str] = []
    warnings: List[str] = []

    for name in tool_names:
        # Step 1 — must appear in the searchable catalog or in the live registry.
        in_catalog = name in all_known
        in_registry = bool(
            agent.tool_registry and agent.tool_registry.get_tool(name)
        )
        if not (in_catalog or in_registry):
            invalid.append(name)
            continue
        # Step 2 — must actually resolve to a live tool object. Catches the
        # MCP-tool-with-disabled-server case where metadata is registered but
        # no tool object is bound (graph-build would silently drop it).
        if _resolve_tool_object(name, agent) is None:
            unloadable.append(name)
            continue
        valid.append(name)
        meta = get_all_tool_metadata(name)
        if meta and meta.security_level == SecurityLevel.SENSITIVE:
            warnings.append(f"'{name}' is SENSITIVE")

    if strict and (invalid or unloadable):
        lines = ["[Error]: Tool dependency validation failed; no tools were bound."]
        if invalid:
            lines.append(f"[Not found]: {', '.join(invalid)}")
        if unloadable:
            lines.append(_format_unloadable_error(unloadable))
        return valid, invalid, unloadable, warnings, "\n".join(lines)

    if not valid:
        # Surface unloadable details first (more actionable for the agent).
        if unloadable:
            err = _format_unloadable_error(unloadable)
            if invalid:
                err += f"\n[Not found]: {', '.join(invalid)}"
            return valid, invalid, unloadable, warnings, err
        return (
            valid,
            invalid,
            unloadable,
            warnings,
            f"[Error]: No valid tools to enable. Unknown: {', '.join(invalid)}",
        )

    # Admin-only gate. Mirror the REST gate at PATCH /threads/{id}/config —
    # without this, an agent could call tool_manage(action="enable",
    # tools=["reload_all"]) to escalate to admin-only tools that are
    # equivalent to authenticated RCE on the shared backend.
    allowed, blocked = filter_admin_only_tools(valid, user_role)
    if blocked:
        return (
            valid,
            invalid,
            unloadable,
            warnings,
            (
                f"[Error]: Admin-only tools cannot be enabled by this user: "
                f"{sorted(blocked)}. Ask an administrator to enable them on this "
                f"thread, or pick a non-admin alternative."
            ),
        )
    valid = [n for n in valid if n in allowed]

    # Developer-only diagnostics are kept in CATALOG_TOOLS for admin/test
    # validation, but regular users should neither discover nor bind them.
    allowed, blocked = filter_developer_only_tools(valid, user_role)
    if blocked:
        return (
            valid,
            invalid,
            unloadable,
            warnings,
            (
                f"[Error]: Developer-only diagnostic tools cannot be enabled "
                f"by this user: {sorted(blocked)}."
            ),
        )
    valid = [n for n in valid if n in allowed]

    return valid, invalid, unloadable, warnings, None


def _classify_bindings(
    valid: List[str],
    tc: "ThreadConfig",
    default_bound: Set[str],
    ttl_seconds: Optional[int],
    *,
    source: str = "tool_search",
    skill_name: Optional[str] = None,
) -> _BindingDelta:
    """Classify each valid tool into the binding-delta buckets.

    Pure given its inputs: it builds local ``new_*`` sets from ``tc``'s current
    state without mutating ``tc`` (the caller writes ``tc`` and saves it, and
    rolls back from the ``original_*`` snapshots carried in the delta).

    ``source``/``skill_name`` are stamped on every TTL entry this call writes
    or refreshes (provenance for the expiry notice and the unbound-call
    refusal): only kit activations pass ``skill_name``, so it is the ``kit``
    field as-is, and a later direct refresh overwrites both.
    """
    from ..core.thread_config import TemporaryToolEntry

    def _ttl_entry(enabled_at=None) -> TemporaryToolEntry:
        expires_at = utc_now() + timedelta(seconds=ttl_seconds or 0)
        kwargs = {"expires_at": expires_at, "source": source, "kit": skill_name}
        if enabled_at is not None:
            kwargs["enabled_at"] = enabled_at
        return TemporaryToolEntry(**kwargs)

    newly_added: List[str] = []       # new binding written to enabled_tools/temporary_tools
    refreshed: List[str] = []         # TTL'd tool whose expires_at was pushed out
    promoted: List[str] = []          # moved from temporary_tools to enabled_tools
    already_default: List[str] = []   # already in default-bound set — no write
    already_permanent: List[str] = [] # already in tc.enabled_tools — no write
    un_disabled: List[str] = []       # removed from tc.disabled_tools

    original_enabled = list(tc.enabled_tools)
    original_disabled = list(tc.disabled_tools)
    original_temporary = dict(tc.temporary_tools)

    new_enabled = set(tc.enabled_tools)
    new_temporary = dict(tc.temporary_tools)
    new_disabled = set(tc.disabled_tools)

    for name in valid:
        was_disabled = name in new_disabled
        if was_disabled:
            new_disabled.discard(name)

        in_enabled = name in new_enabled
        in_default = name in default_bound
        in_temporary = name in new_temporary

        # -- Un-disable path --
        # Un-disabling is the primary action when the tool was filtered out
        # by tc.disabled_tools. Since disable is non-destructive (it only
        # adds to disabled_tools without touching enabled_tools/temporary_tools),
        # un-disable should restore preserved state AS-IS; the requested `ttl`
        # must NOT bleed into this path and overwrite a preserved permanent or
        # TTL entry. Mixed-batch example: enable([hello_test, memory_clear_all],
        # ttl="never") where hello_test is a TTL-to-permanent promotion and
        # memory_clear_all is a disabled-with-preserved-TTL: the "never" was
        # intended for hello_test, so memory_clear_all's 18m TTL must survive intact.
        #
        # Only write fresh state when there's genuinely nothing to restore:
        # no default binding, no permanent entry, no TTL entry. Expired TTL
        # entries left in temporary_tools get cleaned up by the graph-build
        # lazy-eviction; if that leaves the tool unbound, the user can call
        # enable again with an explicit TTL.
        if was_disabled:
            un_disabled.append(name)
            has_preserved = in_enabled or in_temporary
            if not in_default and not has_preserved:
                if ttl_seconds is None:
                    new_enabled.add(name)
                else:
                    new_temporary[name] = _ttl_entry()
            continue

        # -- Not disabled: priority-ordered classification --
        # (1) explicitly persisted permanent wins — even if the tool is ALSO
        #     in default_bound. Matches what `status` shows the user.
        if in_enabled:
            already_permanent.append(name)
            continue

        # (2) part of the thread's default-bound set — no write needed,
        #     adding to enabled_tools would be redundant clutter. (This is the
        #     same default-bound set the disable guard below protects, so
        #     enable and disable agree on what "default" means for the thread.)
        if in_default:
            already_default.append(name)
            continue

        # (3) already has a TTL — refresh the expiry, or promote to permanent.
        if in_temporary:
            if ttl_seconds is None:
                del new_temporary[name]
                new_enabled.add(name)
                promoted.append(name)
            else:
                new_temporary[name] = _ttl_entry(
                    enabled_at=new_temporary[name].enabled_at
                )
                refreshed.append(name)
            continue

        # (4) genuinely new.
        if ttl_seconds is None:
            new_enabled.add(name)
        else:
            new_temporary[name] = _ttl_entry()
        newly_added.append(name)

    # Bound-list anchoring for the model. In dynamic-binding mode the model
    # has no "tool list changed" sentinel and can fall into a wrong inference
    # like "the tool's in my list now, so I must have had it earlier." Giving
    # it concrete before/after counts in the result text makes the state
    # change unambiguous. Computed against the same union graph-build uses:
    # (default-bound ∪ enabled ∪ live-temporary) − disabled.
    live_temp_before = {n for n in original_temporary}
    live_temp_after = {n for n in new_temporary}
    prior_bound_names = (default_bound | set(original_enabled) | live_temp_before) - set(original_disabled)
    new_bound_names = (default_bound | new_enabled | live_temp_after) - new_disabled
    prior_count = len(prior_bound_names)
    new_count = len(new_bound_names)

    return _BindingDelta(
        newly_added=newly_added,
        refreshed=refreshed,
        promoted=promoted,
        already_default=already_default,
        already_permanent=already_permanent,
        un_disabled=un_disabled,
        new_enabled=new_enabled,
        new_temporary=new_temporary,
        new_disabled=new_disabled,
        original_enabled=original_enabled,
        original_disabled=original_disabled,
        original_temporary=original_temporary,
        prior_count=prior_count,
        new_count=new_count,
    )


def _format_binding_result(
    *,
    binding: _BindingDelta,
    reload: _ReloadDecision,
    valid: List[str],
    invalid: List[str],
    unloadable: List[str],
    warnings: List[str],
    ttl_key: str,
    ttl_seconds: Optional[int],
    credential_nudges: Optional[List[str]] = None,
    lapsed: Optional[Dict[str, "ExpiredToolEntry"]] = None,
) -> str:
    """Render the agent-facing success text for a completed binding.

    ``lapsed`` maps a requested name to the ``ExpiredToolEntry`` the bind
    found (and cleared) for it: the dynamic notice uses it to say a tool was
    RE-BOUND after a TTL lapse rather than new to the thread (#415).
    """
    newly_added = binding.newly_added
    refreshed = binding.refreshed
    promoted = binding.promoted
    already_default = binding.already_default
    already_permanent = binding.already_permanent
    un_disabled = binding.un_disabled
    prior_count = binding.prior_count
    new_count = binding.new_count
    will_reload = reload.will_reload
    cap_hit = reload.cap_hit
    reload_tools = reload.reload_tools
    current_reloads = reload.current_reloads
    reload_cap = reload.reload_cap

    ttl_desc = "permanent" if ttl_seconds is None else ttl_key

    total_requested = len(valid)
    change_count = len(newly_added) + len(refreshed) + len(promoted) + len(un_disabled)
    noop_count = max(0, total_requested - change_count)
    header = (
        f"[Success]: {total_requested} requested. "
        f"{len(newly_added)} newly loaded, "
        f"{len(refreshed)} TTL refreshed, "
        f"{len(promoted)} promoted, "
        f"{len(un_disabled)} un-disabled, "
        f"{noop_count} no-op "
        f"(TTL for new/refreshed: {ttl_desc})"
    )
    lines = [header]
    if newly_added:
        lines.append(f"  Newly loaded: {', '.join(sorted(newly_added))}")
    if refreshed:
        lines.append(f"  TTL refreshed: {', '.join(sorted(refreshed))}")
    if promoted:
        lines.append(f"  Promoted to permanent: {', '.join(sorted(promoted))}")
    if un_disabled:
        lines.append(f"  Un-disabled (removed from disabled list): {', '.join(sorted(un_disabled))}")
    if already_default:
        lines.append(f"  Already bound (default set, no change): {', '.join(sorted(already_default))}")
    if already_permanent:
        lines.append(f"  Already permanent (no change): {', '.join(sorted(already_permanent))}")
    if warnings:
        lines.append(f"[Warning]: {'; '.join(warnings)}")
    for nudge in credential_nudges or []:
        lines.append(nudge)
    if invalid:
        lines.append(f"[Not found]: {', '.join(invalid)}")
    if unloadable:
        lines.append(f"[Unloadable]: {_format_unloadable_error(unloadable)}")
    lines.append("")
    if will_reload:
        lines.append(
            "[Tool reload queued - STOP NOW]\n"
            "The newly-loaded tools are NOT bound to the model in this "
            "iteration. Do not write a final answer, do not explain the "
            "enablement to the user, and do not call another tool now. This "
            "graph invocation is ending after this tool result so the system "
            "can rebuild the tool list. The system will automatically prompt "
            "you again with tool_reload_resume after the tools are bound; "
            "continue the user's task and call the new tools only after that "
            "automatic resume."
        )
    elif reload_tools and not cap_hit:
        # Dynamic-binding mode: the model node will rebind on its next step,
        # and SafeToolNode can resolve post-build tools before dispatch. The
        # history is per tool (#415): a tool re-bound after a TTL lapse or a
        # disable WAS available in earlier turns, and the old batch-wide
        # "earlier turns never had these, trust this over your memory" copy
        # made the model disown work it had done with them.
        delta = new_count - prior_count
        lines.append(
            "[Tools bound; callable on the next model step]\n"
            + _binding_history_lines(reload_tools, un_disabled, lapsed or {})
            + f"Your bound list: {prior_count} → {new_count} tool(s)"
            + (f" (+{delta} new binding)." if delta > 0 else ".")
            + " Callable immediately after this tool result, without a graph "
            "rebuild or resume; no further enable is needed."
        )
    elif reload_tools and cap_hit:
        lines.append(
            f"[Reload cap hit]: this turn has already triggered "
            f"{current_reloads}/{reload_cap} in-turn graph rebuilds. The new "
            "binding was persisted to this thread's config, but will NOT be "
            "bound to the model until the next user message. Do not attempt "
            "to call the newly-enabled tool(s) in this turn; answer only with "
            "that limitation if a response is needed."
        )
    else:
        lines.append("No binding changes; nothing to reload.")
    return "\n".join(lines)


def _lapse_detail(record: "ExpiredToolEntry") -> str:
    """``"lapsed at 05:00 PM, Skill Kit web's 2h window"`` for one expiry record
    (the clock and window helpers are the expiry notice's, so the two agree)."""
    from ..core.agent_tools import expiry_clock, expiry_ttl_text

    detail = f"lapsed at {expiry_clock(record.expired_at)}"
    ttl = expiry_ttl_text(record)
    kit = record.kit
    if kit:
        detail += f", Skill Kit {kit}'s {ttl + ' ' if ttl else ''}window"
    elif ttl:
        detail += f", {ttl} window"
    return detail


def _binding_history_lines(
    reload_tools: List[str], un_disabled: List[str], lapsed: Dict[str, "ExpiredToolEntry"]
) -> str:
    """One line per history group for the tools a dynamic bind just added:
    re-bound after a TTL lapse (earlier turns had them), re-enabled AND
    re-bound (disabled here, then lapsed: earlier turns had them only until
    the disable), re-enabled (they sat in this thread's disabled list), new
    to the thread (never bound here). Only the last group may say earlier
    turns did not have the tool."""
    disabled_then_lapsed = sorted(n for n in un_disabled if n in lapsed)
    relapsed = sorted(n for n in reload_tools if n in lapsed and n not in un_disabled)
    re_enabled = sorted(n for n in un_disabled if n not in lapsed)
    fresh = sorted(n for n in reload_tools if n not in lapsed and n not in un_disabled)

    def _it(names: List[str]) -> str:
        return "it" if len(names) == 1 else "them"

    out = ""
    if relapsed:
        named = ", ".join(f"{n} ({_lapse_detail(lapsed[n])})" for n in relapsed)
        out += (
            f"Re-bound after a TTL lapse: {named}; earlier turns had "
            f"{_it(relapsed)} until then.\n"
        )
    if disabled_then_lapsed:
        named = ", ".join(
            f"{n} ({_lapse_detail(lapsed[n])})" for n in disabled_then_lapsed
        )
        out += (
            f"Re-enabled and re-bound after a TTL lapse: {named}; "
            f"{_it(disabled_then_lapsed)} sat in this thread's disabled list "
            f"before the lapse, so earlier turns had {_it(disabled_then_lapsed)} "
            "only until the disable.\n"
        )
    if re_enabled:
        out += (
            f"Re-enabled: {', '.join(re_enabled)} (was in this thread's disabled "
            f"list, so recent turns could not call {_it(re_enabled)}).\n"
        )
    if fresh:
        out += (
            f"New to this thread: {', '.join(fresh)} (not in its tool list before "
            f"this call; earlier turns did not have {_it(fresh)}).\n"
        )
    return out


def _credential_nudges(tool_names: List[str], user_id: str) -> List[str]:
    """One line per provider whose newly-available tools lack a usable credential.

    Consumes the credential-spec registry (dev-todo #8): tools with no
    provider spec need no credential and produce nothing; "connected"
    providers are suppressed (the nudge would be noise). Best-effort: any
    failure nudges nothing rather than breaking the enable.
    """
    if not tool_names:
        return []
    try:
        from .credential_registry import (
            provider_credential_status_map,
            spec_for_tool,
            variant_specs,
        )

        specs = []
        claimed: set[str] = set()
        for name in tool_names:
            spec = spec_for_tool(name)
            if spec is None or spec.provider in claimed:
                continue
            claimed.add(spec.provider)
            specs.append(spec)
        seen = provider_credential_status_map(specs, user_id)
        # Tools that pick their account per call (binance_*: live, demo,
        # testnet) are usable once ANY of the accounts is connected, so an
        # unset base account is named alongside the ones that are ready.
        variants = {spec.provider: variant_specs(spec) for spec in specs}
        variant_status = provider_credential_status_map(
            [variant for group in variants.values() for variant in group], user_id
        )
        lines = []
        for provider, status in sorted(seen.items()):
            if status == "connected":
                continue
            ready = [
                f'"{variant.provider}"'
                for variant in variants.get(provider, ())
                if variant_status.get(variant.provider) == "connected"
            ]
            if ready:
                detail = (
                    f"no credential saved for this account, but {', '.join(ready)} "
                    f"{'is' if len(ready) == 1 else 'are'} connected and these tools "
                    "choose the account per call"
                )
            elif status == "pending":
                detail = (
                    "a credential setup is pending; the user has not finished "
                    "saving it (auth_inspect shows it)"
                )
            elif status == "optional":
                detail = "works without a credential; an optional override can be saved"
            else:
                detail = (
                    "no credential saved; before relying on these tools, set one "
                    'up with the credential-management kit (request_credential, '
                    "or auth_write for a user-pasted key)"
                )
                others = [f'"{variant.provider}"' for variant in variants.get(provider, ())]
                if others:
                    detail += (
                        f". The same tools also work with provider {' or '.join(others)} "
                        "(chosen per call), so one of those can be set up instead"
                    )
            lines.append(f"[Credential]: provider \"{provider}\": {detail}.")
        return lines
    except Exception:
        logger.debug("credential nudge computation failed", exc_info=True)
        return []


def _default_bound_tools_for_user(agent: Any, user_id: str) -> Set[str]:
    """The thread's *actual* default-bound tool set for ``user_id``, unfiltered.

    A user profile can override SEED_TOOLS via
    ``profile.tool_preferences.default_thread_tools`` (a curated subset), and
    graph-build uses that subset, not SEED_TOOLS, to decide which tools to bind
    by default. Classifying against SEED_TOOLS silently misclassifies any tool
    that lives in SEED_TOOLS but is absent from ``default_thread_tools`` (e.g.
    ``rag_search``, or ``tool_invoke`` on an account whose curated list
    predates it): the classifier thinks it is already bound, drops it into the
    no-op bucket, and never actually adds it anywhere, so the tool vanishes.
    Using the same source of truth as graph-build
    (``agent.py::_build_graph_with_prompt``) keeps classification honest.

    No role gates are applied: this is the classification source
    ``bind_tools_for_thread`` and ``thread_tool_reachability`` diff against.
    ``_default_bound_tools`` below is the role-filtered *view* of the same set.
    """
    from . import resolve_default_tool_names

    try:
        profile = agent.profile_manager.get_profile(user_id or "default")
        default_tools_pref = profile.tool_preferences.default_thread_tools
    except Exception:
        default_tools_pref = None
    return set(resolve_default_tool_names(default_tools_pref))


def thread_tool_reachability(
    name: str, thread_id: str, user_id: str
) -> Literal["bound", "disabled", "unbound"]:
    """Whether ``name`` is callable on this thread: 'bound', 'disabled', or 'unbound'.

    Resolves from the SAME thread-config source ``bind_tools_for_thread`` diffs
    against: (default-bound ∪ enabled_tools ∪ live temporary_tools) −
    disabled_tools. Deliberately NOT from the built tool list: graph build
    strips ``tool_invoke`` from the bound schema in permissive dynamic mode
    (``agent_graph.py``), so the built list understates reachability there
    (backlog #170, Gap 1b). Expired TTL entries count as unbound, matching the
    lazy-eviction semantics the enable path uses.

    'disabled' wins over everything (``disabled_tools`` is authoritative at
    graph build). Strictly read-only: an expired TTL entry counts as unbound
    WITHOUT being evicted here (graph build and the enable path own eviction,
    and a query must not bump ``tc.updated_at``). Role gates are NOT applied
    (graph build applies them separately); a caller resolving a role-gated
    name must gate on top. Returns 'unbound' on any resolution failure,
    including no active agent, so callers act conservatively.
    """
    from ..core.agent import get_current_agent

    agent = get_current_agent()
    if agent is None:
        return "unbound"
    try:
        tc = agent.thread_config_manager.get_config(thread_id)
    except Exception:
        logger.debug("thread_tool_reachability: config read failed", exc_info=True)
        return "unbound"

    if tc is not None and name in (tc.disabled_tools or []):
        return "disabled"
    if name in _default_bound_tools_for_user(agent, user_id):
        return "bound"
    if tc is None:
        return "unbound"
    if name in (tc.enabled_tools or []):
        return "bound"
    entry = (tc.temporary_tools or {}).get(name)
    if entry is not None and ensure_aware_utc(entry.expires_at) > utc_now():
        return "bound"
    return "unbound"


def bind_tools_for_thread(
    tool_names: List[str],
    category: str,
    thread_id: str,
    user_id: str,
    ttl: str = DEFAULT_TTL,
    *,
    strict: bool = False,
    source: str = "tool_search",
    skill_name: Optional[str] = None,
    reason: Optional[str] = None,
) -> ToolBindingResult:
    """Validate and bind tools for a thread.

    ``strict=True`` is used by Skill Kits: any invalid, unloadable, or
    admin-blocked dependency aborts before the thread config is mutated.
    ``strict=False`` preserves tool_search's partial-success behavior for
    invalid names mixed into an otherwise valid enable request.
    """
    from ..core.agent import get_current_agent
    from ..core.thread_config import ThreadConfig
    from .metadata import ToolCategory

    def _fail(
        text: str,
        *,
        ttl_key: str = DEFAULT_TTL,
        ttl_seconds: Optional[int] = None,
    ) -> ToolBindingResult:
        return ToolBindingResult(
            ok=False,
            text=text,
            ttl_key=ttl_key,
            ttl_seconds=ttl_seconds,
            source=source,
            skill_name=skill_name,
            reason=reason,
        )

    agent = get_current_agent()
    if agent is None:
        return _fail("[Error]: No active agent. Cannot modify thread config.")

    user_role = caller_role(user_id, agent=agent)

    ttl_value = DEFAULT_TTL if ttl is None else ttl
    try:
        ttl_key, ttl_seconds = parse_tool_ttl(ttl_value)
    except ValueError as exc:
        return _fail(f"[Error]: {exc}")

    if category and not tool_names:
        cat_key = category.lower().strip().replace("-", "_")
        try:
            ToolCategory(cat_key)
        except ValueError:
            from .metadata import get_all_categories
            cats = ", ".join(get_all_categories())
            return _fail(
                f"[Error]: Unknown category '{category}'. Available: {cats}",
                ttl_key=ttl_key,
                ttl_seconds=ttl_seconds,
            )

        catalog = _build_discovery_catalog(user_role)
        tool_names = [c["name"] for c in catalog.values() if c["category"] == cat_key]
        if not tool_names:
            return _fail(
                f"[Error]: No tools in category '{category}'.",
                ttl_key=ttl_key,
                ttl_seconds=ttl_seconds,
            )

    if not tool_names:
        return _fail(
            "[Error]: Provide tool names via 'tools' or a category via 'category'.",
            ttl_key=ttl_key,
            ttl_seconds=ttl_seconds,
        )

    valid, invalid, unloadable, warnings, gate_error = _validate_and_gate_tools(
        tool_names, strict=strict, user_role=user_role, agent=agent
    )
    if gate_error is not None:
        return _fail(gate_error, ttl_key=ttl_key, ttl_seconds=ttl_seconds)

    tc = agent.thread_config_manager.get_config(thread_id)
    if tc is None:
        tc = ThreadConfig(thread_id=thread_id)
    elif hasattr(agent, "_resolve_temporary_tools"):
        # Expired TTL entries must not make enable look like a refresh-only
        # no-op. Evict them before classifying requested names.
        agent._resolve_temporary_tools(tc)

    # The thread's *actual* default-bound tool set (see the helper's docstring
    # for why classifying against raw SEED_TOOLS silently loses tools).
    default_bound = _default_bound_tools_for_user(agent, user_id)

    delta = _classify_bindings(
        valid, tc, default_bound, ttl_seconds, source=source, skill_name=skill_name
    )

    tc.enabled_tools = sorted(delta.new_enabled)
    tc.disabled_tools = sorted(delta.new_disabled)
    tc.temporary_tools = delta.new_temporary
    # A bound tool has no lapse to report: its expiry record (the notice and
    # refusal source) goes with the bind, whatever path bound it. Read first:
    # the result text says "re-bound after a lapse" from it (#415), and in
    # dynamic mode an eviction in this same step leaves the mid-turn notice
    # nothing, so the bind result may be the only place the lapse is named.
    original_expired = dict(getattr(tc, "expired_tools", None) or {})
    lapsed = {name: rec for name, rec in original_expired.items() if name in valid}
    tc.expired_tools = {
        name: rec for name, rec in original_expired.items() if name not in valid
    }

    if not agent.thread_config_manager.save_config(tc):
        tc.enabled_tools = delta.original_enabled
        tc.disabled_tools = delta.original_disabled
        tc.temporary_tools = delta.original_temporary
        tc.expired_tools = original_expired
        return _fail(
            "[Error]: Failed to save thread config.",
            ttl_key=ttl_key,
            ttl_seconds=ttl_seconds,
        )

    if hasattr(agent, "invalidate_thread_config_cache"):
        agent.invalidate_thread_config_cache(thread_id)

    # An in-turn reload is needed when we added a genuinely new binding —
    # that's newly_added (optional tools new to the graph) OR un_disabled
    # (tools that were previously filtered out by tc.disabled_tools, now
    # un-filtered so they'll be bound on rebuild).
    reload_tools = sorted(set(delta.newly_added) | set(delta.un_disabled))

    needs_legacy_reload = bool(reload_tools) and should_emit_reload_command(
        reload_tools or [],
        thread_id=thread_id,
    )
    # The reload cap only applies to the legacy rebuild/resume path. Dynamic
    # binding returns ordinary tool text and lets the next model step resolve
    # the updated tool set without touching _pending_tool_reload.
    reload_cap = getattr(agent, "MAX_TOOL_RELOADS_PER_TURN", 1)
    current_reloads = getattr(agent, "_turn_reload_count", {}).get(thread_id, 0)
    cap_hit = needs_legacy_reload and current_reloads >= reload_cap
    will_reload = needs_legacy_reload and not cap_hit
    if will_reload:
        if not hasattr(agent, "_pending_tool_reload"):
            agent._pending_tool_reload = {}
        agent._pending_tool_reload[thread_id] = {
            "new_tools": reload_tools,
            "ttl": ttl_key,
            "ttl_seconds": ttl_seconds,
            "source": source,
            "skill_name": skill_name,
            "reason": reason,
        }

    result_text = _format_binding_result(
        binding=delta,
        reload=_ReloadDecision(
            will_reload=will_reload,
            cap_hit=cap_hit,
            reload_tools=reload_tools,
            current_reloads=current_reloads,
            reload_cap=reload_cap,
        ),
        valid=valid,
        invalid=invalid,
        unloadable=unloadable,
        warnings=warnings,
        ttl_key=ttl_key,
        ttl_seconds=ttl_seconds,
        lapsed=lapsed,
        credential_nudges=_credential_nudges(
            sorted(set(delta.newly_added) | set(delta.un_disabled)), user_id
        ),
    )

    return ToolBindingResult(
        ok=True,
        text=result_text,
        reload_tools=reload_tools,
        ttl_key=ttl_key,
        ttl_seconds=ttl_seconds,
        cap_hit=bool(cap_hit),
        source=source,
        skill_name=skill_name,
        reason=reason,
    )


def _enable(
    tool_names: List[str],
    category: str,
    thread_id: str,
    user_id: str,
    ttl: str = DEFAULT_TTL,
    tool_call_id: Optional[str] = None,
    *,
    source: str = "tool_search",
    skill_name: Optional[str] = None,
    reason: Optional[str] = None,
) -> Union[str, Command]:
    """Enable tools for a thread. Returns a string for no-op / refresh-only
    cases and for dynamic-binding mode, or a Command(goto=END) in legacy
    rebuild mode when a genuinely new tool was added.
    """
    binding = bind_tools_for_thread(
        tool_names,
        category,
        thread_id,
        user_id,
        ttl=ttl,
        strict=False,
        source=source,
        skill_name=skill_name,
        reason=reason,
    )

    # Legacy rebuild mode ends the graph after this tool result so the
    # astream()/chat() reload hook can rebuild. Dynamic-binding mode skips
    # Command(goto=END); the next model step resolves the updated tools.
    if (
        binding.reload_tools
        and tool_call_id
        and not binding.cap_hit
        and should_emit_reload_command(binding.reload_tools, thread_id=thread_id)
    ):
        return tool_reload_command(binding.text, tool_call_id)
    return binding.text


def _disable(tool_names: List[str], thread_id: str, force: bool = False) -> str:
    from ..core.agent import get_current_agent
    from . import CATALOG_TOOLS, resolve_default_tool_names

    agent = get_current_agent()
    if agent is None:
        return "[Error]: No active agent. Cannot modify thread config."

    if not tool_names:
        return "[Error]: Provide tool names to disable via the 'tools' parameter."

    catalog = _build_catalog()
    all_known = set(CATALOG_TOOLS.keys()) | set(catalog.keys())
    valid = [n for n in tool_names if n in all_known]
    invalid = [n for n in tool_names if n not in all_known]

    if not valid:
        return f"[Error]: No valid tools to disable. Unknown: {', '.join(invalid)}"

    # Guard against accidental lockout from the thread's default tools.
    # Disabling bash_execute, file_read, tool_search, etc. can cripple the
    # thread. Require an explicit force=True opt-in, but still proceed with
    # the rest (partial success), so mixed batches don't have their unguarded
    # portion blocked just because a protected name snuck in. The agent can
    # retry the refused subset with force=True.
    #
    # The protected set is the thread's ACTUAL default-bound tools (the owner's
    # default_thread_tools, or the seed set when uninitialized): the same
    # source graph-build uses, not the raw SEED_TOOLS list. Using SEED_TOOLS
    # would over-protect seed tools the user demoted out of their defaults (not
    # even bound to the thread) and under-protect optional tools the user
    # promoted in and now relies on.
    try:
        owner_id = agent.accounts_repo.get_thread_owner(thread_id) or "default"
        owner_default = (
            agent.profile_manager.get_profile(owner_id).tool_preferences.default_thread_tools
        )
    except Exception:
        owner_default = None
    protected_names = set(resolve_default_tool_names(owner_default))
    protected_targets = [n for n in valid if n in protected_names]
    other_targets = [n for n in valid if n not in protected_names]

    if protected_targets and not force:
        refused_protected = protected_targets
        targets = other_targets
    else:
        refused_protected = []
        targets = valid

    # All targets were protected with no force, nothing left to do.
    if not targets:
        return (
            f"[Error]: Refusing to disable default tool(s) without force=True: "
            f"{', '.join(sorted(refused_protected))}.\n"
            "These are the thread's default tools (shell access, file I/O, "
            "memory, tool discovery, etc.) and disabling them can severely "
            "limit the agent's ability to recover.\n"
            "If you're certain, retry with force=True."
        )

    tc = agent.thread_config_manager.get_config(thread_id)
    if tc is None:
        from ..core.thread_config import ThreadConfig
        tc = ThreadConfig(thread_id=thread_id)

    # disabled_tools is authoritative in graph-build (it filters both the
    # default set AND the extras from enabled_tools/temporary_tools). We
    # only add to disabled_tools here — NOT remove from enabled_tools or
    # temporary_tools — so that a subsequent un-disable can restore the
    # tool's original permanent/TTL state. Otherwise a disable→enable
    # round-trip silently drops the permanent flag and any TTL remaining,
    # and the tool comes back either plain-default or re-classified.
    new_disabled = set(tc.disabled_tools) | set(targets)
    tc.disabled_tools = sorted(new_disabled)
    # enabled_tools / temporary_tools intentionally preserved.

    if not agent.thread_config_manager.save_config(tc):
        return "[Error]: Failed to save thread config."

    agent.invalidate_thread_config_cache(thread_id)

    forced_protected = [n for n in targets if n in protected_names]
    lines = [f"[Success]: Disabled {len(targets)} tool(s): {', '.join(sorted(targets))}"]
    from .metadata import capability_loss_warning

    lost = capability_loss_warning(targets)
    if lost:
        lines.append(f"[Warning]: {lost}")
    if forced_protected:
        lines.append(
            f"[Warning]: {len(forced_protected)} default tool(s) disabled (force=True): "
            f"{', '.join(sorted(forced_protected))}. "
            "Re-enable with tool_manage(action=\"enable\", ...) if you need them."
        )
    if refused_protected:
        lines.append(
            f"[Refused]: {len(refused_protected)} default tool(s) not disabled "
            f"(force=False): {', '.join(sorted(refused_protected))}. "
            "Retry just this subset with force=True if disabling them is "
            "actually what you want."
        )
    if invalid:
        lines.append(f"[Not found]: {', '.join(invalid)}")
    lines.append("")
    lines.append(
        "Disabled tools will be UNBOUND from the model starting with the next "
        "agent step (graph rebuild happens before the next turn). They remain "
        "callable for the rest of this turn's current invocation."
    )
    return "\n".join(lines)


def _list_categories(user_role: str = "user") -> str:
    catalog = _build_discovery_catalog(user_role)
    cat_counts: Dict[str, List[str]] = {}
    for c in catalog.values():
        cat_counts.setdefault(c["category"], []).append(c["name"])

    if not cat_counts:
        return "[Tool Categories]: No optional tool categories found."

    lines = [f"[Tool Categories]: {len(cat_counts)} categories with optional tools"]
    for cat_name in sorted(cat_counts.keys()):
        tools = sorted(cat_counts[cat_name])
        preview = ", ".join(tools[:4])
        if len(tools) > 4:
            preview += ", ..."
        lines.append(f"  {cat_name} ({len(tools)} tools): {preview}")

    return "\n".join(lines)


def _status(thread_id: str) -> str:
    enabled_perm, temp_map, disabled = _get_thread_status(thread_id)
    catalog = _build_catalog()

    # disabled_tools is authoritative — a tool in both enabled_tools (or
    # temporary_tools) AND disabled_tools is currently unbound. Filter it
    # out of the enabled sections so the same tool doesn't appear in two
    # places, and surface the preserved state in the Disabled section
    # instead so the user still knows what will restore on un-disable.
    visible_enabled_perm = enabled_perm - disabled
    visible_temp_map = {k: v for k, v in temp_map.items() if k not in disabled}

    lines = ["[Thread Tool Status]"]

    if visible_enabled_perm:
        lines.append(f"\nEnabled (permanent) ({len(visible_enabled_perm)}):")
        for name in sorted(visible_enabled_perm):
            c = catalog.get(name, {})
            desc = _short_desc(c.get("description", ""))
            cat = c.get("category", "unknown")
            lines.append(f"  {name} ({cat}): {desc}")

    if visible_temp_map:
        lines.append(f"\nEnabled (TTL) ({len(visible_temp_map)}):")
        for name in sorted(visible_temp_map):
            entry = visible_temp_map[name]
            c = catalog.get(name, {})
            desc = _short_desc(c.get("description", ""))
            cat = c.get("category", "unknown")
            remaining = _format_remaining(entry.expires_at)
            lines.append(f"  {name} ({cat}, {remaining}): {desc}")

    if not visible_enabled_perm and not visible_temp_map:
        lines.append("\nNo optional tools enabled for this thread.")

    if disabled:
        lines.append(f"\nDisabled ({len(disabled)}):")
        for name in sorted(disabled):
            # Annotate preserved state so the user can see which disabled
            # tools will round-trip back to permanent/TTL on un-disable.
            if name in enabled_perm:
                lines.append(f"  {name} (preserved: permanent)")
            elif name in temp_map:
                remaining = _format_remaining(temp_map[name].expires_at)
                lines.append(f"  {name} (preserved: {remaining})")
            else:
                lines.append(f"  {name}")

    return "\n".join(lines)


def _default_bound_tools(agent: Any, user_id: str) -> set[str]:
    """Role-filtered view of ``_default_bound_tools_for_user`` (prune's view)."""
    from . import filter_admin_only_tools, filter_developer_only_tools

    names = _default_bound_tools_for_user(agent, user_id)
    try:
        user = agent.accounts_repo.get_user_by_id(user_id) if user_id else None
        role = user.role if user else "user"
        names, _ = filter_admin_only_tools(names, role)
        names, _ = filter_developer_only_tools(names, role)
    except Exception:
        logger.debug("Failed to filter default tools for user role", exc_info=True)
    return set(names)


def _tool_is_known(name: str, catalog: dict[str, Any], agent: Any) -> bool:
    if name in catalog:
        return True
    registry = getattr(agent, "tool_registry", None)
    return bool(registry and registry.get_tool(name))


def _prune_tools(
    *,
    thread_id: str,
    user_id: str,
    stale_after_days: int = 30,
    min_enabled_age_days: int = 7,
    dry_run: bool = False,
) -> str:
    from ..core.agent import get_current_agent
    from ..core.capability_usage import get_capability_usage_store

    agent = get_current_agent()
    if agent is None:
        return json.dumps({"ok": False, "error": "No active agent. Cannot modify thread config."}, indent=2)
    if not thread_id:
        return json.dumps({"ok": False, "error": "thread_id is required"}, indent=2)

    tc = agent.thread_config_manager.get_config(thread_id)
    if tc is None:
        return json.dumps(
            {
                "ok": True,
                "action": "prune",
                "dry_run": dry_run,
                "changed": False,
                "message": "thread has no tool config",
            },
            indent=2,
        )

    now = utc_now()
    stale_days, min_age_days, stale_cutoff, config_old_enough = compute_prune_window(
        stale_after_days=stale_after_days,
        min_enabled_age_days=min_enabled_age_days,
        config_updated_at=tc.updated_at,
        now=now,
    )

    catalog = _build_catalog()
    default_bound = _default_bound_tools(agent, user_id)
    usage_store = get_capability_usage_store()

    enabled = list(tc.enabled_tools or [])
    disabled = list(tc.disabled_tools or [])
    temporary = dict(tc.temporary_tools or {})

    expired_temporary = [
        name
        for name, entry in temporary.items()
        if ensure_aware_utc(entry.expires_at) <= now
    ]
    unavailable_enabled = [
        name
        for name in enabled
        if name not in PROTECTED_MANAGEMENT_TOOL_NAMES and not _tool_is_known(name, catalog, agent)
    ]
    unavailable_disabled = [
        name
        for name in disabled
        if name not in PROTECTED_MANAGEMENT_TOOL_NAMES and not _tool_is_known(name, catalog, agent)
    ]
    unavailable_temporary = [
        name
        for name in temporary
        if name not in PROTECTED_MANAGEMENT_TOOL_NAMES and not _tool_is_known(name, catalog, agent)
    ]
    redundant_enabled = [
        name
        for name in enabled
        if (
            name not in PROTECTED_MANAGEMENT_TOOL_NAMES
            and name in default_bound
            and name not in disabled
            and name not in unavailable_enabled
        )
    ]

    stale_enabled = collect_stale_names(
        enabled,
        skip=set(PROTECTED_MANAGEMENT_TOOL_NAMES)
        | set(default_bound)
        | set(disabled)
        | set(unavailable_enabled)
        | set(redundant_enabled),
        get_last_used_at=lambda name: usage_store.get_tool(
            user_id=user_id, thread_id=thread_id, name=name
        ).last_used_at,
        stale_cutoff=stale_cutoff,
        config_old_enough=config_old_enough,
    )

    remove_enabled = set(unavailable_enabled) | set(redundant_enabled) | set(stale_enabled)
    remove_disabled = set(unavailable_disabled)
    remove_temporary = set(expired_temporary) | set(unavailable_temporary)

    changed = bool(remove_enabled or remove_disabled or remove_temporary)
    if changed and not dry_run:
        tc.enabled_tools = [name for name in enabled if name not in remove_enabled]
        tc.disabled_tools = [name for name in disabled if name not in remove_disabled]
        tc.temporary_tools = {
            name: entry
            for name, entry in temporary.items()
            if name not in remove_temporary
        }
        if not agent.thread_config_manager.save_config(tc):
            return json.dumps({"ok": False, "error": "failed to save thread tool config"}, indent=2)
        if hasattr(agent, "invalidate_thread_config_cache"):
            agent.invalidate_thread_config_cache(thread_id)

    return json.dumps(
        {
            "ok": True,
            "action": "prune",
            "dry_run": dry_run,
            "changed": changed,
            "thread_id": thread_id,
            "stale_after_days": stale_days,
            "min_enabled_age_days": min_age_days,
            "removed": {
                "enabled_unavailable": sorted(unavailable_enabled),
                "enabled_redundant_default": sorted(redundant_enabled),
                "enabled_stale_used_before_cutoff": sorted(stale_enabled),
                "disabled_unavailable": sorted(unavailable_disabled),
                "temporary_expired": sorted(expired_temporary),
                "temporary_unavailable": sorted(unavailable_temporary),
            },
            "protected": sorted(
                name
                for name in set(enabled) | set(disabled) | set(temporary)
                if name in PROTECTED_MANAGEMENT_TOOL_NAMES
            ),
            "notes": [
                "Stale pruning only removes explicit permanent enabled_tools with recorded usage older than the cutoff.",
                "Bindings with no recorded usage are left intact.",
            ],
        },
        indent=2,
        default=str,
    )


@tool
def tool_search(
    query: str = "",
    category: str = "",
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
    top_k: int = 15,
    include_status: bool = True,
    include_schemas: bool = False,
) -> str:
    """
    Search available tools by keyword/category.

    To USE a result: run it once without binding via tool_invoke(name,
    arguments) (cache-safe, best for one-off or while exploring), or bind it
    first-class for repeated use with tool_manage(action="enable").

    Args:
        query: Search keyword.
        category: Optional category filter (e.g. "email", "twitch").
        top_k: Max results to return, capped at 50.
        include_status: Include current-thread enabled/disabled annotations.
        include_schemas: Append each result's argument schema (a compact JSON
            of its call arguments) so you can call it via tool_invoke without
            binding. Off by default to keep browsing cheap; turn on once you
            know which tool you want to run.

    Returns:
        "[Tool Search]: N result(s)" header + per result: name
        (category, security_level) [ENABLED/DISABLED], description,
        enable hint, and for tools needing a credential an Auth line
        (connected / pending / needs_setup / optional). With
        include_schemas, each result also carries a Schema line.
        "[No results]: ..." when empty.
    """
    thread_id = get_thread_id(config)
    user_id = get_user_id(config)
    user_role = caller_role(user_id)
    logger.info(
        f"tool_search: query={query!r}, category={category!r}, "
        f"top_k={top_k!r}, include_status={include_status!r}, "
        f"include_schemas={include_schemas!r}"
    )
    return _search(
        query,
        category,
        thread_id,
        user_role=user_role,
        top_k=top_k,
        include_status=include_status,
        include_schemas=include_schemas,
    )


def _tool_manage_impl(
    action: str,
    tools: Optional[List[str]] = None,
    category: str = "",
    ttl: Optional[str] = None,
    force: bool = False,
    stale_after_days: int = 30,
    min_enabled_age_days: int = 7,
    dry_run: bool = False,
    *,
    tool_call_id: Annotated[str, InjectedToolCallId],
    config: Annotated[RunnableConfig, InjectedToolArg],
    source: str = "tool_manage",
) -> Union[str, Command]:
    action = action.strip().lower()
    thread_id = get_thread_id(config)
    user_id = get_user_id(config)
    user_role = caller_role(user_id)
    logger.info(
        f"{source}: action={action}, category={category!r}, "
        f"tools={tools}, ttl={ttl!r}"
    )

    if action == "enable":
        if ttl is None:
            return f"[Error]: ttl is required for enable. {TOOL_TTL_FORMAT_HINT}"
        return _enable(
            tools or [],
            category,
            thread_id,
            user_id,
            ttl=ttl,
            tool_call_id=tool_call_id,
            source=source,
        )
    if action == "disable":
        return _disable(tools or [], thread_id, force=force)
    if action == "prune":
        return _prune_tools(
            thread_id=thread_id,
            user_id=user_id,
            stale_after_days=stale_after_days,
            min_enabled_age_days=min_enabled_age_days,
            dry_run=dry_run,
        )
    if action == "list_categories":
        return _list_categories(user_role=user_role)
    if action in {"status", "inspect"}:
        return _status(thread_id)
    return (
        f"[Error]: Unknown action '{action}'. "
        "Use: enable, disable, prune, list_categories, status"
    )


@tool
def tool_manage(
    action: str,
    tools: Optional[List[str]] = None,
    category: str = "",
    ttl: Optional[str] = None,
    force: bool = False,
    stale_after_days: int = 30,
    min_enabled_age_days: int = 7,
    dry_run: bool = False,
    *,
    tool_call_id: Annotated[str, InjectedToolCallId],
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> Union[str, Command]:
    """
    Manage current-thread tool bindings: enable, disable, prune, list_categories, status.

    Enabling or disabling changes your tool list, which sits at the front of
    the prompt: the next request misses the prompt cache and, depending on
    the LLM provider, may strip all of your earlier private reasoning in this
    thread for good (new reasoning is kept). A TTL lapse changes the list
    again. For a tool you need once or twice, run it via tool_invoke instead,
    which changes nothing.

    Args:
        action: One of: enable, disable, prune, list_categories, status.
        tools: Tool names to enable or disable.
        category: Category name to enable or list/filter.
        ttl: Required for enable action. Duration format: Nm (minutes),
            Nh (hours), Nd (days), Nw (weeks), max one year; "never" or
            "permanent" for no expiry.
        force: For disable only. Set True to allow disabling core tools.
        stale_after_days: For prune, remove recorded-stale permanent bindings
            whose last use is older than this many days.
        min_enabled_age_days: For prune, require the thread config to be at
            least this old before stale-age pruning.
        dry_run: For prune, report changes without saving them.
    """
    return _tool_manage_impl(
        action,
        tools,
        category,
        ttl,
        force,
        stale_after_days,
        min_enabled_age_days,
        dry_run,
        tool_call_id=tool_call_id,
        config=config,
        source="tool_manage",
    )


TOOL_SEARCH_TOOLS = [tool_search, tool_manage]


# Register this tool family for catalog auto-discovery (backlog #51).
register_tool_group(ToolGroup(name="tool_search", tools=tuple(TOOL_SEARCH_TOOLS)))
