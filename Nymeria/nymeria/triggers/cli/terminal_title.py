"""The terminal window or tab is named after the open thread.

With several terminals open, the title is what tells them apart. The REPL
shows the thread's title there while it runs and puts back what was there
when it leaves.

Two ways to reach the title, by platform:

- Windows: the console API, which Windows Terminal and a bare console window
  both honour. The title is read before it is first changed, so leaving
  restores it exactly.
- Elsewhere: the xterm title sequence on the terminal itself. A terminal
  cannot be asked for its title, so the old one is pushed on the terminal's
  title stack and popped on the way out. A terminal with no title stack
  ignores both, which is why the title is also cleared before the pop: there
  the tab falls back to its default instead of keeping a thread's name.

Stdlib only: the thin client imports this.
"""

from __future__ import annotations

import sys
import unicodedata
from collections.abc import Callable
from typing import Any, Protocol

# What the title says while the open thread has no title of its own.
APP_TITLE = "Nymeria"

_MAX_TITLE_CHARS = 120
_SET_TITLE = "\x1b]0;{title}\x07"
_PUSH_TITLE = "\x1b[22;0t"
_POP_TITLE = "\x1b[23;0t"
# Terminal families that print a title sequence instead of acting on it
# (the first part of `TERM`, so `linux-16color` counts).
_TITLELESS_TERM_FAMILIES = frozenset({"linux", "eterm"})
# Control characters and the Unicode line and paragraph separators become
# spaces, so the words either side stay apart.
_BREAKING_CATEGORIES = frozenset({"Cc", "Zl", "Zp"})
# Dropped outright. A lone surrogate can leave Python as a raw control byte
# (stdout encodes it with `surrogateescape` under a C locale), and format
# characters include the direction overrides that make a title read backwards.
_DROPPED_CATEGORIES = frozenset({"Cs", "Cf"})


def printable(text: str) -> str:
    """``text`` on one line, with nothing a terminal would act on."""

    kept: list[str] = []
    for char in text:
        category = unicodedata.category(char)
        if category in _BREAKING_CATEGORIES:
            kept.append(" ")
        elif category not in _DROPPED_CATEGORIES:
            kept.append(char)
    return "".join(kept)


def clean_title(title: str) -> str:
    """``title`` as one printable line of bounded length.

    Thread titles are written by users and by models. A control character in
    one would end the title sequence early and hand the rest of the title to
    the terminal as commands, so none may pass.
    """

    text = " ".join(printable(str(title or "")).split())
    if len(text) > _MAX_TITLE_CHARS:
        text = text[: _MAX_TITLE_CHARS - 3].rstrip() + "..."
    return text


class _TitleBackend(Protocol):
    def save(self) -> None: ...

    def set(self, title: str) -> None: ...

    def restore(self) -> None: ...


class _EscapeSequenceTitle:
    """The xterm title sequences, written to the terminal."""

    def __init__(self, write: Callable[[str], None]) -> None:
        self._write = write

    def save(self) -> None:
        self._write(_PUSH_TITLE)

    def set(self, title: str) -> None:
        self._write(_SET_TITLE.format(title=title))

    def restore(self) -> None:
        self._write(_SET_TITLE.format(title="") + _POP_TITLE)


class _ConsoleApiTitle:
    """The Windows console title, read and set through the console API."""

    def __init__(
        self,
        read: Callable[[], str | None],
        write: Callable[[str], None],
    ) -> None:
        self._read = read
        self._write = write
        self._saved: str | None = None

    def save(self) -> None:
        self._saved = self._read()

    def set(self, title: str) -> None:
        self._write(title)

    def restore(self) -> None:
        saved, self._saved = self._saved, None
        if saved is not None:
            self._write(saved)


class TerminalTitle:
    """Shows a title on the terminal and restores the old one afterwards.

    Built with no backend it does nothing, which is what a pipe, a plain
    renderer or a terminal without titles gets. A title that cannot be
    written is dropped: a tab's name is never worth an error in the REPL.
    """

    def __init__(self, backend: _TitleBackend | None = None) -> None:
        self._backend = backend
        self._shown: str | None = None

    def show(self, title: str) -> None:
        backend = self._backend
        text = clean_title(title)
        if backend is None or not text or text == self._shown:
            return
        try:
            if self._shown is None:
                backend.save()
            backend.set(text)
        except (OSError, ValueError):
            return
        self._shown = text

    def restore(self) -> None:
        backend = self._backend
        if backend is None or self._shown is None:
            return
        self._shown = None
        try:
            backend.restore()
        except (OSError, ValueError):
            return


def terminal_title_for(
    capabilities: Any,
    *,
    platform: str = sys.platform,
    stream: Any = None,
) -> TerminalTitle:
    """The title control for a REPL running with ``capabilities``."""

    terminal: Any = stream if stream is not None else sys.__stdout__
    if (
        getattr(capabilities, "renderer", "plain") == "plain"
        or not getattr(capabilities, "is_interactive", False)
        or not _is_terminal(terminal)
    ):
        return TerminalTitle()
    if platform == "win32":
        return TerminalTitle(_ConsoleApiTitle(_read_console_title, _write_console_title))
    term_family = str(getattr(capabilities, "term", "") or "").split("-")[0]
    if term_family in _TITLELESS_TERM_FAMILIES:
        return TerminalTitle()

    def write(text: str) -> None:
        terminal.write(text)
        terminal.flush()

    return TerminalTitle(_EscapeSequenceTitle(write))


def _is_terminal(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _console_api() -> Any:
    import ctypes

    # `WinDLL` only exists on Windows; resolved by name so the module type
    # checks everywhere (as `capabilities` does).
    win_dll: Any = getattr(ctypes, "WinDLL")
    return win_dll("kernel32", use_last_error=True)


def _read_console_title() -> str | None:
    """The console's title, or None when it cannot be read."""

    import ctypes

    # Titles longer than the buffer come back cut short, which is still the
    # start of the right title.
    buffer = ctypes.create_unicode_buffer(1024)
    ctypes.set_last_error(0)
    if _console_api().GetConsoleTitleW(buffer, len(buffer)):
        return buffer.value
    # A length of 0 is both an empty title and a failed read: only the error
    # code tells them apart, and an empty title is one to put back.
    return "" if ctypes.get_last_error() == 0 else None


def _write_console_title(title: str) -> None:
    if not _console_api().SetConsoleTitleW(title):
        raise OSError("the console refused the title")
