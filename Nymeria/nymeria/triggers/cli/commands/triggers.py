"""Trigger automation commands.

``create``, ``edit`` and ``test`` are backend commands only (``/triggers
create`` takes its secret as a no-echo param and binds threads behind the same
check as the REST route), so those lines forward like any other backend proxy.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from . import Command, CommandContext, CommandMessage, CommandRegistry, CommandResult
from ._shared import (
    CommandClientMethodUnavailable,
    call_client_method,
    call_client_user_scoped,
    compact_id,
    confirmation_required_result,
    mapping_get,
    mapping_sequence as _mapping_sequence,
    one_line,
    strip_confirmation_flags,
    unsupported_transport_result,
)


async def _handle_triggers_root(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    """List triggers; a defensive fallback for the backend root, which
    shadows this one whenever the catalog registers. A line with arguments
    (``/triggers create ...`` among them) goes to the backend as typed, which
    is what it does when the catalog is there (the ``/tools`` fallback's
    rule)."""
    if args:
        from .backend import _execute_backend_command

        return await _execute_backend_command(context, ("triggers",), args)
    return await _handle_triggers_list(context, [])


async def _handle_triggers_list(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    parsed = _parse_list_args(args, context.thread_id)
    if isinstance(parsed, CommandResult):
        return parsed
    try:
        triggers = await call_client_method(
            context,
            "list_triggers",
            context.user_id,
            enabled_only=parsed["enabled_only"],
            thread_id=parsed["thread_id"],
        )
    except CommandClientMethodUnavailable as exc:
        return unsupported_transport_result("/triggers list", method_name=exc.method_name)

    entries = _mapping_sequence(triggers)
    if not entries:
        return CommandResult.completed(CommandMessage("No triggers found.", level="warning"))
    return CommandResult.completed(
        CommandMessage("\n".join(_format_triggers(entries)), title="Triggers"),
        payload={"count": len(entries)},
    )


async def _handle_triggers_resume(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    if not args:
        return CommandResult.failed(
            "Usage: /triggers resume <id>", error_code="usage_error"
        )
    trigger_id = args[0]
    try:
        resumed = await call_client_user_scoped(
            context, "resume_trigger", trigger_id
        )
    except CommandClientMethodUnavailable as exc:
        return unsupported_transport_result(
            "/triggers resume", method_name=exc.method_name
        )

    await context.dispatch({"type": "triggers_updated"})
    note = ""
    if not mapping_get(resumed, "enabled", True):
        note = " It is still disabled, so it will not run until enabled."
    return CommandResult.completed(
        CommandMessage(
            f"Resumed trigger: "
            f"{compact_id(mapping_get(resumed, 'id', trigger_id))}.{note}",
            level="success",
        ),
        payload={"trigger_id": trigger_id},
    )


async def _handle_triggers_enable(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    return await _set_trigger_enabled(context, args, enabled=True)


async def _handle_triggers_disable(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    return await _set_trigger_enabled(context, args, enabled=False)


async def _set_trigger_enabled(
    context: CommandContext,
    args: Sequence[str],
    *,
    enabled: bool,
) -> CommandResult:
    if not args:
        verb = "enable" if enabled else "disable"
        return CommandResult.failed(f"Usage: /triggers {verb} <id>", error_code="usage_error")
    trigger_id = args[0]
    try:
        updated = await call_client_user_scoped(
            context,
            "update_trigger",
            trigger_id,
            {"enabled": enabled},
        )
    except CommandClientMethodUnavailable as exc:
        return unsupported_transport_result("/triggers enable", method_name=exc.method_name)
    await context.dispatch({"type": "triggers_updated"})
    return CommandResult.completed(
        CommandMessage(
            f"{'Enabled' if enabled else 'Disabled'} trigger: "
            f"{compact_id(mapping_get(updated, 'id', trigger_id))}",
            level="success",
        ),
        payload={"trigger_id": trigger_id, "enabled": enabled},
    )


async def _handle_triggers_history(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    parsed = _parse_history_args(args, default_limit=20)
    if isinstance(parsed, CommandResult):
        return parsed
    try:
        limit = parsed["limit"]
        trigger_id = parsed["trigger_id"]
        if trigger_id:
            executions = await call_client_method(
                context,
                "get_trigger_executions",
                trigger_id,
                context.user_id,
                limit,
            )
        else:
            executions = await call_client_method(
                context,
                "get_recent_trigger_executions",
                context.user_id,
                limit,
            )
    except CommandClientMethodUnavailable as exc:
        return unsupported_transport_result("/triggers history", method_name=exc.method_name)

    entries = _mapping_sequence(executions)
    if not entries:
        return CommandResult.completed(
            CommandMessage("No trigger executions found.", level="warning")
        )
    return CommandResult.completed(
        CommandMessage("\n".join(_format_executions(entries)), title="Triggers"),
        payload={"count": len(entries)},
    )


async def _handle_triggers_delete(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    args, explicit_confirmation = strip_confirmation_flags(args)
    if not args:
        return CommandResult.failed(
            "Usage: /triggers delete <id> [--yes]",
            error_code="usage_error",
        )
    trigger_id = args[0]
    if not explicit_confirmation:
        return confirmation_required_result("/triggers delete")
    try:
        await call_client_method(context, "delete_trigger", trigger_id, context.user_id)
    except CommandClientMethodUnavailable as exc:
        return unsupported_transport_result("/triggers delete", method_name=exc.method_name)
    await context.dispatch({"type": "triggers_updated"})
    return CommandResult.completed(
        CommandMessage(f"Deleted trigger: {compact_id(trigger_id)}", level="success"),
        payload={"trigger_id": trigger_id},
    )


def _format_triggers(triggers: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = ["Triggers", "  ID        State    Health     Source       Name"]
    for trigger in triggers:
        # "paused" outranks the enabled flag: an auto-paused trigger is still
        # enabled and still does nothing, so printing "yes" would misreport it.
        if trigger.get("auto_paused_at"):
            enabled = "paused"
        else:
            enabled = "yes" if trigger.get("enabled") else "no"
        lines.append(
            f"  {compact_id(trigger.get('id')):<8}  {enabled:<7}  "
            f"{compact_id(trigger.get('health_status'), width=9):<9}  "
            f"{compact_id(trigger.get('source_type'), width=11):<11}  "
            f"{one_line(trigger.get('name'), limit=60)}"
        )
    return lines


def _format_executions(executions: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = ["Trigger Executions", "  Time                  Status   Trigger    Summary"]
    for execution in executions:
        lines.append(
            f"  {one_line(execution.get('timestamp'), limit=20):<20}  "
            f"{compact_id(execution.get('status'), width=8):<8} "
            f"{compact_id(execution.get('trigger_id'), width=8):<8}  "
            f"{one_line(execution.get('events_summary') or execution.get('error_message'), limit=80)}"
        )
    return lines


def _parse_list_args(
    args: Sequence[str],
    current_thread_id: str | None,
) -> dict[str, Any] | CommandResult:
    parsed: dict[str, Any] = {"enabled_only": False, "thread_id": None}
    index = 0
    while index < len(args):
        arg = args[index]
        normalized = arg.casefold()
        if normalized == "--enabled":
            parsed["enabled_only"] = True
        elif normalized == "--thread":
            value, index_or_error = _next(args, index, "--thread")
            if isinstance(index_or_error, CommandResult):
                return index_or_error
            if value.startswith("--"):
                return CommandResult.failed(
                    "--thread requires a value.",
                    error_code="usage_error",
                )
            parsed["thread_id"] = _selected_thread(value, current_thread_id)
            index = index_or_error
        elif normalized.startswith("--thread="):
            value = arg.split("=", 1)[1].strip()
            if not value:
                return CommandResult.failed(
                    "--thread requires a value.",
                    error_code="usage_error",
                )
            parsed["thread_id"] = _selected_thread(value, current_thread_id)
        elif normalized in {"--current-thread", "--thread-current"}:
            parsed["thread_id"] = current_thread_id
        else:
            return CommandResult.failed(
                "Usage: /triggers list [--enabled] [--thread current|<id>]",
                error_code="usage_error",
            )
        index += 1
    return parsed


def _parse_history_args(
    args: Sequence[str],
    *,
    default_limit: int,
) -> dict[str, Any] | CommandResult:
    trigger_id: str | None = None
    limit = default_limit
    index = 0
    while index < len(args):
        arg = args[index]
        normalized = arg.casefold()
        if normalized == "--limit":
            value, index_or_error = _next(args, index, "--limit")
            if isinstance(index_or_error, CommandResult):
                return index_or_error
            if value.startswith("--"):
                return CommandResult.failed(
                    "--limit requires a value.",
                    error_code="usage_error",
                )
            limit = _positive_int(value, default=default_limit)
            index = index_or_error
        elif normalized.startswith("--limit="):
            value = arg.split("=", 1)[1].strip()
            if not value:
                return CommandResult.failed(
                    "--limit requires a value.",
                    error_code="usage_error",
                )
            limit = _positive_int(value, default=default_limit)
        elif normalized.startswith("--"):
            return CommandResult.failed(
                f"Unknown option: {arg}",
                error_code="usage_error",
            )
        elif arg.isdigit():
            limit = _positive_int(arg, default=default_limit)
        elif trigger_id is None:
            trigger_id = arg
        else:
            return CommandResult.failed(
                "Usage: /triggers history [trigger-id] [limit]",
                error_code="usage_error",
            )
        index += 1
    return {"trigger_id": trigger_id, "limit": limit}


def _selected_thread(value: str, current_thread_id: str | None) -> str | None:
    return current_thread_id if value.casefold() in {"current", "."} else value


def _next(
    args: Sequence[str],
    index: int,
    option: str,
) -> tuple[str, int | CommandResult]:
    if index + 1 >= len(args):
        return "", CommandResult.failed(f"{option} requires a value.", error_code="usage_error")
    return args[index + 1], index + 1


def _positive_int(value: str, *, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def register(registry: CommandRegistry) -> None:
    """Register trigger commands."""
    registry.register(Command(
        name="triggers",
        aliases=["trigger"],
        description="Manage event triggers",
        usage="/triggers list",
        handler=_handle_triggers_root,
        category="Automation",
        subcommands={
            "list": Command(
                name="list",
                description="List triggers",
                usage="list [--enabled] [--thread current|<id>]",
                handler=_handle_triggers_list,
                category="Automation",
            ),
            "enable": Command(
                name="enable",
                description="Enable a trigger",
                usage="enable <id>",
                handler=_handle_triggers_enable,
                category="Automation",
            ),
            "disable": Command(
                name="disable",
                description="Disable a trigger",
                usage="disable <id>",
                handler=_handle_triggers_disable,
                category="Automation",
            ),
            "resume": Command(
                name="resume",
                description="Clear a trigger's auto-pause and failure history",
                usage="resume <id>",
                handler=_handle_triggers_resume,
                category="Automation",
            ),
            "history": Command(
                name="history",
                description="Show trigger execution history",
                usage="history [trigger-id] [limit]",
                handler=_handle_triggers_history,
                category="Automation",
            ),
            "delete": Command(
                name="delete",
                aliases=["remove", "rm"],
                description="Delete a trigger",
                usage="delete <id> [--yes]",
                handler=_handle_triggers_delete,
                category="Automation",
            ),
        },
    ))
