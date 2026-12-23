"""Lifecycle-hook authoring tools for the agent.

A hook runs a canned action when a lifecycle event fires. Actions and the events
they attach to:

- ``inject_context`` -- inject a string into context. On ``prompt_submit`` it
  appends to every turn's model-facing tail; on ``post_tool_use`` it appends a
  note to a tool's result (use ``matcher`` to scope, e.g.
  "file_edit|file_write"); on
  ``done`` it re-drives once with the text (a "run checks on finish" follow-up).
- ``block_if_matches`` (``pre_tool_use``) -- deny a tool call when all
  ``conditions`` match the call's args (a guardrail, e.g. block ``bash`` when
  ``command`` contains "rm -rf").
- ``rewrite_arg`` (``pre_tool_use``) -- rewrite named args on a tool call when
  ``conditions`` match (``updates`` maps arg-name -> new value).

``matcher`` filters by tool NAME (pre/post tool events); ``conditions`` filter by
the call's ARGS. Both are ANDed. Hooks auto-bind to the current thread by
default (``scope="thread"``); use ``scope="global"`` for all the user's threads.
"""

from __future__ import annotations
from .registry import ToolGroup, register_tool_group

import logging
from typing import Annotated, Any, Optional

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from ..core.hook_manager import EVENT_ACTIONS, TEXT_ACTIONS, HookDefinition, HookManager
from ..core.text_format import safe_format
from .utils import get_thread_id, get_user_id, is_admin

logger = logging.getLogger(__name__)

_hook_manager: Optional[HookManager] = None

_EVENTS = tuple(EVENT_ACTIONS.keys())

# Actions whose sole config is a single `text` field (a bare `text` arg is
# accepted as a convenience alias for `params={"text": ...}`). The rest need a
# structured `params` dict (conditions/updates/url). Derived from the
# core/hook_spec.py taxonomy via the store.
_TEXT_ACTIONS = TEXT_ACTIONS

# Representative sample values for the ``test`` dry-run render, per event.
_SAMPLE_VARS = {
    "event": "",
    "thread_id": "thread-123",
    "user_id": "you",
    "is_autonomous": "False",
    "holder_kind": "interactive",
    "trigger_label": "User Message",
    "client_label": "Desktop",
    "prompt": "the user's message",
    "tool_name": "file_edit",
    "tool_result": "the tool's output",
    "tool_status": "success",
    "tool_args": '{"file": "a.py"}',
    "final_text": "the assistant's final reply",
    # The command_* and context_* names a live event can carry. Without
    # sample values here a VALID placeholder rendered unfilled in the dry
    # run, exactly like a misspelled one (tests/test_hook_tools.py holds
    # this map to the live variable set).
    "command": "tools list",
    "command_display": "tools-list",
    "command_category": "tools",
    "command_danger_level": "safe",
    "command_actor": "user",
    "command_surface": "desktop",
    "command_source": "builtin",
    "command_mutates_state": "False",
    "context_tokens": "170000",
    "context_limit": "1000000",
    "compact_trigger_tokens": "200000",
    "context_pct_of_trigger": "85.0",
    "context_pct_of_limit": "17.0",
}

_INJECTION_TARGET = {
    "prompt_submit": "appended to the model-facing message tail this turn",
    "post_tool_use": "appended to the matching tool's result",
    "done": "re-driven as a follow-up prompt when the turn finishes",
}


def _get_hook_manager() -> HookManager:
    global _hook_manager
    if _hook_manager is None:
        from ..config import get_settings
        _hook_manager = HookManager(get_settings().data_dir)
    return _hook_manager


def _logic_preview(logic) -> str:
    """A short human summary of a hook's logic, per action variant."""
    action = logic.action
    if action in _TEXT_ACTIONS:
        t = logic.text
        short = t if len(t) <= 60 else t[:57] + "..."
        return f"{action} {short!r}"
    if action == "block_if_matches":
        n = len(logic.conditions)
        cond = "always" if n == 0 else f"{n} condition(s)"
        return f"deny if {cond}" + (f" (reason: {logic.reason})" if logic.reason else "")
    if action == "rewrite_arg":
        return f"rewrite args {list(logic.updates.keys())}"
    if action == "require_approval":
        n = len(logic.conditions)
        cond = "always" if n == 0 else f"if {n} condition(s)"
        return (
            f"hold for approval {cond} "
            f"(window {logic.timeout_seconds:.0f}s, timeout = deny)"
        )
    if action == "webhook":
        return f"POST webhook {logic.url}"
    if action == "run_command":
        cmd = logic.command
        short = cmd if len(cmd) <= 60 else cmd[:57] + "..."
        return f"run_command {short!r} (timeout {logic.timeout_seconds}s)"
    if action == "run_workflow":
        return (
            f"run workflow {logic.workflow_id!r} "
            f"(wall clock {logic.timeout_seconds:.0f}s, on_fault={logic.on_fault})"
        )
    return action


def _summary(h: HookDefinition) -> str:
    state = "ON" if h.enabled else "OFF"
    scope = "global" if h.scope == "global" else f"thread:{h.thread_id or '?'}"
    matcher = f" matcher={h.matcher}" if h.matcher else ""
    gate = ""
    if h.fire_conditions:
        gate += f" gate={len(h.fire_conditions)} cond(s)"
    if h.once:
        gate += " once"
    if h.single_use:
        gate += " single-use"
    return (
        f"- {h.id} [{state}] {h.event}{matcher}{gate} ({scope}) :: "
        f"{h.name} -> {_logic_preview(h.logic)}"
    )


