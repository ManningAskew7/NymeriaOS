"""Tool-catalog command bodies for the central command service.

House style (see ``command_executor_context.py``): new backend handler
families live in their own domain mixin module. ``_CommandExecutor`` inherits
:class:`ToolsCommandsMixin`, which owns ``/tools search``: the ranked catalog
search the terminal client used to run itself against
``GET /users/{id}/tools/search``. The listing and enable verbs predate this
module and stay on ``command_service.py``.

Runtime leaf: imports ``command_forms``/``command_params`` and the threads
mixin's line helper only, never ``command_service`` at module scope.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .command_executor_threads import _one_line
from .command_forms import CommandOutput
from .command_params import BoundArgs

# How many ranked rows a search shows: the terminal client's old page size,
# and small enough for the compact chat budget with a description each.
TOOL_SEARCH_LIMIT = 10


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


class ToolsCommandsMixin:
    """Tool-catalog command bodies mixed into ``_CommandExecutor``.

    The host provides ``api``, ``thread_id`` and ``user_id``; the annotations
    let the static checker see them on the mixin in isolation.
    """

    api: Any
    thread_id: str
    user_id: str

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
