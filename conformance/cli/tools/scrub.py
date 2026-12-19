"""Deterministic scrubbing of recorded SSE payload lines.

Scrubbing works on the payload TEXT, never on a parsed and re-serialized
object, so every byte the scrubber does not replace is exactly what the
server sent. Each replacement is a plain ASCII token that needs no JSON
escaping, so a scrubbed line is still the same JSON shape.

One ``Scrubber`` instance covers one recording (one fixture, or the holder and
queuer fixtures of one concurrent recording): the same real value always maps
to the same placeholder inside it, numbered in first-seen order, so id
matching in a reducer (a tool result naming its call, a queued prompt id
coming back in ``prompt_injected``) still works on the scrubbed stream.

The placeholder scheme (also in the README):

| Category | Real value | Placeholder |
| --- | --- | --- |
| thread | a known thread id, or any value of a ``*thread_id`` key | ``thread-N`` |
| uuid | 8-4-4-4-12 hex | ``00000000-0000-0000-0000-NNNNNNNNNNNN`` |
| hex32 | 32 hex digits (uuid4 hex: turn, prompt, batch ids) | 24 zeros + 8 digits |
| call | a provider's tool-call id (``toolu_...``, ``call_...``), which thread history carries where the stream carries a UUID | ``call-N`` |
| user | value of a ``user_id``/``owner``/``resolved_by`` key | ``user-N`` |
| email | an email address | ``user-N@example.invalid`` |
| path | an absolute path under ``/home``, ``/opt``, ``/root`` | ``/scrubbed/path-N`` |
| secret | a bearer header or an API-key shaped string | ``redacted-N`` |
| literal | a string the recorder was told to scrub (a host or person name) | ``scrubbed-N`` |
| time | an ISO-8601 timestamp, or an epoch number under a ``*_at`` key | rebased: the first one seen becomes 2000-01-01T00:00:00 UTC, the gaps between them are kept |
| zone | an IANA time zone name (``Area/City``) | ``Etc/UTC`` |

Kept real on purpose: durations, token counts, sequence numbers and model
names. The reducer reads token counts (session usage) and durations (tool
steps), and none of them identifies anyone.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

TIME_BASE = datetime(2000, 1, 1, tzinfo=timezone.utc)

_THREAD_KEY_RE = re.compile(r'"([A-Za-z_]*thread_id|threadId)"(\s*:\s*)"((?:[^"\\]|\\.)*)"')
_USER_KEY_RE = re.compile(r'"(user_id|userId|owner|resolved_by)"(\s*:\s*)"((?:[^"\\]|\\.)*)"')
_SECRET_RES = (
    re.compile(r"[Bb]earer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bnym_[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:sk|cpx|pk|rk)-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/(?:home|opt|root)/[^\s\"'\\<>|]*")
_UUID_RE = re.compile(
    r"(?<![0-9A-Fa-f-])[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}(?![0-9A-Fa-f-])"
)
_HEX32_RE = re.compile(r"(?<![0-9A-Fa-f])[0-9a-f]{32}(?![0-9A-Fa-f])")
_CALL_ID_RE = re.compile(r"\b(?:toolu|call|srvtoolu)_[A-Za-z0-9]{12,}\b")
# One pass over both timestamp shapes, so the clock origin is the first
# timestamp in text order: an ISO-8601 string, or an epoch number under a
# ``*_at`` key.
_TIME_RE = re.compile(
    r"\b(?P<date>\d{4}-\d{2}-\d{2})(?P<sep>[T ])(?P<clock>\d{2}:\d{2}:\d{2})(?P<fraction>\.\d+)?"
    r"(?P<offset>Z|[+-]\d{2}:\d{2})?\b"
    r'|"(?P<key>[A-Za-z_]*_at)"(?P<colon>\s*:\s*)(?P<epoch>\d{9,10}(?:\.\d+)?)(?![\d.eE])'
)
_ZONE_RE = re.compile(
    r"\b(?:Africa|America|Antarctica|Arctic|Asia|Atlantic|Australia|Europe|Indian|Pacific)"
    r"/[A-Za-z_]+(?:/[A-Za-z_]+)?"
)

_MIN_GLOBAL_THREAD_ID = 8
_UUID_PLACEHOLDER_PREFIX = "00000000-0000-0000-0000-"
_HEX32_PLACEHOLDER_PREFIX = "0" * 24


class Scrubber:
    """Maps real identifiers in payload text to stable placeholders."""

    def __init__(
        self,
        *,
        thread_ids: tuple[str, ...] | list[str] = (),
        literals: tuple[str, ...] | list[str] = (),
    ) -> None:
        self._maps: dict[str, dict[str, str]] = {}
        self._time_origin: datetime | None = None
        self.counts: dict[str, int] = {}
        for thread_id in thread_ids:
            self._placeholder("thread", thread_id)
        self._literals = [literal for literal in literals if literal]

    def scrub(self, text: str) -> str:
        """Scrub one payload line (or any JSON text) and return it."""

        for pattern in _SECRET_RES:
            text = pattern.sub(
                lambda m: self._count("secret", self._placeholder("secret", m.group(0))), text
            )
        text = _THREAD_KEY_RE.sub(lambda m: self._keyed(m, "thread"), text)
        text = _USER_KEY_RE.sub(lambda m: self._keyed(m, "user"), text)
        # A thread id also turns up in prose (a dispatch notice, a title equal
        # to the id). Distinctive ids are replaced everywhere, longest first so
        # an id that is a prefix of another stays whole; a short one could be
        # an ordinary word, so it is only replaced where a key names it.
        threads = self._maps.get("thread", {})
        for real in sorted(threads, key=len, reverse=True):
            if len(real) >= _MIN_GLOBAL_THREAD_ID and real in text:
                text = text.replace(real, self._count("thread", threads[real]))
        for literal in self._literals:
            if literal in text:
                text = text.replace(
                    literal, self._count("literal", self._placeholder("literal", literal))
                )
        text = _EMAIL_RE.sub(self._email, text)
        text = _PATH_RE.sub(
            lambda m: self._count("path", self._placeholder("path", m.group(0))), text
        )
        text = _UUID_RE.sub(self._uuid, text)
        text = _HEX32_RE.sub(self._hex32, text)
        text = _CALL_ID_RE.sub(
            lambda m: self._count("call", self._placeholder("call", m.group(0))), text
        )
        text = _ZONE_RE.sub(lambda m: self._count("zone", "Etc/UTC"), text)
        return _TIME_RE.sub(self._time, text)

    def _keyed(self, match: re.Match[str], category: str) -> str:
        key, separator, value = match.groups()
        if value and not _is_placeholder(category, value):
            value = self._count(category, self._placeholder(category, value))
        return f'"{key}"{separator}"{value}"'

    def _email(self, match: re.Match[str]) -> str:
        value = match.group(0)
        if value.endswith("@example.invalid"):
            return value
        return self._count("email", self._placeholder("email", value))

    def _uuid(self, match: re.Match[str]) -> str:
        value = match.group(0)
        if _is_placeholder("uuid", value):
            return value
        return self._count("uuid", self._placeholder("uuid", value.lower()))

    def _hex32(self, match: re.Match[str]) -> str:
        value = match.group(0)
        if _is_placeholder("hex32", value):
            return value
        return self._count("hex32", self._placeholder("hex32", value))

    def _time(self, match: re.Match[str]) -> str:
        if match.group("epoch") is not None:
            number = match.group("epoch")
            shifted = self._rebase(datetime.fromtimestamp(float(number), tz=timezone.utc))
            value = f"{shifted.timestamp():.{len(number.partition('.')[2])}f}"
            return f'"{match.group("key")}"{match.group("colon")}{self._count("time", value)}'
        date, separator, clock, fraction, offset = match.group(
            "date", "sep", "clock", "fraction", "offset"
        )
        try:
            parsed = datetime.fromisoformat(f"{date}T{clock}{fraction or ''}{offset or ''}")
        except ValueError:
            return match.group(0)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        shifted = self._rebase(parsed)
        if offset and offset not in ("Z", "+00:00"):
            shifted = shifted.astimezone(timezone(_offset_delta(offset)))
        text = f"{shifted:%Y-%m-%d}{separator}{shifted:%H:%M:%S}"
        if fraction:
            digits = len(fraction) - 1
            text += "." + f"{shifted.microsecond:06d}"[:digits].ljust(digits, "0")
        return self._count("time", text + (offset or ""))

    def _rebase(self, moment: datetime) -> datetime:
        if self._time_origin is None:
            self._time_origin = moment
        return TIME_BASE + (moment - self._time_origin)

    def _placeholder(self, category: str, value: str) -> str:
        mapping = self._maps.setdefault(category, {})
        if value not in mapping:
            mapping[value] = _format_placeholder(category, len(mapping) + 1)
        return mapping[value]

    def _count(self, category: str, replacement: str) -> str:
        self.counts[category] = self.counts.get(category, 0) + 1
        return replacement


def _format_placeholder(category: str, number: int) -> str:
    if category == "uuid":
        return f"{_UUID_PLACEHOLDER_PREFIX}{number:012d}"
    if category == "hex32":
        return f"{_HEX32_PLACEHOLDER_PREFIX}{number:08d}"
    if category == "email":
        return f"user-{number}@example.invalid"
    if category == "path":
        return f"/scrubbed/path-{number}"
    if category == "secret":
        return f"redacted-{number}"
    if category == "literal":
        return f"scrubbed-{number}"
    return f"{category}-{number}"


def _is_placeholder(category: str, value: str) -> bool:
    if category == "uuid":
        return value.startswith(_UUID_PLACEHOLDER_PREFIX)
    if category == "hex32":
        return value.startswith(_HEX32_PLACEHOLDER_PREFIX)
    return re.fullmatch(rf"{category}-\d+", value) is not None


def _offset_delta(offset: str) -> timedelta:
    sign = -1 if offset.startswith("-") else 1
    hours, minutes = offset[1:].split(":")
    return sign * timedelta(hours=int(hours), minutes=int(minutes))