def _gated_action_error(hook_action: str, config: RunnableConfig) -> Optional[str]:
    """Admin + flag gate for run_command (returns an ``[Error]:`` string or None)."""
    from ..core.hook_manager import run_command_authoring_error
    reason = run_command_authoring_error(
        hook_action, is_admin=is_admin(get_user_id(config))
    )
    return f"[Error]: {reason}" if reason else None


def _merge_run_command_params(
    hook_action: Optional[str],
    params: Optional[dict],
    command: Optional[str],
    timeout_seconds: Optional[float],
    *,
    existing_logic=None,
) -> Optional[dict]:
    """Fold the flat run_command fields into a params dict (explicit params win).

    On update, ``existing_logic`` (the stored hook's logic) resolves the action
    when the caller did not re-state it, and lets a partial edit (e.g. just
    ``command``) merge onto the stored params so a sibling like
    ``timeout_seconds`` is preserved. This mirrors the REST
    ``build_update_kwargs`` merge-onto-existing behavior so the surfaces cannot
    drift.
    """
    if params is not None or (command is None and timeout_seconds is None):
        return params
    action = hook_action
    if action is None and existing_logic is not None:
        action = getattr(existing_logic, "action", None)
    if action != "run_command":
        return params
    # An in-place edit of a run_command hook merges onto its stored params; a
    # switch TO run_command from another action starts fresh.
    if existing_logic is not None and getattr(existing_logic, "action", None) == "run_command":
        out: dict = existing_logic.model_dump(exclude={"action"})
    else:
        out = {}
    if command is not None:
        out["command"] = command
    if timeout_seconds is not None:
        out["timeout_seconds"] = timeout_seconds
    return out or None


def _merge_require_approval_params(
    hook_action: Optional[str],
    params: Optional[dict],
    text: Optional[str],
    timeout_seconds: Optional[float],
    *,
    existing_logic=None,
) -> Optional[dict]:
    """Fold the flat require_approval fields into a params dict.

    Mirrors ``_merge_run_command_params``: explicit ``params`` wins; a partial
    edit merges onto the stored params. ``text`` authors the approval
    ``prompt`` (the same alias every surface uses), and it must fold in HERE
    when a sibling flat field is also given, because the manager's bare-text
    alias only applies when ``params`` is None.
    """
    if params is not None or (text is None and timeout_seconds is None):
        return params
    action = hook_action
    if action is None and existing_logic is not None:
        action = getattr(existing_logic, "action", None)
    if action != "require_approval":
        return params
    if existing_logic is not None and getattr(existing_logic, "action", None) == "require_approval":
        out: dict = existing_logic.model_dump(exclude={"action"})
    else:
        out = {}
    if text is not None:
        out["prompt"] = text
    if timeout_seconds is not None:
        out["timeout_seconds"] = timeout_seconds
    return out or None


def _text_param_key(action: str) -> Optional[str]:
    """The params field the flat ``text`` argument authors for ``action``."""
    if action == "require_approval":
        return "prompt"
    if action in _TEXT_ACTIONS or action == "webhook":
        return "text"
    return None


def _coerce_fire_conditions(raw) -> Optional[list[Any]]:
    """Normalize a caller-supplied fire_conditions list to condition dicts.

    Accepts a list of dicts (the wire shape). Returns None when nothing was
    supplied; raises ``ValueError`` on a non-list shape so the surface reports
    a clear authoring error instead of persisting garbage.
    """
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        raise ValueError("fire_conditions must be a list of condition objects")
    return [dict(c) if isinstance(c, dict) else c for c in raw]


def _hook_create(
    *,
    name: str,
    event: str,
    action: str,
    text: Optional[str],
    params: Optional[dict],
    matcher: Optional[str],
    fire_conditions: Optional[list[dict]],
    once: Optional[bool],
    single_use: Optional[bool],
    scope: Optional[str],
    config: RunnableConfig,
) -> str:
    user_id = get_user_id(config)
    manager = _get_hook_manager()
    scope_value = (scope or "thread").strip().lower()
    if scope_value not in ("thread", "global"):
        return "[Error]: scope must be 'thread' or 'global'."
    # Bind to the actual current thread (including 'default', which is a real
    # thread in single-thread deployments) when thread-scoped.
    thread_id = get_thread_id(config) if scope_value == "thread" else ""
    # ``text`` is the convenience alias for the action's text field. The
    # manager maps it only when ``params`` is None, so a create carrying BOTH
    # (a webhook needs params for its url, an approval hook for its
    # conditions) used to lose the text silently. Fold it in here; a text key
    # given inside params wins (same rule as ``_hook_update``).
    create_params = dict(params) if params else None
    if create_params is not None and text is not None:
        text_key = _text_param_key(action)
        if text_key is not None:
            create_params.setdefault(text_key, text)
    try:
        hook = manager.add_hook(
            user_id,
            name=name,
            event=event,
            action=action,
            params=create_params,
            text=text,
            matcher=matcher,
            fire_conditions=_coerce_fire_conditions(fire_conditions),
            once=bool(once),
            single_use=bool(single_use),
            scope=scope_value,
            thread_id=thread_id,
            created_by="agent",
        )
    except Exception as e:  # noqa: BLE001 - surface validation as a human string
        return f"[Error]: {e}"
    if hook is None:
        return "[Error]: hook limit reached for this user."
    scope_desc = "all threads" if hook.scope == "global" else f"thread {hook.thread_id}"
    return (
        f"[Success]: Created hook '{hook.name}' ({hook.id}) on {hook.event} for "
        f"{scope_desc}: {_logic_preview(hook.logic)}. Use hook_info(action='detail', "
        f"hook_id='{hook.id}') to inspect it."
    )


