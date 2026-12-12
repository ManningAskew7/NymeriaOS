"""Trigger tools for Nymeria -- event-driven automation.

Triggers react to external events (webhooks, API changes, incoming data).
They complement recurring TODOs, which handle time-based autonomous work.
"""
from .registry import ToolGroup, register_tool_group

import json
import logging
from typing import Annotated, Any, List, Literal, Optional, cast, get_args

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from ..core.conditions import ConditionOperator
from ..core.time_utils import utc_now
from ..core.trigger_manager import (
    TriggerAction,
    create_todo_config_error,
    TriggerCondition,
    TriggerManager,
    _safe_format,
    describe_parked,
    describe_resume,
    summarize_event,
)
from .utils import get_effective_thread_id, get_thread_id_or_none, get_user_id

logger = logging.getLogger(__name__)

# How many parked failed events the detail view lists (#265).
_PARKED_SHOWN = 5

# Global trigger manager instance (initialized lazily)
_trigger_manager: Optional[TriggerManager] = None


def _get_trigger_manager() -> TriggerManager:
    """Get or create the global trigger manager."""
    global _trigger_manager
    if _trigger_manager is None:
        from ..config import get_settings
        settings = get_settings()
        _trigger_manager = TriggerManager(settings.data_dir)
    return _trigger_manager


def _parse_conditions(conditions: list) -> List[TriggerCondition]:
    """Parse a list of dicts into TriggerCondition objects."""
    return [
        TriggerCondition(
            field=c["field"],
            operator=c.get("operator", "contains"),
            value=c.get("value", ""),
            case_sensitive=c.get("case_sensitive", False),
        )
        for c in conditions
    ]


# Built from the type the validator uses, so the list an error message
# offers cannot drift from the operators that are accepted.
_CONDITION_SHAPE_HINT = (
    'Each condition is {"field": "<event field>", "operator": "<one of '
    f"{', '.join(get_args(ConditionOperator))}"
    '>", "value": "<a string, numbers included>"}.'
)


_ACTION_TYPES = ("agent_prompt", "notify", "create_todo", "run_workflow")


def _source_default_prompt(source_type: str) -> str:
    """The source's own agent-prompt template ("" when it has none)."""
    if not source_type:
        return ""
    from ..triggers.sources import get_source

    return getattr(get_source(source_type), "default_prompt_template", "") or ""


def _action_config_error(
    action_type: str, action_config: dict, source_type: str = ""
) -> Optional[str]:
    """Why ``action_config`` cannot serve ``action_type``, or None.

    One check for create AND update: an update that swaps the action type
    while keeping the old config used to be saved unchecked, so a trigger
    switched to ``notify`` fired a placeholder message from then on.
    """
    if action_type not in _ACTION_TYPES:
        # Otherwise the model sees a raw pydantic validation dump.
        return (
            f"action_type must be one of {', '.join(_ACTION_TYPES)}, got "
            f"{action_type!r}."
        )
    if (
        action_type == "agent_prompt"
        and not action_config.get("prompt_template")
        and not action_config.get("prompt")
        and not _source_default_prompt(source_type)
    ):
        return "agent_prompt requires 'prompt_template' in action_config."
    if action_type == "notify" and not action_config.get("message_template"):
        return "notify requires 'message_template' in action_config."
    if action_type == "create_todo":
        todo_error = create_todo_config_error(action_config)
        if todo_error:
            return f"{todo_error}."
    if action_type == "run_workflow":
        return _run_workflow_action_error(action_config)
    return None


def _run_workflow_action_error(action_config: dict) -> Optional[str]:
    """Bind-time validation for the run_workflow action type."""
    from ..core.workflows.tool_runtime import workflow_binding_error

    workflow_id = str((action_config or {}).get("workflow_id") or "").strip()
    if not workflow_id:
        return "run_workflow requires 'workflow_id' in action_config."
    params = (action_config or {}).get("params") or {}
    if not isinstance(params, dict):
        return "run_workflow 'params' must be a dict."
    return workflow_binding_error(workflow_id, params, allow_event=True)


