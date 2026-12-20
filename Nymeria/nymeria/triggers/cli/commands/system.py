"""System commands: /redraw, /verbose.

The cross-cutting command toolkit (transport shim, confirmation, formatting,
and the scalar parser) lives in ``commands/_shared.py``. (/help, /cls, and
/exit are registered as renderer-agnostic builtins in
``registry.register_builtins``. /settings, and /history as the root alias of
the backend's /thread history, forward like any other backend proxy.)
"""

from __future__ import annotations

from . import Command, CommandContext, CommandRegistry, CommandResult


async def _handle_redraw_context(
    context: CommandContext,
    _args: list[str],
) -> CommandResult:
    await context.dispatch({"type": "redraw"})
    return CommandResult.completed("Redrawn.")


async def _handle_verbose_context(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    if len(args) > 1 or (args and args[0] not in {"on", "off", "status"}):
        return CommandResult.failed(
            "Usage: /verbose on|off|status",
            error_code="usage_error",
        )

    enabled = bool(context.metadata.get("transcript_verbose", False))
    mode = args[0] if args else "status"
    if mode == "status":
        return CommandResult.completed(
            f"Transcript verbosity is {'on' if enabled else 'off'}.",
            payload={"suppress_transcript": True},
        )

    next_enabled = mode == "on"
    await context.dispatch(
        {"type": "set_transcript_verbose", "enabled": next_enabled}
    )
    return CommandResult.completed(
        f"Transcript verbosity is {'on' if next_enabled else 'off'}.",
        payload={"suppress_transcript": True},
    )


def register(registry: CommandRegistry) -> None:
    """Register system commands.

    /help, /cls, and /exit are renderer-agnostic builtins registered by
    ``CommandRegistry.register_builtins``; system.py owns /redraw and /verbose.
    """
    registry.register(Command(
        name="redraw",
        aliases=[],
        description="Redraw the CLI",
        usage="/redraw",
        handler=_handle_redraw_context,
        on_enter="acts",
        category="System",
    ))
    registry.register(Command(
        name="verbose",
        aliases=[],
        description="Toggle full-screen transcript verbosity",
        usage="/verbose on|off|status",
        handler=_handle_verbose_context,
        on_enter="view",
        category="System",
    ))