def _hook_update(
    *,
    hook_id: str,
    name: Optional[str],
    event: Optional[str],
    action: Optional[str],
    text: Optional[str],
    params: Optional[dict],
    matcher: Optional[str],
    fire_conditions: Optional[list[dict]],
    once: Optional[bool],
    single_use: Optional[bool],
    enabled: Optional[bool],
    scope: Optional[str],
    config: RunnableConfig,
) -> str:
    user_id = get_user_id(config)
    manager = _get_hook_manager()
    if scope is not None:
        # Mirror the REST PATCH / `/hook edit` rule: a re-scope needs a thread
        # binding (and its access gate), which an update cannot supply without
        # silently binding to "" (an inert orphan that never fires).
        return (
            "[Error]: scope cannot be changed on update. Delete the hook and "
            "re-create it with the new scope."
        )
    updates: dict = {}
    if name is not None:
        updates["name"] = name
    if event is not None:
        updates["event"] = event
    if action is not None:
        updates["action"] = action
    if params is not None and text is not None:
        # Both given: one rule on both verbs, a text key inside params wins.
        # The manager would let the flat text overwrite it, so resolve it
        # here and send params alone. The action is the new one if this
        # update changes it, else the stored hook's.
        effective_action = action
        if effective_action is None:
            existing = manager.get_hook(user_id, hook_id)
            effective_action = existing.logic.action if existing else None
        text_key = _text_param_key(effective_action or "")
        if text_key is not None:
            params = {**params}
            params.setdefault(text_key, text)
            text = None
    if params is not None:
        updates["params"] = params
    if text is not None:
        updates["text"] = text
    if matcher is not None:
        updates["matcher"] = matcher or None
    if fire_conditions is not None:
        try:
            updates["fire_conditions"] = _coerce_fire_conditions(fire_conditions)
        except ValueError as e:
            return f"[Error]: {e}"
    if once is not None:
        updates["once"] = bool(once)
    if single_use is not None:
        updates["single_use"] = bool(single_use)
    if enabled is not None:
        updates["enabled"] = enabled
    if not updates:
        return "[Error]: update requires at least one field to change."
    try:
        ok = manager.update_hook(user_id, hook_id, **updates)
    except Exception as e:  # noqa: BLE001
        return f"[Error]: {e}"
    if not ok:
        return f"[Error]: no hook found with id '{hook_id}'."
    return f"[Success]: Updated hook {hook_id}."


def _hook_delete(*, hook_id: str, config: RunnableConfig) -> str:
    user_id = get_user_id(config)
    manager = _get_hook_manager()
    from ..core.hook_manager import is_system_hook_id
    if manager.delete_hook(user_id, hook_id):
        if is_system_hook_id(hook_id):
            # A system hook is never truly deleted: removing the stored
            # override resets it to its built-in defaults.
            return f"[Success]: Reset system hook '{hook_id}' to its built-in defaults."
        return f"[Success]: Deleted hook {hook_id}."
    if is_system_hook_id(hook_id):
        return (
            f"[Info]: System hook '{hook_id}' is already at its built-in defaults "
            "(nothing to reset). Use hook_config(action='update') to customize it "
            "or set enabled=false to turn it off."
        )
    return f"[Error]: no hook found with id '{hook_id}'."


def _hook_install(
    *,
    template_id: str,
    text: Optional[str],
    scope: Optional[str],
    enabled: Optional[bool],
    config: RunnableConfig,
) -> str:
    from ..core.hook_templates import install_template

    user_id = get_user_id(config)
    scope_value = (scope or "").strip().lower() or None
    if scope_value is not None and scope_value not in ("thread", "global"):
        return "[Error]: scope must be 'thread' or 'global'."
    # Always offer the current thread as the binding: it is used only when
    # the effective scope (override or template default) is thread-scoped.
    thread_id = get_thread_id(config)
    try:
        hook, created = install_template(
            _get_hook_manager(),
            user_id,
            template_id,
            scope=scope_value,
            thread_id=thread_id,
            text=text,
            enabled=enabled,
            created_by="agent",
            is_admin=is_admin(user_id),
        )
    except Exception as e:  # noqa: BLE001 - surface validation as a human string
        return f"[Error]: {e}"
    if hook is None:
        return "[Error]: hook limit reached for this user."
    scope_desc = "all threads" if hook.scope == "global" else f"thread {hook.thread_id}"
    if not created:
        return (
            f"[Info]: Template '{template_id}' is already installed as hook "
            f"{hook.id} for {scope_desc}. Use hook_config(action='update', ...) to "
            "change it, or delete it to reinstall fresh."
        )
    return (
        f"[Success]: Installed template '{template_id}' as hook '{hook.name}' "
        f"({hook.id}) on {hook.event} for {scope_desc}: {_logic_preview(hook.logic)}."
    )


