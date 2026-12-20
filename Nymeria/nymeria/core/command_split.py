"""How the command layer reads a typed command line into words.

A command line is not a shell line. Command words and declared arguments are
split on white space, with quotes for grouping; free text arrives as typed
(the binder slices it from the source, which is why every word remembers
where it came from). The reading is ``shlex.split(posix=True)`` changed only
where a shell reading loses or refuses ordinary text:

- Words are separated by the white space shlex uses (space, tab, CR, LF).
  Any other character, a non-breaking space included, is part of a word.
- A quote (``"`` or ``'``) opens a quoted span only at the start of a word,
  directly after ``=`` inside a word (``--opt="x y"``, ``key='v w'``), or
  directly after a closing quote (so ``shlex.quote``'s ``'it'"'"'s'`` reads
  as ``it's``). Anywhere else it is an ordinary character: ``Bob's``,
  ``55"``, ``6'2"``.
- A span closes at its quote character unless a letter, a digit or an
  underscore follows it: white space, the end of the line, another quote
  or punctuation may follow (``"Buy milk".`` reads ``Buy milk.``,
  ``"milk", "eggs"`` reads ``milk,`` and ``eggs``). A matching quote inside
  a word is an ordinary character, so ``'tis`` never pairs with the
  apostrophe of a later ``don't``.
- A span never runs past a quote of its own kind that starts a later word:
  that later quote is the user opening a new phrase, so the first one never
  closed (``"milk"and "eggs"`` does not read as one phrase).
- Inside single quotes everything is literal. Inside double quotes a
  backslash escapes only ``"`` and ``\\``. Outside quotes a backslash is an
  ordinary character (``C:\\Users\\me``).
- A quote that opens and never closes is an ordinary character, and the
  reading reports where it was, so a caller that needs grouping can refuse
  the line.
- No comments, no ``$``, no backtick meaning.

Guarantee: reading ``shlex.quote(s)`` gives exactly ``[s]``, reading
``" ".join(shlex.quote(w) for w in words)`` gives ``words``, and a line with
no quote character and no backslash reads as ``shlex.split`` reads it.

Stdlib only: the bots and the thin clients may import it.
"""

from __future__ import annotations

import re
import shlex
from bisect import bisect_right
from dataclasses import dataclass

_SEPARATORS = frozenset(" \t\r\n")
_QUOTES = frozenset("'\"")
_DOUBLE_QUOTED_ESCAPE = re.compile(r'\\([\\"])')


class Word(str):
    """One word of a command line: its value, plus where it came from.

    ``quoted`` is true when the word BEGINS with a quoted span (``"--json"``,
    ``'a b'``): such a word is a value, never an option. ``start`` and ``end``
    are its offsets in the text that was read, quotes included, ``end``
    exclusive. String methods return plain ``str``.
    """

    quoted: bool
    start: int
    end: int

    # Defaults keep the copy and pickle protocols (which call ``cls(value)``
    # and then restore the attributes) working.
    def __new__(
        cls, value: str = "", quoted: bool = False, start: int = 0, end: int = 0
    ) -> Word:
        word = super().__new__(cls, value)
        word.quoted = quoted
        word.start = start
        word.end = end
        return word


@dataclass(frozen=True)
class CommandLine:
    """The words of a command line, and the offsets of every quote that
    opened and never closed (each read as an ordinary character)."""

    words: tuple[Word, ...]
    unclosed: tuple[int, ...] = ()


def read_line(text: str) -> CommandLine:
    """Read ``text`` into words (the module docstring has the rules)."""
    closes = _closing_quotes(text)
    word_starts = _word_start_quotes(text)
    words: list[Word] = []
    unclosed: list[int] = []
    length = len(text)
    index = 0
    while index < length:
        if text[index] in _SEPARATORS:
            index += 1
            continue
        start = index
        chars: list[str] = []
        quoted = False
        after_close = False
        while index < length and text[index] not in _SEPARATORS:
            char = text[index]
            if char in _QUOTES and (
                index == start or after_close or text[index - 1] == "="
            ):
                candidates = closes[char]
                found = bisect_right(candidates, index)
                close = candidates[found] if found < len(candidates) else None
                if close is not None:
                    starts = word_starts[char]
                    later = bisect_right(starts, index)
                    if later < len(starts) and starts[later] < close:
                        close = None
                if close is not None:
                    content = text[index + 1 : close]
                    if char == '"':
                        content = _DOUBLE_QUOTED_ESCAPE.sub(r"\1", content)
                    chars.append(content)
                    quoted = quoted or index == start
                    index = close + 1
                    after_close = True
                    continue
                unclosed.append(index)
            chars.append(char)
            after_close = False
            index += 1
        words.append(Word("".join(chars), quoted, start, index))
    return CommandLine(tuple(words), tuple(unclosed))


def quote_word(value: str) -> str:
    """Spell ``value`` so :func:`read_line` gives it back as one word.

    A value that already reads back as itself, unquoted, is left bare (so a
    stored ``--flag`` stays an option and ``Bob's`` stays readable); any
    other is shell-quoted.
    """
    line = read_line(value)
    if (
        not line.unclosed
        and len(line.words) == 1
        and line.words[0] == value
        and not line.words[0].quoted
    ):
        return value
    return shlex.quote(value)


def _closing_quotes(text: str) -> dict[str, list[int]]:
    """Every offset, per quote character, where a span of that quote may
    close: not followed by a letter, a digit or an underscore, and for a
    double quote not escaped. Whether a double quote is escaped depends
    only on the backslashes right before it (an odd run escapes it), so
    one pass serves every span, whatever its start: the reading stays
    linear however many quotes never close."""
    closes: dict[str, list[int]] = {"'": [], '"': []}
    backslashes = 0
    last = len(text) - 1
    for index, char in enumerate(text):
        if (
            char in _QUOTES
            and (index == last or not _continues_word(text[index + 1]))
            and not (char == '"' and backslashes % 2)
        ):
            closes[char].append(index)
        backslashes = backslashes + 1 if char == "\\" else 0
    return closes


def _continues_word(char: str) -> bool:
    """Whether ``char`` right after a quote means the quote sits inside a
    word (``don't``, ``6'2``) and so cannot close a span."""
    return char.isalnum() or char == "_"


def _word_start_quotes(text: str) -> dict[str, list[int]]:
    """Every offset, per quote character, where that quote starts a word
    that is not the first thing in the text."""
    starts: dict[str, list[int]] = {"'": [], '"': []}
    for index in range(1, len(text)):
        if text[index] in _QUOTES and text[index - 1] in _SEPARATORS:
            starts[text[index]].append(index)
    return starts


__all__ = ["CommandLine", "Word", "quote_word", "read_line"]