def _trigger_create(
    name: str,
    source_type: str,
    action_type: str,
    action_config: dict,
    source_config: Optional[dict] = None,
    cooldown_seconds: int = 0,
    conditions: Optional[list[dict]] = None,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Create a new event trigger for automated responses to external events.

    Triggers fire when an external event occurs (webhook POST, etc.) and
    execute an action automatically.  The trigger is automatically bound to
    the current thread; when it fires, the prompt/notification arrives here.

    Args:
        name: Human-friendly trigger name (e.g. "Wake-up morning briefing").
        source_type: Event source type.  Use "webhook" for HTTP push triggers.
            Call trigger_info(action="sources") to see all available sources.
        action_type: What to do when the trigger fires.
            "agent_prompt": send a prompt to yourself (most powerful).
            "notify": send a notification to the user (no LLM call).
            "create_todo": create a TODO item (no LLM call).
            "run_workflow": run a published workflow tool (no LLM call).
        action_config: Action-specific configuration dict.
            agent_prompt: {"prompt_template": "..."} (an outlook_email trigger may
                omit it: its default prompt carries sender, subject, body,
                email id and conversation id)
            notify: {"message_template": "...", "platform": "auto"}
            create_todo: {"task_template": "...", "scheduled_for": "...",
            "notes_template": "..."}. The TODO is filed on the trigger's
            bound thread (this thread when created here), so nym_todo_list
            shows it there. scheduled_for is optional (a relative "1h" is
            counted from each fire; an absolute "2026-09-02 09:00" gives
            every fire the same wake); omitting it creates a plain
            unscheduled reference TODO there, which goes stale for the
            watchdog like any TODO (a busy source should schedule or close
            them). notes_template is optional and renders with the same
            {placeholders} as task_template.
            run_workflow: {"workflow_id": "...", "params": {...}}. The raw
            event dict is passed as the workflow's 'event' parameter when
            its signature declares one; the workflow must be approved and
            every required parameter covered by params/event/defaults. The
            fire never delivers output anywhere by itself; the workflow
            must deliver explicitly (nym.thread / nym.notify).
            Templates support {variable} interpolation from event data.
        source_config: Source-specific config. Webhooks require
            {"secret": "mykey"} for public fire requests.
        cooldown_seconds: Minimum seconds between trigger firings (0 = no cooldown).
        conditions: Optional list of filter conditions (AND logic). Each condition
            is a dict with keys: field, operator, value, case_sensitive.
            Operators: "equals", "not_equals", "contains", "starts_with", "matches_regex".
            Example: [{"field": "priority", "operator": "equals", "value": "high"}]

    Returns:
        Success message with trigger ID and webhook URL, or error.

    Examples:
        trigger_config(action="create", name="Deploy alert", source_type="webhook",
            action_type="agent_prompt",
            action_config={"prompt_template": "Deploy event: {message}. Summarize and notify."},
            source_config={"secret": "my-shared-secret"})
        trigger_config(action="create", name="RSS monitor", source_type="rss",
            action_type="notify",
            action_config={"message_template": "New post: {title} -- {link}"},
            source_config={"url": "https://example.com/feed"},
            conditions=[{"field": "title", "operator": "contains", "value": "release"}])
    """
    user_id = get_user_id(config)
    manager = _get_trigger_manager()

    # Always bind to the current thread; fall back to auto-generated thread
    # only from default. Dream shadow threads retarget to their PARENT (same
    # contract as the memory/TODO tools), so a trigger created during a dream
    # never binds to the disposable shadow.
    thread_id = get_effective_thread_id(config)
    if thread_id == "default":
        thread_id = None

    # Validate source type early for specific error messages
    from ..triggers.sources import get_source, AVAILABLE_SOURCES

    source = get_source(source_type)
    if source is None:
        available = ", ".join(AVAILABLE_SOURCES.keys()) if AVAILABLE_SOURCES else "none"
        return f"[Error]: Unknown source type '{source_type}'. Available: {available}"

    ok, msg = source.validate_config(source_config or {})
    if not ok:
        return f"[Error]: Invalid source config for '{source_type}': {msg}"

    # Validate action config
    action_error = _action_config_error(action_type, action_config, source_type)
    if action_error:
        return f"[Error]: {action_error}"

    # Parse conditions
    condition_objects = None
    if conditions:
        try:
            condition_objects = _parse_conditions(conditions)
        except (KeyError, TypeError, ValueError) as e:
            # ValueError covers pydantic's ValidationError: an operator outside
            # the set, or a value that is not a string.
            return f"[Error]: Invalid conditions: {e}. {_CONDITION_SHAPE_HINT}"

    action = TriggerAction(
        type=cast(
            Literal["agent_prompt", "notify", "create_todo", "run_workflow"],
            action_type,
        ),
        config=action_config,
    )
    from ..triggers.sources import MaskedSecretRejected, SourceSetupRefused

    try:
        trigger = manager.add_trigger(
            user_id=user_id,
            name=name,
            source_type=source_type,
            source_config=source_config or {},
            action=action,
            cooldown_seconds=cooldown_seconds,
            created_by="agent",
            thread_id=thread_id,
            conditions=condition_objects,
        )
    except (MaskedSecretRejected, SourceSetupRefused) as e:
        return f"[Error]: {e}"

    if trigger is None:
        return "[Error]: Failed to create trigger (at trigger limit, or internal error)."

    result = f"[Success]: Created trigger '{name}' (ID: {trigger.id})"
    if source_type == "webhook":
        result += f"\nWebhook URL: POST /triggers/fire/{trigger.id}"
        if trigger.source_config.get("secret"):
            result += "?secret=<configured>"
    result += f"\nAction: {action_type}"
    result += f"\nThread: {trigger.thread_id}"
    if cooldown_seconds:
        result += f"\nCooldown: {cooldown_seconds}s"
    if conditions:
        result += f"\nConditions: {len(conditions)} filter(s) active"
    note = source.creation_note
    if note:
        result += f"\nNote: {note}"
    return result


def _trigger_list(
    enabled_only: bool = False,
    current_thread_only: bool = False,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """List all event triggers with their status, health, and configuration.

    Args:
        enabled_only: If True, only show enabled triggers.
        current_thread_only: If True, only show triggers bound to this thread.

    Returns:
        Formatted list of triggers with status, health, and thread info.
    """
    user_id = get_user_id(config)
    manager = _get_trigger_manager()
    triggers = manager.get_triggers(user_id)

    if enabled_only:
        # Filters on `enabled` (the user's own toggle), NOT on whether the
        # trigger is currently running: an auto-paused trigger is one the
        # user did not switch off, so hiding it here would hide exactly the
        # broken triggers this filter's user most needs to see. Each row
        # says PAUSED, so nothing is misreported by keeping it.
        triggers = [t for t in triggers if t.enabled]

    if current_thread_only:
        # Effective thread: dream shadows filter by their parent's triggers.
        thread_id = get_effective_thread_id(config)
        triggers = [t for t in triggers if t.thread_id == thread_id]

    if not triggers:
        msg = "[Info]: No triggers found"
        if current_thread_only:
            msg += " for this thread"
        msg += ". Use trigger_config(action='create') to set one up."
        return msg

    lines = [f"Triggers ({len(triggers)} total):"]
    for t in triggers:
        # PAUSED outranks ON in this label on purpose: an auto-paused
        # trigger is still `enabled`, so showing it as ON would report a
        # trigger that cannot run as one that does.
        if t.auto_paused_at is not None:
            status = "PAUSED"
        else:
            status = "ON" if t.enabled else "OFF"
        last = t.last_fired.strftime("%Y-%m-%d %H:%M") if t.last_fired else "never"
        lines.append(
            f"  [{t.id}] {status} | {t.name}\n"
            f"    Source: {t.source_type} | Action: {t.action.type} | "
            f"Fired: {t.fire_count}x (last: {last})\n"
            f"    Thread: {t.thread_id} | Health: {t.health_status}"
        )
        if t.auto_paused_at is not None:
            lines.append(
                f"    Auto-paused after {t.action_failures} failed action(s)"
                f"{' (still enabled)' if t.enabled else ' (also disabled)'}: "
                f"fix the cause, then trigger_config(action=\"resume\", "
                f"trigger_id=\"{t.id}\")"
            )
        if t.cooldown_seconds:
            lines.append(f"    Cooldown: {t.cooldown_seconds}s")
        if t.conditions:
            lines.append(f"    Conditions: {len(t.conditions)} filter(s)")
        if t.pending_events:
            lines.append(f"    Pending: {len(t.pending_events)} deferred event(s)")
        if t.failed_events:
            lines.append(f"    Awaiting retry: {describe_parked(t.failed_events)}")
        if t.last_error:
            lines.append(f"    Last error: {t.last_error[:100]}")
    return "\n".join(lines)


def _trigger_update(
    trigger_id: str,
    name: Optional[str] = None,
    enabled: Optional[bool] = None,
    source_config: Optional[dict] = None,
    action_type: Optional[str] = None,
    action_config: Optional[dict] = None,
    cooldown_seconds: Optional[int] = None,
    conditions: Optional[list[dict]] = None,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Update an existing trigger's configuration or enable/disable it.

    Deliberately has NO thread_id: re-pointing a trigger at another thread
    is authenticated-surface only (REST/CLI), where the caller's thread
    access can be checked. ``_trigger_create`` withholds the same argument
    for the same reason, auto-binding to the current thread instead: an
    unguarded bind lets a trigger be aimed at a guessed shared-channel
    thread and fired through the unauthenticated webhook route.

    Args:
        trigger_id: The 8-char trigger ID.
        name: New display name (optional).
        enabled: Enable (True) or disable (False) the trigger (optional).
        source_config: Updated source configuration (optional).
        action_type: New action type (optional).
        action_config: New action config (optional).
        cooldown_seconds: New cooldown in seconds (optional).
        conditions: New filter conditions (optional). Pass an empty list []
            to clear all conditions. Each condition is a dict with keys:
            field, operator, value, case_sensitive.
    Returns:
        Success or error message.
    """
    user_id = get_user_id(config)
    manager = _get_trigger_manager()

    kwargs: dict[str, Any] = {}
    if name is not None:
        kwargs["name"] = name
    if enabled is not None:
        kwargs["enabled"] = enabled
    if source_config is not None:
        kwargs["source_config"] = source_config
    if cooldown_seconds is not None:
        kwargs["cooldown_seconds"] = cooldown_seconds

    if conditions is not None:
        try:
            kwargs["conditions"] = _parse_conditions(conditions) if conditions else []
        except (KeyError, TypeError, ValueError) as e:
            return f"[Error]: Invalid conditions: {e}. {_CONDITION_SHAPE_HINT}"

    if action_type is not None or action_config is not None:
        existing = manager.get_trigger(user_id, trigger_id)
        if existing is None:
            return f"[Error]: Trigger '{trigger_id}' not found."
        new_type = action_type or existing.action.type
        new_config = action_config if action_config is not None else existing.action.config
        # The create path checks this; an update swapping the action in must
        # too, or the fire falls back to a placeholder (#411 for create_todo).
        action_error = _action_config_error(new_type, new_config, existing.source_type)
        if action_error:
            hint = (
                " action_config replaces the whole stored config, and changing "
                "action_type does not carry the old config over: send the "
                "complete action_config for the new type."
            )
            return f"[Error]: {action_error}{hint}"
        kwargs["action"] = TriggerAction(
            type=cast(
                Literal["agent_prompt", "notify", "create_todo", "run_workflow"],
                new_type,
            ),
            config=new_config,
        )

    if not kwargs:
        return "[Error]: No updates specified."

    # Name any secret we are about to KEEP rather than overwrite, so the
    # answer distinguishes "your new secret was saved" from "the fingerprint
    # you echoed was discarded". Computed before the write, since the restore
    # itself happens inside update_trigger.
    kept_secrets: list[str] = []
    if isinstance(kwargs.get("source_config"), dict):
        from ..triggers.sources import (
            get_source,
            restore_unchanged_secrets,
            unchanged_secret_keys,
        )

        existing = manager.get_trigger(user_id, trigger_id)
        if existing is not None:
            kept_secrets = unchanged_secret_keys(
                existing.source_type,
                kwargs["source_config"],
                existing.source_config,
            )
            # source_config REPLACES the stored dict, so validate the whole
            # incoming config as create does (and as the REST PATCH does):
            # an update that drops a required field, or sets a value the
            # source does not accept, is refused rather than stored. Secrets
            # echoed as their fingerprint are put back first so the source
            # validates the real value.
            source = get_source(existing.source_type)
            if source is not None:
                ok, msg = source.validate_config(
                    restore_unchanged_secrets(
                        existing.source_type,
                        kwargs["source_config"],
                        existing.source_config,
                    )
                )
                if not ok:
                    return (
                        f"[Error]: Invalid source config for "
                        f"'{existing.source_type}': {msg}. source_config "
                        f"replaces the whole stored config, so send every "
                        f"field the trigger needs, not only the changed one."
                    )

    ok = manager.update_trigger(user_id, trigger_id, **kwargs)
    if ok:
        parts = [f"[Success]: Trigger {trigger_id} updated."]
        if kept_secrets:
            parts.append(
                f"({', '.join(kept_secrets)} unchanged: you sent the "
                f"fingerprint, so the stored value was kept.)"
            )
        if conditions is not None:
            parts.append(f"Conditions: {len(kwargs.get('conditions', []))} filter(s)")
        return " ".join(parts)
    return f"[Error]: Trigger '{trigger_id}' not found."


def _trigger_resume(
    trigger_id: str,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Clear a trigger's auto-pause and its failure history.

    Args:
        trigger_id: The 8-char trigger ID to resume.

    Returns:
        Success or error message.
    """
    user_id = get_user_id(config)
    manager = _get_trigger_manager()

    summary = manager.resume_trigger(user_id, trigger_id)
    if summary is None:
        return f"[Error]: Trigger '{trigger_id}' not found."

    return f"[Success]: {describe_resume(trigger_id, summary)}"


def _trigger_discard_failed(
    trigger_id: str,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Drop a trigger's parked failed events (#265)."""
    user_id = get_user_id(config)
    discarded = _get_trigger_manager().discard_failed_events(user_id, trigger_id)
    if discarded is None:
        return f"[Error]: Trigger '{trigger_id}' not found."
    if not discarded:
        return f"[Success]: Trigger {trigger_id} had no failed events waiting."
    # Name what went, so the transcript keeps a record of it.
    lines = [
        f"[Success]: Discarded {len(discarded)} failed event(s) from trigger "
        f"{trigger_id}. They will not be retried."
    ]
    lines += [f"  - {summarize_event(p.event)}" for p in discarded[:_PARKED_SHOWN]]
    if len(discarded) > _PARKED_SHOWN:
        lines.append(f"  ... and {len(discarded) - _PARKED_SHOWN} more")
    return "\n".join(lines)


def _trigger_delete(
    trigger_id: str,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Delete a trigger permanently, with the thread it made for itself.

    Args:
        trigger_id: The 8-char trigger ID to delete.

    Returns:
        Success or error message. A trigger that owns its ``trigger-<uuid>``
        thread takes that thread with it (TODOs included, #504); a bound
        thread is left alone. The message says which.
    """
    from ..config import get_settings
    from ..core.agent import get_current_agent
    from ..core.trigger_deletion import delete_trigger_with_owned_thread

    user_id = get_user_id(config)
    manager = _get_trigger_manager()
    agent = get_current_agent()
    # The turn making this call: its own thread, plus the parent a dream
    # shadow turn acts for (the thread-scoped tools' retarget), so a dream
    # cannot cascade its parent out from under its own running shadow.
    calling = {get_thread_id_or_none(config), get_effective_thread_id(config, agent)}
    calling.discard(None)

    result = delete_trigger_with_owned_thread(
        agent,
        get_settings(),
        manager,
        user_id,
        trigger_id,
        calling_thread_ids={t for t in calling if t},
    )
    if result is None:
        return f"[Error]: Trigger '{trigger_id}' not found."
    return f"[Success]: {result.summary()}"


def _trigger_inspect(
    trigger_id: str,
    action: str = "detail",
    limit: int = 10,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Inspect a trigger: view details, test with sample data, or check execution history.

    Three modes via the action parameter:

      action="detail" (default): Full trigger configuration, health status,
          conditions, pending events, and thread binding info.

      action="test": Dry-run the trigger with sample event data. Shows
          the rendered action output and whether conditions would pass.
          Does NOT actually fire the trigger.

      action="history": Show recent execution history for this trigger,
          including status, duration, and error messages.

    Args:
        trigger_id: The 8-char trigger ID to inspect.
        action: "detail", "test", or "history".
        limit: Max executions to return for history mode (default 10, max 50).

    Returns:
        Formatted trigger details, test results, or execution history.

    Examples:
        trigger_info(action="detail", trigger_id="a1b2c3d4")
        trigger_info(action="test", trigger_id="a1b2c3d4")
        trigger_info(action="history", trigger_id="a1b2c3d4", limit=5)
    """
    user_id = get_user_id(config)
    manager = _get_trigger_manager()

    if action == "detail":
        return _inspect_detail(manager, user_id, trigger_id)
    elif action == "test":
        return _inspect_test(manager, user_id, trigger_id)
    elif action == "history":
        return _inspect_history(manager, user_id, trigger_id, min(max(limit, 1), 50))
    else:
        return f"[Error]: Unknown action '{action}'. Use 'detail', 'test', or 'history'."


def _watching_line(trigger: Any) -> str:
    """What the trigger's source says it is watching right now ("" for none).

    A source whose saved state decides whether it can still fire (a one-time
    price alert that already fired) is otherwise indistinguishable from an
    armed one: both read ENABLED and healthy.
    """
    from ..triggers.sources import get_source

    describe = getattr(get_source(trigger.source_type), "describe_state", None)
    if not callable(describe):
        return ""
    try:
        return str(describe(trigger.source_config, trigger.state) or "")
    except Exception:  # noqa: BLE001 - a status line must never cost the detail view
        logger.warning("[TRIGGER] %s: describe_state failed", trigger.id, exc_info=True)
        return ""


def _inspect_detail(manager: TriggerManager, user_id: str, trigger_id: str) -> str:
    trigger = manager.get_trigger(user_id, trigger_id)
    if trigger is None:
        return f"[Error]: Trigger '{trigger_id}' not found."

    # PAUSED outranks ENABLED, same rule as the list view: an auto-paused
    # trigger is still `enabled` and still does nothing.
    if trigger.auto_paused_at is not None:
        status = "PAUSED"
    else:
        status = "ENABLED" if trigger.enabled else "DISABLED"
    last = trigger.last_fired.strftime("%Y-%m-%d %H:%M:%S") if trigger.last_fired else "never"
    created = trigger.created_at.strftime("%Y-%m-%d %H:%M:%S")

    # Secrets are fingerprinted, never printed (#307). This view is the
    # ordinary answer to "why is my webhook rejecting me", so before this it
    # dropped the shared secret that authenticates the public fire endpoint
    # into the transcript, and from there into checkpoints, compaction
    # summaries, the RAG index and any chat surface relaying the turn.
    from ..triggers.sources import redact_source_config, redacted_secret_keys

    masked_config = redact_source_config(trigger.source_type, trigger.source_config)
    masked_keys = redacted_secret_keys(trigger.source_type, trigger.source_config)

    lines = [
        f"Trigger: {trigger.name} [{trigger.id}]",
        f"  Status: {status} | Health: {trigger.health_status}",
        f"  Source: {trigger.source_type}",
        f"  Source config: {json.dumps(masked_config)}",
        f"  Action: {trigger.action.type}",
        f"  Action config: {json.dumps(trigger.action.config)}",
        f"  Thread: {trigger.thread_id}",
        f"  Cooldown: {trigger.cooldown_seconds}s",
        f"  Fired: {trigger.fire_count}x (last: {last})",
        f"  Created: {created} by {trigger.created_by}",
    ]
    if trigger.conditions:
        lines.append(f"  Conditions ({len(trigger.conditions)}):")
        for c in trigger.conditions:
            cs = " (case-sensitive)" if c.case_sensitive else ""
            lines.append(f"    - {c.field} {c.operator} '{c.value}'{cs}")
    watching = _watching_line(trigger)
    if watching:
        lines.append(f"  Watching: {watching}")
    if trigger.auto_paused_at is not None:
        paused = trigger.auto_paused_at.strftime("%Y-%m-%d %H:%M")
        lines.append(
            f"  Auto-paused {paused} after {trigger.action_failures} failed "
            f"action(s)"
            f"{' (still enabled)' if trigger.enabled else ' (also disabled)'}: "
            f"fix the cause, then trigger_config(action=\"resume\", "
            f"trigger_id=\"{trigger.id}\")"
        )
    elif trigger.action_failures:
        from ..config import get_settings

        lines.append(
            f"  Action failures: {trigger.action_failures} (auto-pauses at "
            f"{get_settings().trigger_failure_pause_after})"
        )
    if trigger.pending_events:
        lines.append(f"  Pending events: {len(trigger.pending_events)}")
    if trigger.failed_events:
        lines.append(
            f"  Awaiting retry: {describe_parked(trigger.failed_events)} "
            f"(oldest kept since {trigger.failed_events[0].first_failed_at.isoformat()}; "
            f'trigger_config(action="discard_failed") drops them)'
        )
        shown = trigger.failed_events[:_PARKED_SHOWN]
        for parked in shown:
            attempts = (
                f"{parked.attempts} failed attempt(s)"
                if parked.attempts
                # Deferred on a busy thread or held by a pause: deliverable.
                else "not yet attempted"
            )
            lines.append(f"    - {attempts}: {summarize_event(parked.event)}")
        if len(trigger.failed_events) > len(shown):
            lines.append(f"    ... and {len(trigger.failed_events) - len(shown)} more")
    if trigger.last_error:
        # Name the PLANE on both counters. They count different things
        # (polling vs the action that ran), so an unlabelled pair reads as a
        # contradiction: "auto-paused after 5 failed actions" sitting beside
        # "consecutive errors: 0" is honest but unreadable. Measured on a
        # live probe, where a reader took it for a bug.
        if trigger.last_error_at:
            stamp = trigger.last_error_at.strftime("%Y-%m-%d %H:%M")
            lines.append(f"  Last error ({stamp}): {trigger.last_error}")
        else:
            lines.append(f"  Last error: {trigger.last_error}")
        lines.append(f"  Consecutive source errors: {trigger.consecutive_errors}")
    if masked_keys:
        # Say it plainly, because a fingerprint looks like a value. Without
        # this line a reader can take `QA-C...1d0` for the secret itself and
        # try to authenticate with it.
        lines.append(
            f"  Note: {', '.join(masked_keys)} shown as a fingerprint "
            f"(first/last characters), not the real value, which is never "
            f"displayed. To change one, set a new value."
        )
    return "\n".join(lines)


def _inspect_test(manager: TriggerManager, user_id: str, trigger_id: str) -> str:
    trigger = manager.get_trigger(user_id, trigger_id)
    if trigger is None:
        return f"[Error]: Trigger '{trigger_id}' not found."

    from ..triggers.sources import get_source

    source = get_source(trigger.source_type)
    if source is None:
        return f"[Error]: Source '{trigger.source_type}' not available."

    sample_event = source.get_sample_event(trigger.source_config)
    template_vars = {
        **sample_event,
        "trigger_id": trigger.id,
        "trigger_name": trigger.name,
        "fired_at": utc_now().isoformat(),
    }

    action_cfg = trigger.action
    if action_cfg.type == "agent_prompt":
        template = action_cfg.config.get("prompt_template") or action_cfg.config.get("prompt") or ""
        rendered = _safe_format(template, template_vars)
    elif action_cfg.type == "notify":
        rendered = _safe_format(action_cfg.config.get("message_template", ""), template_vars)
    elif action_cfg.type == "create_todo":
        rendered = _safe_format(action_cfg.config.get("task_template", ""), template_vars)
        if action_cfg.config.get("notes_template"):
            rendered += "\n  Notes: " + _safe_format(
                str(action_cfg.config["notes_template"]), template_vars
            )
    elif action_cfg.type == "run_workflow":
        wf_id = action_cfg.config.get("workflow_id", "?")
        wf_params = action_cfg.config.get("params") or {}
        rendered = (
            f"run workflow '{wf_id}' with params {json.dumps(wf_params)} "
            "(the sample event would be passed as 'event' if declared); dry "
            "run only, nothing executed"
        )
    else:
        rendered = "(unknown action type)"

    conditions_pass = True
    if trigger.conditions:
        conditions_pass = manager._evaluate_conditions(sample_event, trigger.conditions)

    lines = [
        f"Test results for '{trigger.name}' [{trigger.id}]:",
        f"  Sample event: {json.dumps(sample_event)}",
        f"  Action type: {action_cfg.type}",
        f"  Rendered output: {rendered}",
        f"  Available variables: {', '.join(f'{{{k}}}' for k in template_vars.keys())}",
        f"  Conditions pass: {'YES' if conditions_pass else 'NO'}",
    ]
    if action_cfg.type == "create_todo":
        # The one fact #411 changed: where the TODO lands.
        target = trigger.thread_id or f"trigger-{trigger.id}"
        lines.insert(4, f"  Target thread: {target}")
    if not conditions_pass and trigger.conditions:
        lines.append("  (Conditions would BLOCK this sample event from firing)")
    return "\n".join(lines)


def _inspect_history(manager: TriggerManager, user_id: str, trigger_id: str, limit: int) -> str:
    executions = manager.get_executions(user_id, trigger_id=trigger_id, limit=limit)
    if not executions:
        return f"[Info]: No execution history for trigger '{trigger_id}'."

    lines = [f"Execution history for {trigger_id} ({len(executions)} entries):"]
    for ex in executions:
        ts = ex.get("timestamp", "?")
        status = ex.get("status", "?")
        duration = ex.get("duration_seconds", "?")
        events = ex.get("event_count", 1)
        action_type = ex.get("action_type", "?")
        error = ex.get("error_message")
        summary = ex.get("events_summary", "")[:80]
        response = ex.get("response_summary") or ""

        line = f"  [{ts}] {status} | {action_type} | {events} event(s) | {duration}s"
        if summary:
            line += f"\n    Summary: {summary}"
        if response:
            line += f"\n    Response: {response[:200]}"
        if error:
            line += f"\n    Error: {error}"
        lines.append(line)
    return "\n".join(lines)


def _trigger_sources_info() -> str:
    """Get detailed information about all available trigger sources.

    Returns a formatted description of each trigger source including
    config fields, template variables, and example configurations.
    Use this when helping users set up new triggers.

    Returns:
        Formatted source catalog with config schemas and examples.
    """
    from ..triggers.sources import AVAILABLE_SOURCES

    if not AVAILABLE_SOURCES:
        return "[Info]: No trigger sources registered."

    lines = ["Available Trigger Sources:\n"]
    for name, source in AVAILABLE_SOURCES.items():
        lines.append(f"## {name}")
        lines.append(f"  {source.description}")
        lines.append(f"  Category: {source.category}")
        if source.requires_auth:
            lines.append(f"  Requires: {source.requires_auth} authentication")
        if source.template_variables:
            vars_str = ", ".join(f"{{{v}}}" for v in source.template_variables)
            lines.append(f"  Template variables: {vars_str}")
        if source.example_config:
            lines.append(f"  Example config: {json.dumps(source.example_config)}")
        if source.config_schema:
            lines.append("  Config fields:")
            for field_name, field_def in source.config_schema.items():
                req = " (required)" if field_def.get("required") else ""
                default = f" [default: {field_def.get('default')}]" if "default" in field_def else ""
                allowed = field_def.get("enum")
                # "one of" only where the source refuses other values. The
                # rest are the GUI's option lists: a mail folder also takes a
                # custom folder name, so calling that a closed set would have
                # the agent refuse a request the source supports.
                label = "one of" if field_def.get("strict") else "common values"
                choices = (
                    f" [{label}: {', '.join(str(v) for v in allowed)}]"
                    if allowed
                    else ""
                )
                desc = field_def.get("description", "")
                lines.append(f"    - {field_name}{req}: {desc}{choices}{default}")
        lines.append("")
    return "\n".join(lines)


@tool
def trigger_config(
    action: str,
    trigger_id: Optional[str] = None,
    name: Optional[str] = None,
    source_type: Optional[str] = None,
    action_type: Optional[str] = None,
    action_config: Optional[dict] = None,
    source_config: Optional[dict] = None,
    cooldown_seconds: Optional[int] = None,
    conditions: Optional[list[dict]] = None,
    enabled: Optional[bool] = None,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Create, update, delete, or resume event triggers.

    A trigger reacts to an EXTERNAL event (a webhook delivery, a feed item,
    a polled URL, a chat or mail message). There is no clock or schedule
    source: for "every morning" or "in two hours" use nym_todo with
    scheduled_for and recurrence, not a trigger.

    Use action="create" for a new trigger, action="update" to change one,
    action="delete" to remove one (a thread it made for itself goes with it,
    along with the TODOs on that thread), and action="resume" to restart one
    that was auto-paused after repeated failures (it also clears a failing
    health state, so polling returns to full rate at once). Failed events
    are kept and retried; action="discard_failed" drops them.
    trigger_info(action="sources") lists each source's config fields and
    template variables; call it before create. The source type cannot be
    changed by update: delete and create again.

    A trigger binds to the thread it is created from, and that is where its
    prompt or TODO lands; there is no thread argument. Created from the
    default thread it gets a new thread of its own (the result names it). To
    aim one at a particular conversation, create it from that conversation.

    A trigger whose action keeps failing is auto-paused: it stops polling
    and stops firing, while its enabled flag stays as the user left it. So
    "enabled" alone does not mean a trigger is running; check the paused
    state in trigger_info(action="list"). Fix the failure BEFORE resuming,
    or it pauses again. One gap: a WEBHOOK trigger with an agent_prompt
    action is outside this machinery. Its failed turns are not counted, not
    retried and never pause it, and its history row says success even when
    the turn it started ended in an error, so for that pairing check the
    thread itself.

    Args:
        action: "create", "update", "delete", "resume", or "discard_failed".
        trigger_id: Required for update/delete/resume/discard_failed.
        name: Trigger display name.
        source_type: Event source type for create, such as "webhook".
        action_type: "agent_prompt" (a prompt to this thread's agent),
            "notify" (a message to the user, no LLM), "create_todo" (no LLM),
            or "run_workflow" (run a published workflow tool, no LLM).
        action_config: Action config dict. On update it REPLACES the whole
            stored config, and a changed action_type needs its own complete
            config in the same call. Templates take {variable} placeholders
            from the event: the source's template variables, and for a
            webhook the top-level keys of the JSON body it was sent.
            agent_prompt: {"prompt_template": "..."}. notify:
            {"message_template": "...", "profile": "<notification profile>"},
            profile optional (the default profile when omitted).
            create_todo: {"task_template": "...", "scheduled_for": "...",
            "notes_template": "..."}, last two optional; filed on the
            trigger's bound thread. scheduled_for "1h" counts from each
            fire, an absolute time is one wake for all; omit it for a
            plain unscheduled TODO. run_workflow: {"workflow_id": "...",
            "params": {...}}; the workflow must be approved, the raw event
            is passed as its 'event' parameter when it declares one, and
            the fire delivers nothing by itself (the workflow must notify).
        source_config: Source-specific config dict. A webhook needs
            {"secret": "..."}; its result gives a relative URL that the
            sender must prefix with this server's public address and
            complete with that secret. On update this REPLACES the whole
            stored config, so send every field, not only the changed one
            (a secret shown as a fingerprint may be sent back as is).
        cooldown_seconds: Minimum seconds between firings. A polled source
            is simply not checked until it ends (events wait, they are not
            lost); a webhook delivery inside it is refused with HTTP 429.
        conditions: Filters, all of which must match the event (AND). Each
            is {"field": "...", "operator": "...", "value": "..."} plus
            optional "case_sensitive" (default false). field is an event
            key, dotted for nested data ("commit.author"). operator is one
            of equals, not_equals, contains (the default), starts_with,
            matches_regex, gt, gte, lt, lte; value is a string, compared as
            a number for the last four. Example: [{"field": "title",
            "operator": "contains", "value": "release"}]. [] clears them
            on update.
        enabled: Enable or disable on update.
    """
    action_key = (action or "").strip().lower()

    if action_key == "create":
        missing = [
            field
            for field, value in (
                ("name", name),
                ("source_type", source_type),
                ("action_type", action_type),
                ("action_config", action_config),
            )
            if value is None or value == ""
        ]
        if missing:
            return f"[Error]: create requires: {', '.join(missing)}."
        assert name is not None and source_type is not None and action_type is not None
        return _trigger_create(
            name=name,
            source_type=source_type,
            action_type=action_type,
            action_config=action_config or {},
            source_config=source_config,
            cooldown_seconds=cooldown_seconds or 0,
            conditions=conditions,
            config=config,
        )

    if action_key == "update":
        if not trigger_id:
            return "[Error]: update requires trigger_id."
        return _trigger_update(
            trigger_id=trigger_id,
            name=name,
            enabled=enabled,
            source_config=source_config,
            action_type=action_type,
            action_config=action_config,
            cooldown_seconds=cooldown_seconds,
            conditions=conditions,
            config=config,
        )

    if action_key == "delete":
        if not trigger_id:
            return "[Error]: delete requires trigger_id."
        return _trigger_delete(trigger_id=trigger_id, config=config)

    if action_key == "resume":
        if not trigger_id:
            return "[Error]: resume requires trigger_id."
        return _trigger_resume(trigger_id=trigger_id, config=config)

    if action_key == "discard_failed":
        if not trigger_id:
            return "[Error]: discard_failed requires trigger_id."
        return _trigger_discard_failed(trigger_id=trigger_id, config=config)

    return (
        "[Error]: action must be one of: create, update, delete, resume, "
        "discard_failed."
    )


@tool
def trigger_info(
    action: str = "list",
    trigger_id: Optional[str] = None,
    enabled_only: bool = False,
    current_thread_only: bool = False,
    limit: int = 10,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """List or inspect event triggers and trigger source types.

    Actions: "list" for trigger summaries (an auto-paused trigger is still
    "enabled" and is marked PAUSED), "detail" for one trigger with its
    health, last error and parked events, "test" for a dry-run render,
    "history" for recent executions, and "sources" for source config schemas
    and template variables.

    "test" renders the action against a SYNTHETIC sample event and never
    contacts the source: it shows that the template's placeholders resolve
    for that sample, not that the URL, the sign-in or the conditions work on
    real traffic. "history" holds only events that fired: one the conditions
    rejected leaves no row. Row statuses: success, error, partial (the turn
    hit its step limit), queued (handed to a turn already running on the
    thread) and deferred (the thread was busy; delivered later).

    Args:
        action: "list", "detail", "test", "history", or "sources".
        trigger_id: Required for detail/test/history.
        enabled_only: List only enabled triggers.
        current_thread_only: List only triggers bound to this thread.
        limit: Max history rows for action="history" (1-50).
    """
    action_key = (action or "list").strip().lower()

    if action_key == "list":
        return _trigger_list(
            enabled_only=enabled_only,
            current_thread_only=current_thread_only,
            config=config,
        )

    if action_key == "sources":
        return _trigger_sources_info()

    if action_key in {"detail", "test", "history"}:
        if not trigger_id:
            return f"[Error]: {action_key} requires trigger_id."
        return _trigger_inspect(
            trigger_id=trigger_id,
            action=action_key,
            limit=limit,
            config=config,
        )

    return "[Error]: action must be one of: list, detail, test, history, sources."


# Grouped export for SEED_TOOLS registration
TRIGGER_TOOLS = [
    trigger_config,
    trigger_info,
]


# Register this tool family for catalog auto-discovery (backlog #51).
register_tool_group(ToolGroup(name="trigger", tools=tuple(TRIGGER_TOOLS)))