def _hook_templates() -> str:
    from ..core.hook_templates import load_templates

    templates = load_templates()
    if not templates:
        return "[Info]: No bundled hook templates available."
    lines = [f"{len(templates)} bundled hook template(s):"]
    for t in templates:
        hook = t.hook
        lines.append(
            f"- {t.id} ({hook.get('event', '?')}/"
            f"{hook.get('action', 'inject_context')}, "
            f"default scope {hook.get('scope', 'global')}): {t.description or t.title}"
        )
    lines.append(
        "Install one with hook_config(action='install', template_id=...)."
    )
    return "\n".join(lines)


def _hook_list(*, current_thread_only: bool, config: RunnableConfig) -> str:
    user_id = get_user_id(config)
    manager = _get_hook_manager()
    hooks = manager.get_hooks(user_id)
    if current_thread_only:
        tid = get_thread_id(config)
        hooks = [h for h in hooks if h.scope == "global" or h.thread_id == tid]
    if not hooks:
        return "[Info]: No hooks configured."
    lines = [f"{len(hooks)} hook(s):"] + [_summary(h) for h in hooks]
    return "\n".join(lines)


def render_hook_detail(hook: HookDefinition) -> str:
    """Full human-readable configuration of a hook (the 'detail' view).

    Pure (no store access) so the ``/hook show`` command reuses it verbatim.
    """
    logic = hook.logic
    lines = [
        f"Hook {hook.id}: {hook.name}",
        f"  event: {hook.event}",
        f"  enabled: {hook.enabled}",
        f"  matcher: {hook.matcher or '(any tool)'}",
        f"  fire_conditions: "
        f"{[c.model_dump() for c in hook.fire_conditions] or '(always)'}",
        f"  once: {hook.once}"
        + (" (fires once per crossing, re-arms when the gate stops matching)"
           if hook.once else ""),
        f"  single_use: {hook.single_use}"
        + (" (deleted after its first successful run)" if hook.single_use else ""),
        f"  scope: {hook.scope}"
        + (f" (thread {hook.thread_id})" if hook.scope == "thread" else ""),
        f"  action: {logic.action}",
    ]
    if hook.template:
        lines.insert(1, f"  template: {hook.template} (installed from the bundled catalog)")
    if logic.action in _TEXT_ACTIONS:
        lines.append(f"  text: {getattr(logic, 'text', '')!r}")
    elif logic.action == "block_if_matches":
        lines.append(f"  conditions: {[c.model_dump() for c in logic.conditions] or '(always)'}")
        lines.append(f"  reason: {logic.reason or '(default)'}")
    elif logic.action == "rewrite_arg":
        lines.append(f"  conditions: {[c.model_dump() for c in logic.conditions] or '(always)'}")
        lines.append(f"  updates: {logic.updates}")
    elif logic.action == "require_approval":
        lines.append(f"  conditions: {[c.model_dump() for c in logic.conditions] or '(always)'}")
        lines.append(f"  prompt: {logic.prompt or '(default)'}")
        lines.append(f"  timeout_seconds: {logic.timeout_seconds} (no answer = deny)")
    elif logic.action == "webhook":
        lines.append(f"  url: {logic.url}")
        lines.append(f"  text: {logic.text!r}")
    elif logic.action == "run_command":
        lines.append(f"  command: {logic.command!r}")
        lines.append(f"  timeout_seconds: {logic.timeout_seconds}")
    elif logic.action == "run_workflow":
        lines.append(f"  workflow_id: {logic.workflow_id}")
        lines.append(f"  params: {logic.params or '(none)'}")
        lines.append(f"  timeout_seconds: {logic.timeout_seconds}")
        lines.append(f"  on_fault: {logic.on_fault} (guardrail events: pre_tool_use/command_submit)")
    lines.append(f"  created_by: {hook.created_by}")
    return "\n".join(lines)


