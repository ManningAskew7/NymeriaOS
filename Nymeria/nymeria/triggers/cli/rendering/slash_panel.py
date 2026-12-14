"""Slash-command suggestion panel for the Rich REPL.

Renders an expandable panel between the status bar and the input frame when
the composer text begins with ``/``. Each row is one spelling the user can
send: the command with its argument hint, a marker saying what Enter does,
and the description (an alias row also names the command it runs).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.cells import cell_len

from .markdown import truncate_cell_width

if TYPE_CHECKING:
    from prompt_toolkit.formatted_text import StyleAndTextTuples

    from ..commands import CommandRegistry
    from ..commands.base import CommandCompletion


SLASH_PANEL_MAX_ROWS = 10
SLASH_PANEL_NAME_MIN_WIDTH = 14
SLASH_PANEL_NAME_MAX_WIDTH = 32
SLASH_PANEL_NAME_GUTTER = 2
SLASH_PANEL_MARKER_WIDTH = 5

# What Enter does, in the words every client uses for the catalog's
# ``on_enter`` (the plan's marker vocabulary). A fixed-width column: the
# longest word is SLASH_PANEL_MARKER_WIDTH cells.
ON_ENTER_MARKERS = {
    "view": "shows",
    "picker": "panel",
    "menu": "menu",
    "args": "input",
    "acts": "runs",
    "confirm": "asks",
}
# Markers of commands that change something; styled apart from the rest.
_MUTATING_MARKERS = frozenset({"acts", "confirm"})
_TIER_RANK = {"essential": 0, "standard": 1, "power": 2}
# A lone letter is the start of every word, so even when it is an alias
# (``/t`` for ``/thread``) it does not open that family below it.
_MIN_FAMILY_ALIAS_LENGTH = 2


def slash_panel_visible(text: str) -> bool:
    """Return True when the composer text should trigger the suggestion panel."""

    if not text:
        return False
    return text.startswith("/")


def filter_commands(
    text: str,
    registry: "CommandRegistry | None",
) -> list["CommandCompletion"]:
    """The rows the panel offers for ``text``, in display order.

    Before a space, root rows match by prefix: canonical commands, listed
    aliases and the user's own aliases, essentials first. A plain alias
    joins once something is typed, after those, and only if the command it
    runs is not already a row. When the text names one family (its exact
    spelling, or a prefix only that family's rows share), the family's
    subcommands follow its root row with their argument hints.

    After a space, the rows are the subcommands under what was typed, a
    root alias read as the root it names (``/hook `` lists ``/hooks``).

    An exact spelling always leads, trailing spaces aside, so an Enter that
    has not moved the highlight sends what was typed: ``/thread `` sends
    ``/thread``, and a subcommand runs only once it is picked or typed. The
    bare ``/`` menu leads with ``/help`` for the same reason.
    """

    if registry is None:
        return []
    query = str(text or "").casefold()
    if not query.startswith("/"):
        return []
    rows = [row for row in registry.get_completion_items() if not row.hidden]
    if " " in query:
        subcommands = _subcommand_rows(rows, _with_canonical_root(query, registry))
        return _led_by_typed_command(rows, query, subcommands)
    return _root_rows(rows, query)


def slash_usage_hint(text: str, registry: "CommandRegistry | None") -> str:
    """Return the inline usage suffix for an exact slash-command spelling."""

    if registry is None:
        return ""
    raw_text = str(text or "")
    if not raw_text.startswith("/") or "\n" in raw_text:
        return ""

    stripped = raw_text.rstrip(" \t")
    if not stripped:
        return ""

    lookup = stripped.casefold()
    matches = [
        row
        for row in registry.get_completion_items()
        if not row.hidden and row.text.casefold() == lookup
    ]
    if not matches:
        return ""
    # The canonical spelling wins a text an alias shares.
    hint = min(matches, key=lambda row: row.alias).hint
    if len(raw_text) > len(stripped):
        hint = hint.lstrip(" \t")
    return hint


def slash_panel_height(
    text: str,
    registry: "CommandRegistry | None",
    *,
    max_rows: int = SLASH_PANEL_MAX_ROWS,
) -> int:
    """Return the number of rows the panel will occupy (0 when hidden)."""

    if not slash_panel_visible(text):
        return 0
    matches = filter_commands(text, registry)
    visible = min(len(matches), max(1, max_rows)) if matches else 1
    overflow = 1 if matches and len(matches) > visible else 0
    return visible + overflow


def slash_panel_fragments(
    text: str,
    registry: "CommandRegistry | None",
    *,
    width: int,
    max_rows: int = SLASH_PANEL_MAX_ROWS,
    selected_index: int | None = None,
) -> "StyleAndTextTuples":
    """Render the panel as prompt_toolkit fragments.

    Columns: the spelling with its argument hint, the Enter marker, then
    the description (after ``→ target`` on an alias row). The name column
    is sized once for every match so scrolling never shifts it; a narrow
    panel gives up the description before the marker.
    """

    if not slash_panel_visible(text):
        return []

    panel_width = max(8, int(width or 0))
    matches = filter_commands(text, registry)
    if not matches:
        return [
            ("class:slash-panel.empty", _pad_line("No matching commands", panel_width)),
        ]

    name_width, marker_width, desc_width = _column_widths(matches, panel_width)
    visible, window_start = _visible_window(
        matches,
        max_rows=max_rows,
        selected_index=selected_index,
    )
    hidden_count = len(matches) - len(visible)

    fragments: "StyleAndTextTuples" = []
    for index, item in enumerate(visible):
        selected = selected_index == window_start + index
        fragments.extend(
            _row_fragments(
                item,
                selected=selected,
                panel_width=panel_width,
                name_width=name_width,
                marker_width=marker_width,
                desc_width=desc_width,
            )
        )
        if index < len(visible) - 1 or hidden_count > 0:
            fragments.append(("", "\n"))

    if hidden_count > 0:
        hint = f"+{hidden_count} more, keep typing to filter"
        fragments.append(("class:slash-panel.more", _pad_line(hint, panel_width)))

    return fragments


def _root_rows(
    rows: list["CommandCompletion"],
    query: str,
) -> list["CommandCompletion"]:
    candidates = [
        row for row in rows if " " not in row.text and row.text.casefold().startswith(query)
    ]
    first_class = [row for row in candidates if _first_class(row)]
    family = _named_family(candidates, first_class, query)
    family_rows = _family_rows(rows, family) if family else []
    shown = {
        row.text.casefold() for row in (*first_class, *family_rows) if not row.alias
    }
    typed = len(query) > 1
    plain = [
        row
        for row in candidates
        if not _first_class(row)
        and typed
        and (row.text.casefold() == query or row.target.casefold() not in shown)
    ]
    ordered = _exact_first(
        [*sorted(first_class, key=_rank), *sorted(plain, key=_text_key)],
        query,
    )
    if query == "/":
        # Help rather than whichever essential sorts first (``/clear``).
        ordered.sort(key=lambda row: row.text != "/help")
    if not family:
        return ordered

    # The family's root row (or, when only an alias named it, that alias)
    # sits right after any exact row, with the family directly under it.
    lead = 1 if ordered and ordered[0].text.casefold() == query else 0
    anchor = next(
        (row for row in ordered if not row.alias and row.text.casefold() == f"/{family}"),
        None,
    )
    if anchor is None:
        anchor = ordered[0]
    elif ordered.index(anchor) >= lead:
        ordered.remove(anchor)
        ordered.insert(lead, anchor)
    at = ordered.index(anchor) + 1
    return [*ordered[:at], *family_rows, *ordered[at:]]


def _subcommand_rows(
    rows: list["CommandCompletion"],
    query: str,
) -> list["CommandCompletion"]:
    candidates = [
        row for row in rows if " " in row.text and row.text.casefold().startswith(query)
    ]
    first_class = [row for row in candidates if _first_class(row)]
    shown = {row.text.casefold() for row in first_class if not row.alias}
    plain = [
        row
        for row in candidates
        if not _first_class(row)
        and (row.text.casefold() == query or row.target.casefold() not in shown)
    ]
    return _exact_first(
        [*sorted(first_class, key=_rank), *sorted(plain, key=_text_key)],
        query,
    )


def _led_by_typed_command(
    rows: list["CommandCompletion"],
    query: str,
    subcommands: list["CommandCompletion"],
) -> list["CommandCompletion"]:
    """``subcommands``, led by the row ``query`` spells without its trailing space.

    With no subcommand to follow, what comes next is arguments: no rows.
    """

    typed = query.rstrip()
    if not subcommands or typed == query:
        return subcommands
    spelled = [row for row in rows if row.text.casefold() == typed]
    if not spelled:
        return subcommands
    # The canonical spelling wins a text an alias shares.
    return [min(spelled, key=lambda row: row.alias), *subcommands]


def _named_family(
    candidates: list["CommandCompletion"],
    first_class: list["CommandCompletion"],
    query: str,
) -> str:
    """The root whose family the typed text names, or ``""``.

    Named by its exact spelling (an alias of the root counts, a lone letter
    does not), or by a prefix whose first-class rows all run that one root.
    """

    exact = next((row for row in candidates if row.text.casefold() == query), None)
    if exact is not None:
        if exact.alias and len(query) - 1 < _MIN_FAMILY_ALIAS_LENGTH:
            return ""
        return _root_named(exact)
    runs = {_runs(row) for row in first_class}
    if len(runs) != 1 or not any(not row.alias for row in first_class):
        return ""
    return _root_named(first_class[0])


def _family_rows(
    rows: list["CommandCompletion"],
    family: str,
) -> list["CommandCompletion"]:
    prefix = f"/{family} "
    return sorted(
        (row for row in rows if _first_class(row) and row.text.casefold().startswith(prefix)),
        key=_rank,
    )


def _with_canonical_root(query: str, registry: "CommandRegistry") -> str:
    """``query`` with a root alias replaced by the root it names."""

    head, space, rest = query.partition(" ")
    root = registry.get(head)
    if root is None:
        return query
    return f"/{root.name}{space}{rest}"


def _first_class(row: "CommandCompletion") -> bool:
    """A canonical command, or an alias that is a menu row of its own."""

    return not row.alias or row.listed


def _runs(row: "CommandCompletion") -> str:
    """The canonical spelling a row runs."""

    return (row.target or row.text).casefold()


def _root_named(row: "CommandCompletion") -> str:
    runs = _runs(row)
    return "" if " " in runs else runs.lstrip("/")


def _exact_first(
    rows: list["CommandCompletion"],
    query: str,
) -> list["CommandCompletion"]:
    exact = [row for row in rows if row.text.casefold() == query.rstrip()]
    return [*exact, *(row for row in rows if row not in exact)]


def _rank(row: "CommandCompletion") -> tuple[int, str]:
    return (_TIER_RANK.get(row.tier, _TIER_RANK["standard"]), _text_key(row))


def _text_key(row: "CommandCompletion") -> str:
    return row.text.casefold()


def _column_widths(
    matches: list["CommandCompletion"],
    panel_width: int,
) -> tuple[int, int, int]:
    """Widths of the name, marker and description columns.

    A column given zero width is dropped along with the gutter before it;
    the description goes first, so the marker survives a narrow terminal.
    """

    gutter = SLASH_PANEL_NAME_GUTTER
    longest = max((cell_len(item.text + item.hint) for item in matches), default=0)
    cap = min(
        SLASH_PANEL_NAME_MAX_WIDTH,
        max(1, panel_width - 2 * gutter - SLASH_PANEL_MARKER_WIDTH - 4),
    )
    name_width = max(1, min(max(SLASH_PANEL_NAME_MIN_WIDTH, longest), cap))
    remaining = panel_width - name_width - gutter - SLASH_PANEL_MARKER_WIDTH
    if remaining < 0:
        return name_width, 0, 0
    return name_width, SLASH_PANEL_MARKER_WIDTH, max(0, remaining - gutter)


def _row_fragments(
    item: "CommandCompletion",
    *,
    selected: bool,
    panel_width: int,
    name_width: int,
    marker_width: int,
    desc_width: int,
) -> "StyleAndTextTuples":
    base_style = "class:slash-panel.selected" if selected else "class:slash-panel"
    name_style = "class:slash-panel.selected.name" if selected else "class:slash-panel.name"
    desc_style = "class:slash-panel.selected.desc" if selected else "class:slash-panel.desc"
    gutter = " " * SLASH_PANEL_NAME_GUTTER

    fragments: "StyleAndTextTuples" = list(
        _fit_parts(
            [(name_style, item.text), (f"{base_style} class:slash-panel.hint", item.hint)],
            name_width,
            pad_style=base_style,
        )
    )
    used = name_width
    if marker_width:
        marker_class = (
            "class:slash-panel.marker.mutates"
            if item.on_enter in _MUTATING_MARKERS
            else "class:slash-panel.marker"
        )
        fragments.append((base_style, gutter))
        fragments.extend(
            _fit_parts(
                [(f"{base_style} {marker_class}", ON_ENTER_MARKERS.get(item.on_enter or "", ""))],
                marker_width,
                pad_style=base_style,
            )
        )
        used += SLASH_PANEL_NAME_GUTTER + marker_width
    if desc_width:
        parts = []
        if item.target:
            parts.append((f"{base_style} class:slash-panel.target", f"→ {item.target}  "))
        parts.append((desc_style, item.description or ""))
        fragments.append((base_style, gutter))
        fragments.extend(_fit_parts(parts, desc_width, pad_style=base_style))
        used += SLASH_PANEL_NAME_GUTTER + desc_width
    if used < panel_width:
        fragments.append((base_style, " " * (panel_width - used)))
    return fragments


def _visible_window(
    matches: list["CommandCompletion"],
    *,
    max_rows: int,
    selected_index: int | None,
) -> tuple[list["CommandCompletion"], int]:
    rows = max(1, max_rows)
    if len(matches) <= rows:
        return matches, 0
    if selected_index is None:
        return matches[:rows], 0

    bounded = max(0, min(selected_index, len(matches) - 1))
    start = min(max(0, bounded - rows + 1), max(0, len(matches) - rows))
    return matches[start : start + rows], start


def _fit_parts(
    parts: list[tuple[str, str]],
    width: int,
    *,
    pad_style: str,
) -> "StyleAndTextTuples":
    """Styled parts laid into exactly ``width`` cells: truncated, then padded."""

    fitted: "StyleAndTextTuples" = []
    used = 0
    for style, text in parts:
        room = width - used
        if not text or room <= 0:
            continue
        if cell_len(text) > room:
            text = truncate_cell_width(text, room)
        fitted.append((style, text))
        used += cell_len(text)
    if used < width:
        fitted.append((pad_style, " " * (width - used)))
    return fitted


def _pad_line(text: str, width: int) -> str:
    cells = cell_len(text)
    if cells >= width:
        return truncate_cell_width(text, width)
    return text + " " * (width - cells)


__all__ = [
    "ON_ENTER_MARKERS",
    "SLASH_PANEL_MAX_ROWS",
    "filter_commands",
    "slash_panel_fragments",
    "slash_panel_height",
    "slash_usage_hint",
    "slash_panel_visible",
]
