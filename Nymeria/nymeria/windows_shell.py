"""Multi-line commands on Windows ``cmd.exe``.

``subprocess`` with ``shell=True`` on Windows runs ``cmd.exe /c <command>``,
and cmd stops reading a ``/c`` command at the first line break: the rest is
dropped without a word and the exit code is the first line's. A batch file
has no such limit, so a multi-line command is written to a temporary ``.cmd``
and that file is run instead. Single-line commands are left exactly as they
were (no file, no change in ``%`` handling).

What a batch file cannot do is carry a line break INSIDE a double-quoted
argument (``python -c "..."`` spread over several lines): cmd splits the
script into commands at every line break regardless of quotes. That case is
refused rather than run in pieces.

Stdlib only, at the package root: the bash tool, the lifecycle-hook
``run_command`` action and the thin CLI's status-bar script segments all use
it, and the thin CLI must never import the agent harness.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from typing import Optional

# Shared prefix with bash's other temp files, so the background-job temp
# sweep (tools/bash_background.sweep_stale_output_files) ages these out too.
BATCH_PREFIX = "nymeria-bash-"

# A % that opens an argument reference (%0..%9, %*) and is not itself the
# second half of a %% escape.
_ARG_REFERENCE_RE = re.compile(r"(?<!%)%(?=[0-9*])")

QUOTED_LINE_BREAK = "quoted_line_break"
UNENCODABLE = "unencodable"


@dataclass(frozen=True)
class CmdLaunch:
    """What to hand to ``Popen(..., shell=True)`` for one command.

    ``command`` is the string to run; ``batch_path`` is the temp file it runs
    (delete it once the process is done), or None when no file was needed.
    ``refused`` names why the command cannot run under cmd at all
    (``QUOTED_LINE_BREAK`` or ``UNENCODABLE``); ``command`` is then empty.
    """

    command: str
    batch_path: Optional[str] = None
    refused: Optional[str] = None


def has_line_break(command: str) -> bool:
    """True when a line break sits anywhere but the command's two ends."""
    body = command.strip()
    return "\n" in body or "\r" in body


def line_break_inside_quotes(command: str) -> bool:
    """True when a line break falls inside a double-quoted argument.

    cmd has no escape for ``"`` inside quotes and every ``"`` toggles the
    state, so a line whose quotes do not balance carries the open state over
    its line break, which is exactly the case no batch file can run.
    """
    inside = False
    for char in command.strip():
        if char == '"':
            inside = not inside
        elif char in "\r\n" and inside:
            return True
    return False


def oem_encoding() -> str:
    """The console (OEM) code page cmd reads a batch file in."""
    try:
        import ctypes

        return f"cp{ctypes.windll.kernel32.GetOEMCP()}"  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - not Windows, or no kernel32 access
        return "cp437"


def prepare_cmd_launch(command: str, *, directory: Optional[str] = None) -> CmdLaunch:
    """The cmd launch for ``command``: unchanged, via a temp batch, or refused.

    Surrounding whitespace is always stripped: a LEADING line break would
    otherwise end cmd's read before any command ran.
    """
    body = command.strip()
    if not has_line_break(body):
        return CmdLaunch(command=body)
    if line_break_inside_quotes(body):
        return CmdLaunch(command="", refused=QUOTED_LINE_BREAK)
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    # The batch never receives arguments, so %1..%9 and %* could only expand
    # to nothing: escape them, which keeps percent-encoded text intact
    # (url%20x%2Fy) exactly as the one-line form does. %% stays %%.
    lines = [_ARG_REFERENCE_RE.sub("%%", line) for line in lines]
    script = "@echo off\r\n" + "\r\n".join(lines) + "\r\n"
    try:
        data = script.encode(oem_encoding())
    except UnicodeEncodeError:
        # Replacing the character would run a different command than the one
        # asked for; a single-line command keeps full Unicode (it reaches
        # CreateProcess as UTF-16), a batch file does not.
        return CmdLaunch(command="", refused=UNENCODABLE)
    fd, path = tempfile.mkstemp(prefix=BATCH_PREFIX, suffix=".cmd", dir=directory)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    # Quoted for a path with spaces; subprocess wraps the whole thing again
    # for /c, which cmd's quote rule then strips back to one pair.
    return CmdLaunch(command=f'"{path}"', batch_path=path)


def remove_batch(path: Optional[str]) -> None:
    """Delete a temp batch file; never raises."""
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass  # already gone, or still locked by a dying cmd; the sweep ages it out


__all__ = [
    "BATCH_PREFIX",
    "CmdLaunch",
    "QUOTED_LINE_BREAK",
    "UNENCODABLE",
    "has_line_break",
    "line_break_inside_quotes",
    "oem_encoding",
    "prepare_cmd_launch",
    "remove_batch",
]