def render_hook_test(hook: HookDefinition) -> str:
    """Dry-run description of what a hook would do against sample data (no fire).

    Pure (no store access) so the ``/hook test`` command reuses it verbatim.
    """
    logic = hook.logic
    if logic.action == "turn_metadata":
        sample = dict(_SAMPLE_VARS)
        sample["event"] = hook.event
        sample["time"] = "Sunday, July 12, 2026 at 09:00 AM (Australia/Sydney)"
        sample["trigger"] = "User Message"
        rendered = safe_format(getattr(logic, "text", ""), sample)
        return (
            f"[Info]: Test render of the system hook {hook.id} (turn_metadata). "
            "With sample data the block is PREPENDED to every turn's message "
            "(the [Time:]/[Trigger:] metadata position); a rendered block that "
            "breaks the history-strip frame falls back to the built-in block:"
            f"\n---\n{rendered}\n---"
        )
    if logic.action in _TEXT_ACTIONS:
        sample = dict(_SAMPLE_VARS)
        sample["event"] = hook.event
        rendered = safe_format(getattr(logic, "text", ""), sample)
        target = {
            "notify": "delivered as a notification",
            "create_todo": "added as a TODO",
        }.get(logic.action, _INJECTION_TARGET.get(hook.event, "injected"))
        return (
            f"[Info]: Test render of hook {hook.id} ({hook.event}, {logic.action}). With "
            f"sample data the text is {target}:\n---\n{rendered}\n---"
        )
    if logic.action == "webhook":
        return (
            f"[Info]: Hook {hook.id} (webhook) POSTs to {safe_format(logic.url, _SAMPLE_VARS)} "
            f"on {hook.event} with body text {safe_format(logic.text, _SAMPLE_VARS)!r}."
        )
    is_command_event = hook.event == "command_submit"
    subject_noun = "command" if is_command_event else "tool call"
    subject_any = "any command" if is_command_event else "any tool"
    if logic.action == "block_if_matches":
        cond = f"any {subject_noun} it matches" if not logic.conditions else (
            f"a {subject_noun} whose args satisfy: "
            + " AND ".join(f"{c.field} {c.operator} {c.value!r}" for c in logic.conditions)
        )
        target = hook.matcher or subject_any
        seen_by = "The caller sees" if is_command_event else "The model sees"
        return (
            f"[Info]: Hook {hook.id} (block_if_matches) denies {target} on {cond}. "
            f"{seen_by}: {safe_format(logic.reason or 'blocked by a lifecycle hook', _SAMPLE_VARS)!r}"
        )
    if logic.action == "rewrite_arg":
        cond = "always" if not logic.conditions else (
            " AND ".join(f"{c.field} {c.operator} {c.value!r}" for c in logic.conditions)
        )
        target = hook.matcher or subject_any
        tail = (
            " (only the 'rest' key applies on command_submit, schema'd commands only)"
            if is_command_event
            else ""
        )
        return (
            f"[Info]: Hook {hook.id} (rewrite_arg) on {target} (gate: {cond}) rewrites args: "
            f"{logic.updates}.{tail}"
        )
    if logic.action == "require_approval":
        cond = "always" if not logic.conditions else (
            " AND ".join(f"{c.field} {c.operator} {c.value!r}" for c in logic.conditions)
        )
        target = hook.matcher or subject_any
        default_prompt = (
            "Approve command /{command_display}?"
            if is_command_event
            else "Approve tool call {tool_name}?"
        )
        prompt = safe_format(logic.prompt or default_prompt, _SAMPLE_VARS)
        return (
            f"[Info]: Hook {hook.id} (require_approval) holds {target} (gate: {cond}) "
            f"and asks the user: {prompt!r}. No answer within "
            f"{logic.timeout_seconds:.0f}s denies the {subject_noun}. Nothing is "
            "held by this dry run."
        )
    if logic.action == "run_command":
        from ..core.hook_spec import plane_for
        plane = plane_for("run_command", hook.event)
        effect = {
            "prompt_submit": "its stdout is injected into the turn",
            "pre_tool_use": "exit 2 (or stdout JSON) denies/rewrites the tool call",
            "command_submit": "exit 2 (or stdout JSON) denies/rewrites the command",
            "post_tool_use": "it runs off-turn for side effects (output is logged)",
            "done": "it runs off-turn for side effects (output is logged)",
        }.get(hook.event, "it runs")
        return (
            f"[Info]: Hook {hook.id} (run_command, {plane} plane) on {hook.event} runs "
            f"{logic.command!r} (timeout {logic.timeout_seconds}s) with the hook context "
            f"as JSON on stdin; {effect}. No command is executed by this dry run."
        )
    if logic.action == "run_workflow":
        from ..core.hook_spec import plane_for
        plane = plane_for("run_workflow", hook.event)
        effect = {
            "prompt_submit": 'its result ({"inject_context": ...} or a string) is injected into the turn',
            "pre_tool_use": (
                'its result ({"decision": "allow"|"deny"|"modify", ...}) gates the '
                f"tool call (on_fault={logic.on_fault})"
            ),
            "command_submit": (
                'its result ({"decision": "allow"|"deny"|"modify", ...}) gates the '
                f"command (on_fault={logic.on_fault})"
            ),
            "post_tool_use": "it runs off-turn for side effects",
            "done": "it runs off-turn for side effects",
        }.get(hook.event, "it runs")
        return (
            f"[Info]: Hook {hook.id} (run_workflow, {plane} plane) on {hook.event} runs "
            f"workflow {logic.workflow_id!r} (wall clock {logic.timeout_seconds:.0f}s), "
            f"passing the hook context as its 'event' parameter when declared; {effect}. "
            "No workflow is run by this dry run."
        )
    return f"[Info]: Hook {hook.id} action {logic.action} has no test render."


def _hook_inspect(*, hook_id: str, action: str, config: RunnableConfig) -> str:
    user_id = get_user_id(config)
    manager = _get_hook_manager()
    hook = manager.get_hook(user_id, hook_id)
    if hook is None:
        return f"[Error]: no hook found with id '{hook_id}'."
    if action == "detail":
        return render_hook_detail(hook)
    return render_hook_test(hook)


