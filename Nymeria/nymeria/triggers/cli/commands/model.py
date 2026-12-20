"""Model commands: the client-side halves of /model.

``set`` (a THREAD write, where the backend's ``/model set`` alias writes the
server default) and ``available [provider]`` stay local; ``/model show`` is a
backend command, so the line forwards like any other backend proxy.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from . import Command, CommandContext, CommandMessage, CommandRegistry, CommandResult
from ._shared import (
    call_client_method,
    compact_id,
    one_line,
    unsupported_transport_result,
    CommandClientMethodUnavailable,
)


async def _handle_model_context(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    """Forward /model to the backend registry.

    The backend root returns the declarative model-picker form on rich
    renderers (adapted and opened by the form contract in
    ``backend._execute_backend_command``) plus a markdown fallback for
    everything else. The backend proxy root shadows this local root in every
    mode (``backend.register()`` builds the catalog in-process, and the
    disconnected transport answers ``execute_command`` with its notice), so
    this handler is a defensive fallback that only runs if catalog
    registration itself fails.
    """
    from .backend import _execute_backend_command

    return await _execute_backend_command(context, ("model",), args)


async def _handle_model_set_context(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    if not args:
        return CommandResult.failed(
            "Usage: /model set <model-id>",
            error_code="usage_error",
        )
    if not context.thread_id:
        return CommandResult.failed("No active thread is selected.")

    model_id = args[0].strip()
    if not model_id:
        return CommandResult.failed("Model ID cannot be blank.")

    try:
        await call_client_method(
            context,
            "update_thread_config",
            context.thread_id,
            user_id=context.user_id,
            llm_config={"model": model_id},
        )
    except CommandClientMethodUnavailable as exc:
        return unsupported_transport_result("/model set", method_name=exc.method_name)

    await context.dispatch({"type": "set_model", "model": model_id})
    return CommandResult.completed(
        CommandMessage(f"Model set to: {model_id}", level="success"),
        payload={"thread_id": context.thread_id, "model": model_id},
    )


async def _handle_model_available_context(
    context: CommandContext,
    args: list[str],
) -> CommandResult:
    provider = args[0] if args else None
    try:
        entries = await _list_models(context, provider)
    except CommandClientMethodUnavailable as exc:
        return unsupported_transport_result(
            "/model available",
            method_name=exc.method_name,
        )
    if not entries:
        return CommandResult.completed(CommandMessage("No models found.", level="warning"))

    lines = ["Available Models"]
    for entry in entries[:50]:
        model_id = _model_id(entry)
        context_window = (
            entry.get("context_length")
            or entry.get("context_window")
            or entry.get("max_context_tokens")
            or entry.get("context")
            or ""
        )
        suffix = f" ({context_window:,} ctx)" if isinstance(context_window, int) else ""
        lines.append(f"  {compact_id(model_id, width=56):<56}{suffix}")
    if len(entries) > 50:
        lines.append(f"  ... {len(entries) - 50} more")
    return CommandResult.completed(CommandMessage("\n".join(lines), title="Models"))


async def _list_models(
    context: CommandContext,
    provider: str | None = None,
) -> list[Mapping[str, Any]]:
    """Fetch the available-model catalog, falling back to ``list_models``.

    Raises ``CommandClientMethodUnavailable`` when neither transport method
    exists so callers can decide how to degrade.
    """

    try:
        models = await call_client_method(
            context,
            "list_available_models",
            provider=provider,
            user_id=context.user_id,
        )
    except TypeError:
        models = await call_client_method(
            context,
            "list_available_models",
            provider,
            context.user_id,
        )
    except CommandClientMethodUnavailable:
        models = await call_client_method(
            context,
            "list_models",
            user_id=context.user_id,
        )
    return _model_entries(models)


def _model_entries(models: Any) -> list[Mapping[str, Any]]:
    if isinstance(models, Mapping):
        raw = models.get("models") or models.get("data") or []
    else:
        raw = models
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    entries: list[Mapping[str, Any]] = []
    for item in raw:
        if isinstance(item, Mapping):
            entries.append(item)
        elif item is not None:
            entries.append({"id": str(item)})
    return entries


def _model_id(entry: Mapping[str, Any]) -> str:
    return one_line(
        entry.get("id")
        or entry.get("model")
        or entry.get("name")
        or entry.get("slug")
        or "",
        limit=56,
    )


def register(registry: CommandRegistry) -> None:
    """Register model commands."""
    registry.register(Command(
        name="model",
        aliases=[],
        description="Show or set model",
        usage="/model [name]",
        handler=_handle_model_context,
        category="Model",
        subcommands={
            "set": Command(
                name="set",
                description="Set model",
                usage="set <model-id>",
                handler=_handle_model_set_context,
                on_enter="args",
                category="Model",
            ),
            "available": Command(
                name="available",
                # No "list" alias: backlog #131 gave the backend a canonical
                # `model list`, which claims that key in the merged tree, so
                # the alias would only ever be dead weight here.
                aliases=[],
                description="List available models",
                usage="available [provider]",
                handler=_handle_model_available_context,
                on_enter="view",
                category="Model",
            ),
        },
    ))
