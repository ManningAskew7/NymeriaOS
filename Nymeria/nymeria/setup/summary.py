"""The setup summary card: what `nymeria init` ends on and `nymeria info` reprints.

One renderer and one set of inputs (the config as written to disk) for both,
so the reprint cannot drift from the finish screen. The card is plain data
(``SetupSummary`` of ``Section`` items) built by ``finalize.build_setup_summary``
from a ``WizardState``; this module only knows how to lay it out, how to read
the on-disk token state, and how to probe the backend.

Layout rules, which are the point of the module:

- A ``Field`` holds something a user copies (a path, URL, token, command). It
  is printed on ONE line and never hard-wrapped (``soft_wrap``), so a copy from
  the terminal never carries an inserted newline. A value too long for the line
  moves under its label instead of starting mid-line.
- A ``Note`` is prose, wrapped here behind a hanging indent, so every
  continuation line lines up with the first instead of restarting at column 0.
- A ``Command`` is a copy-paste command on its own indented line.
- A ``Check`` is a capability row: ``ok``/``--``, the name, and an optional
  hint (wrapped under the name) and command.

Everything is rendered as ``rich.text.Text``, never markup, so a value such as
``nymeriaos[local-rag]`` is printed as written.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional, Union

from rich.console import Console
from rich.rule import Rule
from rich.text import Text

# The left margin of every item, and the label column a Field's value starts
# after. "Terminal chat" (13) is the longest label in use.
INDENT = 2
LABEL_WIDTH = 15
# Where a Check's name starts: the indent plus "ok " / "-- ".
_CHECK_MARKER_WIDTH = 3


@dataclass(frozen=True)
class Field:
    """A labelled value to copy: one line, never hard-wrapped."""

    label: str
    value: str
    style: str = ""


@dataclass(frozen=True)
class Note:
    """Prose, wrapped with a hanging indent.

    ``under_value`` aligns it with the value of the Field above it (a note
    about that field) instead of the section margin.
    """

    text: str
    under_value: bool = False


@dataclass(frozen=True)
class Command:
    """A copy-paste command on its own line, under the item before it."""

    command: str


@dataclass(frozen=True)
class Check:
    """One capability row."""

    ok: bool
    name: str
    hint: str = ""
    command: str = ""


Item = Union[Field, Note, Command, Check]


@dataclass
class Section:
    title: str
    items: list[Item] = field(default_factory=list)
    # Short dim text after the title ("2 of 5 ready", "backend running").
    aside: str = ""


@dataclass
class SetupSummary:
    title: str
    sections: list[Section] = field(default_factory=list)


# --- rendering ----------------------------------------------------------------


def render_summary(summary: SetupSummary, console: Console) -> None:
    """Print the whole card: a title rule, then each non-empty section."""
    console.print()
    # One column short of the width, like every other line (_render_field).
    console.print(
        Rule(Text(summary.title, style="bold"), style="dim"), width=max(20, console.width - 1)
    )
    for section in summary.sections:
        render_section(section, console)
    console.print()


def render_section(section: Section, console: Console) -> None:
    if not section.items:
        return
    console.print()
    heading = Text(section.title, style="bold")
    if section.aside:
        heading.append(f"  {section.aside}", style="dim")
    console.print(heading)
    # The column the last Field's value started at, for an under_value Note.
    value_column = INDENT + LABEL_WIDTH
    for item in section.items:
        if isinstance(item, Field):
            value_column = _render_field(item, console)
        elif isinstance(item, Note):
            indent = value_column if item.under_value else INDENT
            _print_wrapped(Text(item.text), console, indent=indent)
        elif isinstance(item, Command):
            _render_command(item.command, console, indent=INDENT + 2)
        else:
            _render_check(item, console)


def _render_field(item: Field, console: Console) -> int:
    """Print one Field; returns the column its value starts at."""
    label_width = max(LABEL_WIDTH, len(item.label) + 2)
    prefix = " " * INDENT + item.label.ljust(label_width)
    # Strictly shorter than the width: a line that fills the last column makes
    # some terminals (Windows conhost) add a blank line after it.
    if len(prefix) + len(item.value) < console.width:
        line = Text(prefix)
        line.append(item.value, style=item.style)
        console.print(line, soft_wrap=True)
        return len(prefix)
    # Too long to sit beside its label: give it a line of its own, so the
    # terminal's visual wrap (soft, copy-safe) starts from a clean margin.
    console.print(Text(" " * INDENT + item.label), soft_wrap=True)
    _render_command(item.value, console, indent=INDENT + 2, style=item.style)
    return INDENT + 2


def _render_command(command: str, console: Console, *, indent: int, style: str = "bold") -> None:
    console.print(Text(" " * indent + command, style=style), soft_wrap=True)


def _render_check(item: Check, console: Console) -> None:
    marker = Text("ok ", style="green") if item.ok else Text("-- ", style="yellow")
    body = Text(item.name)
    if item.hint:
        body.append(f" ({item.hint})", style="" if item.ok else "dim")
    _print_wrapped(body, console, indent=INDENT + _CHECK_MARKER_WIDTH, first=marker)
    if item.command:
        _render_command(item.command, console, indent=INDENT + _CHECK_MARKER_WIDTH)


def _print_wrapped(
    text: Text, console: Console, *, indent: int, first: Optional[Text] = None
) -> None:
    """Wrap ``text`` to the console width behind a hanging indent.

    Every line starts at ``indent`` (the first one behind ``first``, which
    fills that indent's tail, e.g. a check marker). Wrapping is done here, not
    by a Rich layout, so no line carries trailing padding to the full width,
    and no line reaches the last column (see ``_render_field``).
    """
    width = max(20, console.width - indent - 1)
    for number, line in enumerate(text.wrap(console, width)):
        line.rstrip()
        if number == 0 and first is not None:
            prefix = Text(" " * (indent - len(first.plain)))
            prefix.append_text(first)
        else:
            prefix = Text(" " * indent)
        prefix.append_text(line)
        console.print(prefix, soft_wrap=True)


# --- the bootstrap token on disk ----------------------------------------------


TokenStatus = Literal["ready", "used", "expired", "missing", "in_container", "unknown"]


@dataclass(frozen=True)
class TokenState:
    """Where the first-run sign-in token stands.

    ``ready``: unused and unexpired (``token`` is its raw value; ``path`` is
    set only when the file still holds it). ``used``: a sign-in already spent
    it (the accounts repo then deletes the file). ``expired``: past its
    lifetime, or revoked, before anyone used it. ``missing``: unused, but its
    file is gone (deleted by hand, or never written). ``in_container``: a
    Docker install, whose data lives in the container (``read_command`` reads
    it, or ``token`` carries a value already read back). ``unknown``: no
    accounts DB yet, so nothing to go on.
    """

    status: TokenStatus
    path: Optional[Path] = None
    token: Optional[str] = field(default=None, repr=False)
    expires_at: Optional[datetime] = None
    read_command: str = ""


def read_token_state(data_dir: Path, *, known_token: Optional[str] = None) -> TokenState:
    """The native install's bootstrap-token state, read without consuming it.

    Never authenticates with the token (that would spend it and delete the
    file) and never writes the accounts DB: the file supplies the raw value,
    a read-only lookup by its hash (``peek_bootstrap_token``) the rest.
    ``known_token`` is a value minted this run, which identifies the record
    exactly even after a sign-in deleted the file.
    """
    from ..core.accounts import BOOTSTRAP_TOKEN_FILENAME, TOKEN_PATTERN, peek_bootstrap_token

    path = data_dir / BOOTSTRAP_TOKEN_FILENAME
    try:
        match = TOKEN_PATTERN.search(path.read_text(encoding="utf-8"))
        from_file = match.group(0) if match else None
    except OSError:
        from_file = None
    record = peek_bootstrap_token(data_dir / "accounts.db", from_file or known_token)
    if record is None:
        if from_file:
            # A token on disk but no readable record (a legacy schema, or a
            # DB mid-reset): offer it, nothing says it is spent.
            return TokenState("ready", path=path, token=from_file)
        return TokenState("unknown", path=path)
    if record.used:
        return TokenState("used", path=path)
    if record.revoked or (
        record.expires_at is not None and record.expires_at <= datetime.now(timezone.utc)
    ):
        return TokenState("expired", path=path, expires_at=record.expires_at)
    if from_file:
        return TokenState("ready", path=path, token=from_file, expires_at=record.expires_at)
    if known_token:
        return TokenState("ready", token=known_token, expires_at=record.expires_at)
    return TokenState("missing", path=path, expires_at=record.expires_at)


def format_local_time(moment: datetime) -> str:
    """``25 Nov 2026 09:35`` in this machine's local time."""
    return moment.astimezone().strftime("%d %b %Y %H:%M")


# --- the backend probe --------------------------------------------------------


def health_ok(url: str, *, timeout: float = 2.0) -> bool:
    """One ``/health`` request: True on a 2xx answer within ``timeout``.

    Every failure is False, including a listener that does not speak HTTP (an
    SSH banner, another program on the port), so no caller crashes on
    whatever happens to answer. The probe never routes through a configured
    HTTP proxy: it targets this machine.
    """
    import http.client
    import urllib.error
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as response:
            return 200 <= getattr(response, "status", 200) < 300
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return False


def backend_status(base_url: str, *, timeout: float = 1.0) -> str:
    """``"running"`` when ``/health`` answers 2xx within ``timeout``, else ``"not running"``."""
    return "running" if health_ok(f"{base_url}/health", timeout=timeout) else "not running"


# --- `nymeria info` -----------------------------------------------------------


def add_info_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--show-token",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Print the one-time sign-in token's value (default: only when the "
            "output is a terminal, so a piped or logged run never carries it)"
        ),
    )