def _hook_log(*, hook_id: Optional[str], limit: int, config: RunnableConfig) -> str:
    """Recent hook executions (newest first), optionally for one hook.

    An entry with status ``no_op`` means the hook ran and produced nothing; no
    entry at all means it never fired. ``saturated``/``timeout``/``error`` on a
    ``pre_tool_use`` hook explain a fail-closed deny.
    """
    user_id = get_user_id(config)
    manager = _get_hook_manager()
    entries = manager.get_executions(user_id, hook_id=hook_id or None, limit=max(1, limit))
    if not entries:
        scope = f" for hook {hook_id}" if hook_id else ""
        return f"[Info]: No hook executions recorded{scope}."
    lines = [f"{len(entries)} hook execution(s), newest first:"]
    for e in entries:
        ts = str(e.get("timestamp") or "")
        tool = f" tool={e['tool_name']}" if e.get("tool_name") else ""
        detail = f" :: {e['detail']}" if e.get("detail") else ""
        lines.append(
            f"- {ts} {e.get('hook_id') or '?'} [{e.get('status', '?')}] "
            f"{e.get('event', '')}{tool}{detail}"
        )
    return "\n".join(lines)


@tool
def hook_config(
    action: str,
    hook_id: Optional[str] = None,
    name: Optional[str] = None,
    event: Optional[str] = None,
    hook_action: Optional[str] = None,
    text: Optional[str] = None,
    params: Optional[dict] = None,
    matcher: Optional[str] = None,
    fire_conditions: Optional[list[dict]] = None,
    once: Optional[bool] = None,
    single_use: Optional[bool] = None,
    scope: Optional[str] = None,
    enabled: Optional[bool] = None,
    command: Optional[str] = None,
    timeout_seconds: Optional[float] = None,
    template_id: Optional[str] = None,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Create, update, delete, or install a lifecycle hook.

    A hook runs a canned action when an event fires. Use action="create" for a
    new hook, "update" to change one, "delete" to remove one, or
    action="install" to instantiate a bundled template (see
    hook_info(action="templates") for the catalog). A created hook binds to
    the current thread unless scope="global"; an installed template takes the
    template's own scope (which may be global) unless you pass scope.

    A tool-event hook (pre_tool_use, post_tool_use) created or changed during
    a turn takes effect from the NEXT turn; a done hook applies when the
    current turn ends.

    On update, params REPLACES the hook's whole action config: send every
    key, conditions included. A partial params on a block_if_matches or
    require_approval hook drops its conditions, and a guard with no
    conditions matches EVERY call to its tools. To change only the text, pass
    text and leave params out.

    Guardrails: a block_if_matches, rewrite_arg or require_approval hook
    restricts what you may do, on the user's behalf. Never disable, loosen or
    delete one (yours or the user's) unless the user asks for exactly that.

    The built-in [Time:]/[Trigger:] turn metadata is the system hook
    'turn-metadata' (action turn_metadata, listed for every user): update its
    text to customize the template (fixed two-line "[Time: ...]\\n[Trigger:
    ...]" frame; {time}/{trigger}/{client_label} placeholders), set enabled=false to turn it
    off, add fire_conditions to scope it, and delete to RESET it to defaults
    (it cannot be removed; a broken customization falls back to the built-in
    block).

    Args:
        action: "create", "update", "delete", or "install".
        hook_id: Required for update/delete.
        template_id: For install: the bundled template to instantiate.
            Optional overrides: scope (defaults to the template's), text (the
            text-action body), enabled. Reinstalling an already-installed
            template returns the existing hook.
        name: Hook display name (create; optional on update).
        event: The lifecycle event. "pre_tool_use" takes block_if_matches/
            rewrite_arg/require_approval; "prompt_submit" takes inject_context;
            "post_tool_use"/"done" take inject_context/notify/create_todo/
            webhook; "command_submit" (before a slash command's handler runs,
            on every surface) takes block_if_matches/rewrite_arg/
            require_approval plus notify/create_todo/webhook (fired at
            submission). run_command attaches to all five (admin +
            HOOKS_RUN_COMMAND_ENABLED only).
        hook_action: The hook's action. "inject_context" (default) injects text;
            "block_if_matches"/"rewrite_arg" guard a tool call;
            "require_approval" HOLDS a matched tool call until the user
            approves or denies it (no answer within the window = deny); "notify"
            sends a notification; "create_todo" adds a TODO; "webhook" POSTs to
            a URL; "run_command" runs a shell command (admin-gated);
            "run_workflow" runs a published, approved nym workflow as the
            hook's logic (any event; not admin-gated, the workflow's own
            approval gate applies).
        text: For the text actions (inject_context/notify/create_todo, and the
            webhook body): the text. For require_approval: the approval prompt
            shown to the user. May be given together with params (a text or
            prompt key inside params wins). Supports {placeholder} interpolation
            from the event: {event}, {thread_id}, {user_id}, {prompt},
            {final_text}, {tool_name}, {tool_args}, {tool_result},
            {tool_status}, {is_autonomous}, {holder_kind}, {trigger_label},
            {client_label} (the client the prompt came from, e.g. "Telegram";
            "N/A (Internal)" for the platform's own turns),
            and the command_* and context_* names listed under
            fire_conditions (not command_is_admin or command_via_act_as). A
            field the event does not carry renders empty; an unknown name is
            left as typed. Text holding any other literal {braces} (pasted
            JSON, say) is used verbatim with NO placeholder filled.
        params: For the structured actions, the action params. block_if_matches:
            {"conditions": [{"field","operator","value","case_sensitive"}], "reason": "..."}.
            rewrite_arg: {"conditions": [...], "updates": {"arg_name": "new value"}}
            (values are strings).
            require_approval: {"conditions": [...], "prompt": "...",
            "timeout_seconds": 180} (all optional; empty conditions = always ask).
            webhook: {"url": "https://...", "text": "..."}.
            run_workflow: {"workflow_id": "...", "params": {...},
            "timeout_seconds": 60, "on_fault": "allow"|"deny"}. The hook
            context rides the workflow's "event" parameter when its signature
            declares one. On prompt_submit the workflow's result (a string or
            {"inject_context": ...}) is injected; on pre_tool_use the result
            {"decision": "allow"|"deny"|"modify", "reason", "updated_args",
            "note"} gates the call and on_fault decides a faulting workflow
            (allow-with-note default, deny fails closed); on post_tool_use/
            done it runs off-turn for side effects.
            Operators: equals, not_equals, contains, starts_with, matches_regex,
            plus the numeric gt, gte, lt, lte.
            Conditions match the tool call's ARGS (field is an arg name). On
            command_submit the args view is {"rest": "<raw argument tail>"}
            (field "rest"; redacted for secret-bearing commands), and a
            rewrite_arg/modify may only update "rest" (re-split and validated
            by the command's declared schema).
        matcher: Pipe-list name filter. On pre_tool_use/post_tool_use it
            matches tool NAMES exactly as they appear in your tool list
            (case-sensitive, whole name, no wildcard and no spaces around
            the pipes), e.g. "file_edit|file_write"; a name that matches no
            tool is saved and simply never fires. Omit to match every tool.
            On command_submit it matches canonical command PATHS, e.g.
            "tools list|provider *" (a trailing * matches a whole family
            including its root; hyphen and space spellings both work; omit to
            match every command). Ignored on other events.
        fire_conditions: Definition-level fire gate (any event, any action): a
            list of {"field","operator","value"} conditions ANDed and evaluated
            BEFORE the hook's logic runs; empty/omitted = always fire. Fields:
            meta (event, tool_name, tool_status, is_autonomous, holder_kind,
            trigger_label, client (a key such as "telegram", "cli",
            "webhook" or "internal"; empty when unknown and on done),
            prompt, final_text; on command_submit also command,
            command_display, command_category, command_danger_level,
            command_mutates_state, command_actor, command_surface,
            command_source, command_is_admin, command_via_act_as), tool args
            as "args.<name>", and
            context usage (context_tokens, context_limit,
            compact_trigger_tokens, context_pct_of_trigger,
            context_pct_of_limit). Operators add gt/gte/lt/lte for numeric
            compares, e.g. {"field": "context_pct_of_trigger", "operator":
            "gte", "value": "85"}.
        once: Fire once per gate crossing: after firing, the hook stays silent
            while fire_conditions keep matching and re-arms when they stop
            (e.g. a context warning that fires once per approach to the
            compaction trigger). Without fire_conditions, fires once per
            thread.
        single_use: Delete the hook after its first successful run (its log
            entries are kept). Use for one-shot follow-ups, e.g. a DONE hook
            that injects a prompt when the current turn ends. Survives
            restarts unfired, unlike once, whose fired-state is in-memory.
            Do not combine with fire_conditions on notify, create_todo or
            webhook: for those a dispatch whose conditions did not hold still
            counts as the run, and the hook is deleted without acting.
        scope: "thread" (default; only the current thread) or "global" (all your
            threads). Create only; to re-scope, delete and re-create the hook.
        enabled: Enable/disable an existing hook on update.
        command: For run_command: the shell command. It receives the hook
            context as JSON on stdin. On pre_tool_use, exit 2 denies (stderr is
            the reason) or stdout JSON {"decision","reason","updated_args"};
            on prompt_submit, stdout is injected.
        timeout_seconds: For run_command: subprocess budget (1..300; in-band
            events clamped to 60; defaults to 10). For require_approval: the
            approval window in seconds (10..600; defaults to 180). The user
            decides via the /hooks approve|deny command, the tool-call card, or
            a push notification; you never resolve your own approvals. Not
            read for run_workflow: nest its wall clock inside params
            ({"timeout_seconds": ...}, 5..600, defaults to 60).
    """
    action_key = (action or "").strip().lower()
    hook_action_key = (hook_action or "inject_context").strip().lower()

    if action_key == "create":
        if not name:
            return "[Error]: create requires name."
        if not event or event not in _EVENTS:
            return f"[Error]: event must be one of: {', '.join(_EVENTS)}."
        legal = EVENT_ACTIONS.get(event, set())
        if hook_action_key not in legal:
            return (
                f"[Error]: action '{hook_action_key}' is not valid for event '{event}'. "
                f"Valid: {', '.join(sorted(legal))}."
            )
        gate = _gated_action_error(hook_action_key, config)
        if gate is not None:
            return gate
        params = _merge_run_command_params(hook_action_key, params, command, timeout_seconds)
        params = _merge_require_approval_params(hook_action_key, params, text, timeout_seconds)
        if hook_action_key == "run_command":
            if not (params and params.get("command")):
                return "[Error]: run_command requires command."
        elif hook_action_key == "run_workflow":
            if not (params and params.get("workflow_id")):
                return (
                    "[Error]: run_workflow requires params with a workflow_id, "
                    "e.g. params={'workflow_id': 'my_workflow'}."
                )
        elif hook_action_key in _TEXT_ACTIONS:
            if not text and not params:
                return f"[Error]: {hook_action_key} requires text."
        elif hook_action_key != "require_approval" and not params:
            # require_approval is legal bare: empty conditions = always ask,
            # default prompt and window.
            return f"[Error]: {hook_action_key} requires params."
        return _hook_create(
            name=name, event=event, action=hook_action_key, text=text, params=params,
            matcher=matcher, fire_conditions=fire_conditions, once=once,
            single_use=single_use, scope=scope,
            config=config,
        )

    if action_key == "update":
        if not hook_id:
            return "[Error]: update requires hook_id."
        if event is not None and event not in _EVENTS:
            return f"[Error]: event must be one of: {', '.join(_EVENTS)}."
        existing = _get_hook_manager().get_hook(get_user_id(config), hook_id)
        # Gate a switch TO a gated action AND any behavior edit of an existing
        # gated hook; enabled/name-only updates stay ungated (shared rule in
        # ``gated_update_action`` so the surfaces cannot drift).
        from ..core.hook_manager import gated_update_action
        touched = {
            key
            for key, value in {
                "name": name, "event": event, "text": text, "params": params,
                "matcher": matcher, "scope": scope, "enabled": enabled,
                "command": command, "timeout_seconds": timeout_seconds,
                "fire_conditions": fire_conditions, "once": once,
                "single_use": single_use,
            }.items()
            if value is not None
        }
        gate_on = gated_update_action(
            getattr(existing.logic, "action", None) if existing is not None else None,
            hook_action_key if hook_action is not None else None,
            touched,
        )
        if gate_on is not None:
            gate = _gated_action_error(gate_on, config)
            if gate is not None:
                return gate
        # Resolve the effective action + merge onto stored params from the
        # existing hook, so editing a run_command hook's command without
        # re-stating the action works and does not reset timeout_seconds.
        params = _merge_run_command_params(
            hook_action_key if hook_action is not None else None,
            params, command, timeout_seconds,
            existing_logic=(existing.logic if existing is not None else None),
        )
        params = _merge_require_approval_params(
            hook_action_key if hook_action is not None else None,
            params, text, timeout_seconds,
            existing_logic=(existing.logic if existing is not None else None),
        )
        return _hook_update(
            hook_id=hook_id, name=name, event=event,
            action=(hook_action_key if hook_action is not None else None),
            text=text, params=params, matcher=matcher,
            fire_conditions=fire_conditions, once=once, single_use=single_use,
            enabled=enabled, scope=scope,
            config=config,
        )

    if action_key == "delete":
        if not hook_id:
            return "[Error]: delete requires hook_id."
        return _hook_delete(hook_id=hook_id, config=config)

    if action_key == "install":
        if not template_id:
            return (
                "[Error]: install requires template_id. See "
                "hook_info(action='templates') for the catalog."
            )
        return _hook_install(
            template_id=template_id, text=text, scope=scope, enabled=enabled,
            config=config,
        )

    return "[Error]: action must be one of: create, update, delete, install."


@tool
def hook_info(
    action: str = "list",
    hook_id: Optional[str] = None,
    current_thread_only: bool = False,
    limit: int = 20,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """List, inspect, or debug lifecycle hooks.

    Actions: "list" for hook summaries, "detail" for one hook's full config,
    "test" for a dry-run render of a hook's text against sample data (no
    fire; it never evaluates the matcher or any conditions), "log" for recent
    executions, "templates" for the bundled template catalog (install one
    with hook_config(action="install", template_id=...)).

    Reading the log. An entry is written whenever a hook is SELECTED for an
    event (right event, matcher matched), whether or not its fire_conditions
    held. So: "no_op" means it was selected and did nothing (its
    fire_conditions did not hold, a once hook had already fired, the text
    came out empty, or the action's own conditions did not match the call).
    "ok" on notify, create_todo or webhook means it was dispatched, not that
    the message, TODO or request went through (a refused or failed delivery
    still reads ok, and so does one whose fire_conditions did not hold).
    error, timeout, illegal and saturated entries say why in their detail.
    NO entry means it was never selected: wrong event, a matcher naming no
    real tool, disabled, another thread's scope, or a tool-event hook made
    during the turn that is still running. The log keeps the last 200
    entries per user across all hooks, so an old entry may have rolled off.

    Args:
        action: "list", "detail", "test", "log", or "templates".
        hook_id: Required for detail/test; optional filter for log.
        current_thread_only: List only hooks that apply to this thread.
        limit: Max execution entries for log (default 20).
    """
    action_key = (action or "list").strip().lower()

    if action_key == "list":
        return _hook_list(current_thread_only=current_thread_only, config=config)

    if action_key in {"detail", "test"}:
        if not hook_id:
            return f"[Error]: {action_key} requires hook_id."
        return _hook_inspect(hook_id=hook_id, action=action_key, config=config)

    if action_key == "log":
        return _hook_log(hook_id=hook_id, limit=limit, config=config)

    if action_key == "templates":
        return _hook_templates()

    return "[Error]: action must be one of: list, detail, test, log, templates."


# Grouped export for CATALOG_TOOLS registration (opt-in).
HOOK_TOOLS = [
    hook_config,
    hook_info,
]


# Register this tool family for catalog auto-discovery (backlog #51).
register_tool_group(ToolGroup(name="hook", tools=tuple(HOOK_TOOLS)))
