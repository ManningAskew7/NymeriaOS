"""Failure text for an autonomous run's "Task failed" line.

Stdlib only: the scheduler imports this, and the Docker worker that runs the
scheduler must not load the agent harness for a string helper.

A turn that dies on a provider error raises with the text the error
classifier built (``agent_results.classify_stream_exception``): the provider's
own words first, then, after a blank line, the hints Nymeria appends (a
CLIProxy re-login or backoff hint, the add-a-fallback copy). The autonomous
paths used to cut that text at 200 characters. A provider's words alone
usually pass 200, so the cut landed mid-quote and the hints, the only
actionable part, never reached the "Task failed" line or the notification
(backlog #643). ``summarize_failure`` cuts the quoted provider text and keeps
the hints.
"""

from __future__ import annotations

from typing import Optional

# How much of the quoted provider text a failure line keeps.
FAILURE_BODY_MAX_CHARS = 200
# The hints are ours and short (a few hundred characters each). The bound is
# for a provider body that itself holds a blank line: everything after it is
# read as hints, and must not ride through unbounded.
FAILURE_HINTS_MAX_CHARS = 1000

_CUT = "..."
# A provider quote shorter than this says nothing; a hard-limited row then
# carries the hint alone.
_MIN_QUOTE_CHARS = 40


def _cut(text: str, limit: int) -> str:
    """``text`` within ``limit`` chars, ending in a visible marker when cut."""
    if len(text) <= limit:
        return text
    if limit <= len(_CUT):
        return text[:limit]
    return text[: limit - len(_CUT)].rstrip() + _CUT


def summarize_failure(
    error: object,
    *,
    body_chars: int = FAILURE_BODY_MAX_CHARS,
    total_chars: Optional[int] = None,
    joiner: str = "\n\n",
) -> str:
    """Failure text short enough for an event line, with its hints intact.

    The first paragraph (up to the first blank line) is the provider's text
    and is cut to ``body_chars``; what follows is kept, up to
    ``FAILURE_HINTS_MAX_CHARS``. A text with no blank line is just cut to
    ``body_chars``.

    ``total_chars`` is for a store with a hard limit (a notification row, a
    stored last-failure field). Real hints run 250 to 400 characters, longer
    than such a row, so there the hint LEADS and the provider quote follows
    only when at least ``_MIN_QUOTE_CHARS`` are left for it: what to do
    outranks what the provider said, the same order owner alerts use (#406).
    ``joiner`` replaces the blank line between the two parts (a one-line
    store wants a space).
    """
    text = str(error).strip()
    body, _, hints = text.partition("\n\n")
    body, hints = body.strip(), hints.strip()
    if joiner != "\n\n":
        hints = " ".join(hints.split())
    hints = _cut(hints, FAILURE_HINTS_MAX_CHARS)

    if total_chars is None:
        body = _cut(body, body_chars)
        return f"{body}{joiner}{hints}" if hints else body

    if not hints:
        return _cut(body, min(body_chars, total_chars))
    hints = _cut(hints, total_chars)
    room_for_body = total_chars - len(hints) - len(joiner)
    if room_for_body < _MIN_QUOTE_CHARS:
        return hints
    return f"{hints}{joiner}{_cut(body, min(body_chars, room_for_body))}"