def run_info(args: argparse.Namespace, *, console: Optional[Console] = None) -> int:
    """Reprint the setup summary for the install at this process's root.

    The root is whatever run.py selected before this runs: a global
    ``--root``, the ``NYMERIA_PROJECT_ROOT`` export, or discovery.
    """
    from . import finalize

    console = console or Console()
    installed = finalize.installed_state()
    if installed is None:
        where = finalize.default_init_root()
        console.print(
            Text(f"No Nymeria install found at {where}. Set one up with:", style="yellow"),
            soft_wrap=True,
        )
        _render_command(finalize._nymeria_command("init", root=where), console, indent=INDENT)
        return 1
    state, config_path = installed

    show_token = args.show_token
    if show_token is None:
        show_token = sys.stdout.isatty()
    summary = finalize.build_setup_summary(
        state,
        config_path=config_path,
        token=finalize.token_state_for(state),
        show_token=bool(show_token),
        capabilities=finalize.capability_checks_from_disk(state, config_path),
        backend=backend_status(finalize.local_base_url(state)),
        for_info=True,
    )
    render_summary(summary, console)
    return 0


__all__ = [
    "Check",
    "Command",
    "Field",
    "Note",
    "Section",
    "SetupSummary",
    "TokenState",
    "add_info_arguments",
    "backend_status",
    "format_local_time",
    "health_ok",
    "read_token_state",
    "render_section",
    "render_summary",
    "run_info",
]
