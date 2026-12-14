"""CLI-local status-bar layout commands (backlog #53).

``/statusbar`` is frontend-local like ``/theme``: it edits the ``status_bar``
section of the shared ``~/.nymeria/cli.json`` and dispatches a
``statusbar_updated`` action that the Rich REPL applies live. The backend
never claims the name.
"""

from __future__ import annotations

from . import Command, CommandContext, CommandMessage, CommandRegistry, CommandResult
from ..statusbar_config import (
    StatusBarConfigError,
    format_statusbar_show,
    is_off_ref_list,
    load_statusbar_layout,
    normalize_bar_name,
    normalize_segment_ref,
    save_statusbar_layout,
)
from ..theme import cli_theme_config_path


async def _handle_statusbar(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    """Default ``/statusbar`` action: show the current layout."""

    if args:
        return _usage_error()
    return await _handle_statusbar_show(context, args)


async def _handle_statusbar_show(
    _context: CommandContext,
    args: list[str],
) -> CommandResult:
    if args:
        return CommandResult.failed(
            "Usage: /statusbar show",
            error_code="usage_error",
        )
    layout = load_statusbar_layout()
    path = cli_theme_config_path()
    return CommandResult.completed(
        CommandMessage(
            f"{format_statusbar_show(layout)}\n\nConfig: {path}",
            title="CLI Status Bars",
        )
    )


async def _handle_statusbar_set(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    if len(args) < 2:
        return CommandResult.failed(
            "Usage: /statusbar set <top|under|turn> <segment...> "
            '(e.g. /statusbar set under context tps "text:hi"; '
            "/statusbar set turn off hides the summary line)",
            error_code="usage_error",
        )
    try:
        bar = normalize_bar_name(args[0])
        off_requested = is_off_ref_list(args[1:])
        if off_requested and bar == "top":
            # top=() would persist a pinned BLANK row, not hide it: the top
            # bar's row is part of the fixed footer chrome.
            return CommandResult.failed(
                "The top bar cannot be hidden; use /statusbar reset top to "
                "restore the default segments.",
                error_code="statusbar_validation_error",
            )
        refs = (
            ()
            if off_requested
            else tuple(normalize_segment_ref(ref) for ref in args[1:])
        )
    except StatusBarConfigError as exc:
        return CommandResult.failed(str(exc), error_code="statusbar_validation_error")

    layout = load_statusbar_layout().with_bar(bar, refs)
    path = save_statusbar_layout(layout)
    await context.dispatch({"type": "statusbar_updated", "layout": layout})
    label = "turn summary line" if bar == "turn" else f"{bar} bar"
    if refs:
        message = f"Set {label} to: {' '.join(refs)}. Saved {path}."
    else:
        message = f"Hid the {label}. Saved {path}."
    return CommandResult.completed(CommandMessage(message, level="success"))


async def _handle_statusbar_reset(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    if len(args) > 1:
        return CommandResult.failed(
            "Usage: /statusbar reset [top|under|turn]",
            error_code="usage_error",
        )
    try:
        bar = normalize_bar_name(args[0]) if args else None
    except StatusBarConfigError as exc:
        return CommandResult.failed(str(exc), error_code="statusbar_validation_error")

    layout = load_statusbar_layout().without_bar(bar)
    path = save_statusbar_layout(layout)
    await context.dispatch({"type": "statusbar_updated", "layout": layout})
    if bar is None:
        message = f"Reset all status bars to defaults. Saved {path}."
    elif bar == "top":
        message = f"Reset the top bar to the default segments. Saved {path}."
    elif bar == "turn":
        message = (
            f"Reset the turn summary line to the default segments. Saved {path}."
        )
    else:
        message = f"Hid the under-prompt bar. Saved {path}."
    return CommandResult.completed(CommandMessage(message, level="success"))


def _usage_error() -> CommandResult:
    return CommandResult.failed(
        "Usage: /statusbar show | /statusbar set <top|under|turn> <segment...> | "
        "/statusbar reset [top|under|turn]",
        error_code="usage_error",
    )


def register(registry: CommandRegistry) -> None:
    """Register the ``/statusbar`` command."""

    registry.register(
        Command(
            name="statusbar",
            description="Customize the local CLI status bars",
            usage="/statusbar show",
            handler=_handle_statusbar,
            on_enter="view",
            category="System",
            subcommands={
                "show": Command(
                    name="show",
                    description="Show the status-bar layout",
                    usage="show",
                    handler=_handle_statusbar_show,
                    on_enter="view",
                    category="System",
                ),
                "set": Command(
                    name="set",
                    description="Set one bar's ordered segments",
                    usage="set <top|under|turn> <segment...>",
                    handler=_handle_statusbar_set,
                    on_enter="args",
                    category="System",
                ),
                "reset": Command(
                    name="reset",
                    description="Reset one bar or the whole layout",
                    usage="reset [top|under|turn]",
                    handler=_handle_statusbar_reset,
                    on_enter="acts",
                    category="System",
                ),
            },
        )
    )
