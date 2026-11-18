"""How a message is read when looking for a slash command typed inside it.

A credential typed after ``/auth set CODE`` must never become a model turn,
a line of channel context, or a line of terminal history. Three places ask
"is there a command in this text?" (the chat route's refusal, the Discord
bot's recent-messages block, the terminal's input history), and they must
read the text the same way or a spelling one of them misses is the leak.
This module is that one reading. It is deliberately dependency-free: the
thin clients import it.

The reading is best effort by nature. It follows what people and chat apps
actually put in front of a command (a quote mark, code ticks, a mention, a
wrapper such as ``/quick``, a relay's own line above the text) and stops at
the first ordinary word. A mistyped command name is an ordinary word.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Iterator

# What may sit in front of a command on its line: whitespace, markdown the
# instruction was copied with (a quote mark, code ticks, emphasis, a bullet,
# a spoiler bar, an escaping backslash), and a chat platform's own mention
# tokens (Discord ``<@123>``, Teams ``<at>Name</at>``).
_LEAD = re.compile(r"(?:[\s>`\"'*_~|\\\-•]+|<[@#][!&]?\w+>|<at>.*?</at>)+")
# The same markdown closing behind the command word.
_TRAIL = "`\"'*_~|"
# ``/auth@BotName``: the bot-addressed command spelling of Telegram groups.
_BOT_SUFFIX = re.compile(r"^(/[^\s@]+)@\S+")
# How many leading tokens of a line are walked through (``/quick @work
# /auth set ...`` is three).
_MAX_LEADING_TOKENS = 32


def normalise_message(text: str) -> str:
    """Fold what looks the same into what is the same: entity-encoded text
    (Slack hands ``&gt;`` over), compatibility forms (a fullwidth slash, a
    no-break space), and invisible format characters (a zero-width space)."""
    folded = unicodedata.normalize("NFKC", html.unescape(str(text or "")))
    return "".join(ch for ch in folded if unicodedata.category(ch) != "Cf")


def command_candidates(message: str) -> Iterator[tuple[str, str]]:
    """Every place in ``message`` where a slash command may start, as
    ``(command word, the rest of its line)``.

    Each LINE is read on its own, because a relay may put a line above what
    the person typed (Discord names the sender) and a person may put a
    sentence above the command; a command's arguments end with its line.
    On a line, mentions and leading commands are walked through, each
    yielded in turn (``/quick /auth set K7Q2 x`` yields ``/quick`` and then
    ``/auth``), since a command that carries a prompt hands its tail on.
    ``!auth`` (Slack) and ``/auth@Bot`` (Telegram) come back as ``/auth``.
    """
    for line in normalise_message(message).splitlines():
        rest = line
        for _ in range(_MAX_LEADING_TOKENS):
            lead = _LEAD.match(rest)
            if lead is not None:
                rest = rest[lead.end() :]
            parts = rest.split(maxsplit=1)
            if not parts:
                break
            head, rest = parts[0], (parts[1] if len(parts) > 1 else "")
            if head.startswith("@"):
                continue
            if head.startswith("!"):
                head = "/" + head[1:]
            if not head.startswith("/"):
                break
            head = _BOT_SUFFIX.sub(r"\1", head, count=1).rstrip(_TRAIL)
            if len(head) > 1:
                yield head, rest


def has_command_line(message: str) -> bool:
    """Does any line of ``message`` read as a slash command?"""
    return next(command_candidates(message), None) is not None
