"""Tool-catalog command bodies for the central command service.

House style (see ``command_executor_context.py``): new backend handler
families live in their own domain mixin module. ``_CommandExecutor`` inherits
:class:`ToolsCommandsMixin`, which owns ``/tools search`` (the ranked catalog
search the terminal client used to run itself against
``GET /users/{id}/tools/search``), ``/tools test`` and the ``/tools defaults``
family, plus every write to the account's default tools (the ``global`` scope
of ``/tools enable`` and ``/tools disable`` included). The listings and the
thread-scope verbs predate this module and stay on ``command_service.py``.

Runtime leaf: imports ``command_forms``/``command_params`` and the threads
mixin's line helper only, never ``command_service`` at module scope.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx

from .command_executor_threads import _one_line
from .command_forms import CommandOutput, command_error, command_info, command_success
from .command_params import BoundArgs

# How many ranked rows a search shows: the terminal client's old page size,
# and small enough for the compact chat budget with a description each.
TOOL_SEARCH_LIMIT = 10
# A receipt repeats what it can: enough of the arguments of a tool test to see
# how they were read, and enough of the added names to recognize the change.
SENT_LIMIT = 500
ADDED_NAMES_SHOWN = 20


def format_tool_search(data: Mapping[str, Any]) -> str:
    """The ranked search response as plain lines (every surface reads them)."""
    query = str(data.get("query") or "")
    raw = data.get("results")
    results = (
        [row for row in raw if isinstance(row, Mapping)]
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes))
        else []
    )
    lines: list[str] = []
    warning = str(data.get("warning") or "")
    if not results:
        lines.append(f"No tools match '{query}'.")
    else:
        lines.append(f"Tools matching '{query}': {len(results)}")
        for row in results:
            name = str(row.get("name") or "?")
            category = str(row.get("category") or row.get("tool_type") or "tool")
            status = str(row.get("status") or "available")
            description = _one_line(row.get("description"), limit=90)
            lines.append(f"- {name} ({category}, {status}): {description}")
            hint = str(row.get("enable_hint") or "")
            if hint:
                lines.append(f"  {hint}")
    if warning:
        lines.append(f"Note: {warning}")
    return "\n".join(lines)


def _test_arguments(
    text: str, words: Sequence[str], parameters: Mapping[str, Mapping[str, Any]]
) -> tuple[dict[str, Any], str | None]:
    """The arguments of ``/tools test``: one JSON object, sent as it is, or
    ``key=value`` words. The type the tool declares for a parameter decides how
    its word is read: a string is the text as typed (``version=1.10``), any
    other type is JSON of that type. A word for a parameter the tool does not
    declare is JSON where it is JSON, and text otherwise. Returns
    ``(arguments, None)`` or ``({}, problem)``."""
    from .workflows.structured import validate_json_value

    arguments: dict[str, Any] = {}
    if text.lstrip().startswith("{"):
        try:
            arguments = json.loads(text)
        except ValueError as exc:
            return {}, (
                f"The arguments are not valid JSON ({exc}). "
                "Put the whole object in single quotes."
            )
    else:
        for word in words:
            key, equals, typed = word.partition("=")
            if not equals or not key:
                return {}, f"Expected key=value or one JSON object, got `{word}`."
            declared = (parameters.get(key) or {}).get("type")
            value: Any = typed
            if declared != "string":
                try:
                    value = json.loads(typed)
                except ValueError:
                    # Not JSON: the word stays the text as typed, and the
                    # declared type refuses it just below if it does not fit.
                    pass
                # null leaves a parameter empty, whatever its type.
                if value is not None and validate_json_value(value, {"type": declared}):
                    return {}, f"`{key}` is declared {declared}, got `{typed}`."
            arguments[key] = value
    try:
        json.dumps(arguments, allow_nan=False)
    except ValueError:
        # Python reads NaN, Infinity and 1e999, and would hand them to the tool
        # in process; over HTTP they cannot be sent.
        return {}, "JSON cannot carry NaN, infinity or a number that large. Nothing ran."
    return arguments, None


@dataclass(frozen=True)
class _DefaultToolsTarget:
    """What one typed word names: its tools, and the wording a receipt uses for
    a category or service (None for a single tool)."""

    names: tuple[str, ...]
    group: str | None
    note: str = ""

    @property
    def label(self) -> str:
        return self.group or f"tool '{self.names[0]}'"


def _joined(targets: Iterable[_DefaultToolsTarget]) -> str:
    return ", ".join(target.label for target in targets)


def _default_tools_changes(before: set[str], after: set[str]) -> str:
    """The lines under a whole-list write's receipt: what stops working, what
    went, what came. In that order, and with only the added names shortened,
    because a surface cuts a long reply at its end and no copy of the old list
    is kept: this receipt is where the lost names can still be read."""
    from ..tools.metadata import capability_loss_warning

    added, removed = sorted(after - before), sorted(before - after)
    lines = [capability_loss_warning(removed)]
    if removed:
        lines.append(f"Removed ({len(removed)}): {', '.join(removed)}")
    if added:
        more = len(added) - ADDED_NAMES_SHOWN
        lines.append(
            f"Added ({len(added)}): {', '.join(added[:ADDED_NAMES_SHOWN])}"
            + (f" and {more} more" if more > 0 else "")
        )
    return "\n".join(filter(None, lines)) or "The list itself is the same as before."


class ToolsCommandsMixin:
    """Tool-catalog command bodies mixed into ``_CommandExecutor``.

    The host provides ``api``, ``thread_id`` and ``user_id``; the annotations
    let the static checker see them on the mixin in isolation.
    """

    api: Any
    thread_id: str
    user_id: str

    if TYPE_CHECKING:
        async def _resolve_tool_names(
            self, name: str, defaults: dict | None = None, *, scope: str = "thread"
        ) -> tuple[list[str], str | None, str | None, str | None]: ...

        async def _tools_core_markdown(self) -> str: ...

        @staticmethod
        def _custom_category_note() -> str: ...

    async def _cmd_tools_search(self, bound: BoundArgs) -> str | CommandOutput:
        # The client door answers as the authenticated caller: the role that
        # hides admin-only tools is that identity's, never this executor's.
        data = await self.api.search_tools(
            self.user_id,
            str(bound.get("query") or ""),
            thread_id=self.thread_id or None,
            top_k=TOOL_SEARCH_LIMIT,
        )
        return format_tool_search(data if isinstance(data, Mapping) else {})

    async def _cmd_tools_test(self, bound: BoundArgs) -> str | CommandOutput:
        from .workflows.tool_runtime import SUSPENDED_PREFIX

        tool_id = str(bound.get("tool_id") or "")
        try:
            tool = await self.api.get_custom_tool(tool_id, self.user_id)
            arguments, problem = _test_arguments(
                str(bound.get("arguments") or ""), bound.tokens[1:], tool["parameters"]
            )
            if problem:
                return command_error(problem)
            outcome = await self.api.test_custom_tool(tool_id, arguments, self.user_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return command_error(
                    f"No custom tool has the id '{tool_id}'. "
                    "`/tools list custom` names them."
                )
            raise
        failed = outcome.get("status") != "ok"
        output = str(outcome.get("error" if failed else "result") or "(no output)")
        sent = json.dumps(arguments, ensure_ascii=False)
        if len(sent) > SENT_LIMIT:
            sent = f"{sent[:SENT_LIMIT]}..."
        report = f"{tool_id}\nSent: `{sent}`\n{output}"
        # The runners report most failures as text, not as a failed status.
        if failed or output.startswith("[Error]"):
            return command_error(f"Tool test failed: {report}")
        if output.startswith(SUSPENDED_PREFIX):
            return command_info(f"Tool test is waiting for approval: {report}")
        return command_success(f"Tool test passed: {report}")

    # ── The account's default tools ───────────────────────────────────────

    async def _default_tools_targets(
        self, typed: Iterable[str], defaults: dict, *, keep_stored: bool = False
    ) -> tuple[list[_DefaultToolsTarget], CommandOutput | None]:
        """What each typed word names. One unknown word refuses the whole line,
        so a typo never leaves half of a change behind.

        ``keep_stored`` takes a name that is already on the account's list as
        it stands, before anything else is tried. It may be one nothing answers
        to any more, an uninstalled catalog tool or an MCP tool whose server
        left, and that is exactly the one a user needs to remove (#325).
        Refusing it made the stale entry unremovable through any command. Never
        for an add, and only for a name already on the list, so this cannot
        bind anything. The match is BYTE-EXACT on purpose: a stale name matched
        loosely could name a live tool instead.
        """
        stored = set(defaults.get("default_tools") or [])
        targets: list[_DefaultToolsTarget] = []
        for word in typed:
            if keep_stored and word in stored:
                target = _DefaultToolsTarget(names=(word,), group=None)
            else:
                names, group, key, error = await self._resolve_tool_names(
                    word, defaults, scope="global"
                )
                if error:
                    return [], command_error(error)
                target = _DefaultToolsTarget(
                    names=tuple(names),
                    group=group,
                    note=self._custom_category_note() if key == "custom" else "",
                )
            # Two spellings of one name are one target.
            if target not in targets:
                targets.append(target)
        return targets, None

    async def _write_default_tools(
        self, updated: set[str], declines: Iterable[str] = ()
    ) -> CommandOutput | None:
        """Replace the account's list; the refusal, or None once it is written.

        The admin-only and developer-only gates live below this, in the one
        writer both client shapes call, so this only has to RENDER them.
        ``declines`` are standard tools ABSENT from the list to record as
        declined (#164).
        """
        from .command_service import http_error_detail

        declined = sorted(declines)
        extra = {"declined_core_tools": declined} if declined else {}
        try:
            await self.api.set_default_tools(self.user_id, sorted(updated), **extra)
        except ValueError as exc:
            # The in-process client's refusal; its message is already the detail.
            return command_error(
                str(exc) or "Could not update the account-wide tool set."
            )
        except httpx.HTTPStatusError as exc:
            # The HTTP shape wraps the same refusal in a status error, whose
            # str() is httpx boilerplate about the URL, not the 403 the user
            # needs to read.
            return command_error(http_error_detail(exc))
        return None

    async def _add_default_tools(self, typed: Sequence[str]) -> CommandOutput:
        defaults = await self.api.get_default_tools(self.user_id)
        targets, refusal = await self._default_tools_targets(typed, defaults)
        if refusal:
            return refusal
        current = set(defaults.get("default_tools") or [])
        updated = current.union(*(target.names for target in targets))
        if updated != current:
            refusal = await self._write_default_tools(updated)
            if refusal:
                return refusal
        return command_success(
            f"Enabled {_joined(targets)} on every thread of this account."
            + "".join(target.note for target in targets)
        )

    async def _remove_default_tools(self, typed: Sequence[str]) -> CommandOutput:
        from ..tools.metadata import capability_loss_warning

        defaults = await self.api.get_default_tools(self.user_id)
        targets, refusal = await self._default_tools_targets(
            typed, defaults, keep_stored=True
        )
        if refusal:
            return refusal
        current = set(defaults.get("default_tools") or [])
        names = {name for target in targets for name in target.names}
        # #164: a standard tool that is off already (new, or absent) is recorded
        # as declined, so it stops being offered as new. That makes a write
        # happen even when the list itself does not change.
        declines = names & {
            str(tool.get("name"))
            for tool in defaults.get("available_tools") or []
            if isinstance(tool, dict) and tool.get("core_status") in ("new", "absent")
        }
        if names & current or declines:
            refusal = await self._write_default_tools(current - names, declines)
            if refusal:
                return refusal

        # A single tool that was not on the list is told apart from one that was
        # removed; a group is reported as the group.
        off = [
            target
            for target in targets
            if target.group is None and target.names[0] not in current
        ]
        removed = [target for target in targets if target not in off]
        sentences: list[str] = []
        if removed:
            lost = capability_loss_warning(
                name for target in removed for name in target.names
            )
            sentences.append(
                f"Removed {_joined(removed)} from this account's defaults."
                + (f" {lost}" if lost else "")
                + "".join(target.note for target in removed)
            )
        for target in off:
            name = target.names[0]
            sentences.append(
                f"Tool '{name}' was not in this account's defaults; recorded as "
                "declined, so it is not offered as a new standard tool."
                if name in declines
                else f"Tool '{name}' is not in this account's defaults; nothing changed."
            )
        return command_success(" ".join(sentences))

    async def _cmd_tools_defaults(self, bound: BoundArgs) -> str:
        return (
            f"{await self._tools_core_markdown()}\n\n"
            "Change the list with `/tools defaults add <tool>`, "
            "`/tools defaults remove <tool>` or `/tools defaults set <tools>`; "
            "`/tools defaults reset` brings back the fresh-install list."
        )

    async def _cmd_tools_defaults_add(self, bound: BoundArgs) -> CommandOutput:
        return await self._add_default_tools(bound.get("names"))

    async def _cmd_tools_defaults_remove(self, bound: BoundArgs) -> CommandOutput:
        return await self._remove_default_tools(bound.get("names"))

    async def _cmd_tools_defaults_set(self, bound: BoundArgs) -> CommandOutput:
        defaults = await self.api.get_default_tools(self.user_id)
        targets, refusal = await self._default_tools_targets(
            bound.get("names"), defaults, keep_stored=True
        )
        if refusal:
            return refusal
        current = set(defaults.get("default_tools") or [])
        updated = {name for target in targets for name in target.names}
        if updated == current:
            return command_info(
                f"These are already the account's default tools ({len(current)}); nothing changed."
            )
        refusal = await self._write_default_tools(updated)
        if refusal:
            return refusal
        return command_success(
            f"Default tools saved ({len(updated)} tools).\n"
            + _default_tools_changes(current, updated)
        )

    async def _cmd_tools_defaults_reset(self, bound: BoundArgs) -> CommandOutput:
        before = await self.api.get_default_tools(self.user_id)
        result = await self.api.reset_default_tools(self.user_id)
        fresh = set(result.get("default_tools") or [])
        return command_success(
            f"Default tools reset to the fresh-install list ({len(fresh)} tools).\n"
            + _default_tools_changes(set(before.get("default_tools") or []), fresh)
        )
