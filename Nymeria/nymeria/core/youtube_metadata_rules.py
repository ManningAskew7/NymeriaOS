"""YouTube metadata rules: a deterministic checker for titles, descriptions,
tags, hashtags, and chapters. Pure functions, no I/O.

Shared by the ``youtube_seo_check`` tool and the ``youtube_studio_update``
preview (``core/youtube_studio.py``), which refuses a write on any
``reject`` finding. A model cannot count characters reliably, so every limit
YouTube enforces is counted here instead.

Sources (read 2026-10-18; each is the Data API reference or YouTube's help centre):

- Title: 1 to 100 characters, no ``<`` or ``>`` (Data API ``videos``
  resource). The unit is undefined for emoji, so code points are counted and
  a title near the limit that carries astral characters gets a warning.
- Description: at most 5000 BYTES of UTF-8 in the API (the help centre says
  characters), no ``<`` or ``>``. Both counts are enforced.
- Tags: at most 500 in total, counted YouTube's way: a tag containing a space
  is treated as quoted and the two quotes count, and each comma BETWEEN tags
  counts (``Foo-Baz`` costs 7, ``Foo Baz`` costs 9). No per-tag limit is
  documented; the common "30" is advice, so only a warning.
- Hashtags: more than 60 on one video and YouTube ignores all of them; up to
  3 (YouTube picks the "most engaging") show by the title. A tag that is
  only digits (``#1``) is not a hashtag, which matters for titles like
  "#1 GUNNER".
- Chapters: the first timestamp is 0:00, at least 3, ascending, each chapter
  at least 10 seconds.

Truncation points and the description "fold" have NO official numbers
(truncation is by pixel width): the previews here are labelled estimates.

Finding levels: ``reject`` (YouTube refuses the save), ``broken`` (saves,
but a feature silently does not work: chapters not shown, hashtags
ignored), ``warning`` (likely hurts the video), ``note`` (information).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, Optional, Sequence, Union

TITLE_MAX_CHARS = 100
DESCRIPTION_MAX_BYTES = 5000
DESCRIPTION_MAX_CHARS = 5000
TAGS_MAX_TOTAL = 500
#: Advice, not a rule: no per-tag limit is documented.
TAG_SOFT_MAX_CHARS = 30
HASHTAGS_IGNORED_ABOVE = 60
HASHTAGS_SPAM_WARN_ABOVE = 15
HASHTAGS_SHOWN_BY_TITLE = 3
CHAPTERS_MIN = 3
CHAPTER_MIN_SECONDS = 10
#: Truncation estimates (third-party; truncation is pixel-width based).
TITLE_SAFE_PREVIEW_CHARS = 55
TITLE_DESKTOP_PREVIEW_CHARS = 70
DESCRIPTION_FOLD_CHARS = 150
#: A title at or above this length with emoji may cross 100 if YouTube
#: counts an astral character as two.
_EMOJI_RISK_FROM_CHARS = 95

LEVELS = ("reject", "broken", "warning", "note")
_LEVEL_HEADINGS = {
    "reject": "WILL BE REJECTED (YouTube refuses to save this)",
    "broken": "WON'T WORK (saves, but YouTube ignores it)",
    "warning": "WARNINGS",
    "note": "NOTES",
}

_HASHTAG_RE = re.compile(r"(?<![\w&#/])#(\w+)", re.UNICODE)
#: A timestamp at the start of a line, optionally after a bullet or inside
#: brackets: ``0:00 Intro``, ``- 1:02:03 Boss``, ``(12:34) Ending``.
_CHAPTER_LINE_RE = re.compile(
    r"^\s*(?:[-*+•]\s*)?[\(\[]?((?:\d{1,2}:)?\d{1,2}:\d{2})[\)\]]?(?=\s|$)\s*[-–—:|]?\s*(.*)$"
)
_ISO_DURATION_RE = re.compile(r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$", re.IGNORECASE)
_CLOCK_RE = re.compile(r"^(?:(\d+):)?(\d{1,2}):(\d{2})$")


@dataclass(frozen=True)
class Finding:
    level: str
    field: str
    message: str


@dataclass(frozen=True)
class Chapter:
    seconds: int
    label: str
    line: int  # 1-based line number in the description


@dataclass(frozen=True)
class KeywordPlacement:
    keyword: str
    title_position: Optional[int]  # 0-based character index, None when absent
    in_description_opening: bool
    in_description: bool
    tag_match: str  # "exact", "partial", or "none"


@dataclass
class MetadataReport:
    title: str
    description: str
    tags: list[str]
    findings: list[Finding] = field(default_factory=list)
    hashtags_title: list[str] = field(default_factory=list)
    hashtags_description: list[str] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)
    keywords: list[KeywordPlacement] = field(default_factory=list)
    is_short: bool = False

    def add(self, level: str, field_name: str, message: str) -> None:
        self.findings.append(Finding(level, field_name, message))

    def by_level(self, level: str) -> list[Finding]:
        return [f for f in self.findings if f.level == level]

    @property
    def rejects(self) -> list[Finding]:
        return self.by_level("reject")

    @property
    def title_chars(self) -> int:
        return len(self.title)

    @property
    def description_chars(self) -> int:
        return len(self.description)

    @property
    def description_bytes(self) -> int:
        return len(self.description.encode("utf-8"))

    @property
    def tags_total(self) -> int:
        return tags_total(self.tags)

    def summary_line(self) -> str:
        counts = {level: len(self.by_level(level)) for level in LEVELS}
        return (
            f"YouTube metadata check: {counts['reject']} will be rejected, "
            f"{counts['broken']} won't work, {counts['warning']} warnings, {counts['note']} notes."
        )

    def render(self) -> str:
        lines = [self.summary_line()]
        for level in LEVELS:
            found = self.by_level(level)
            if found:
                lines.append(_LEVEL_HEADINGS[level] + ":")
                lines.extend(f"- {f.field}: {f.message}" for f in found)
        hashtag_count = len(self.hashtags_title) + len(self.hashtags_description)
        lines.append(
            "COUNTS: "
            f"title {self.title_chars}/{TITLE_MAX_CHARS} characters | "
            f"description {self.description_chars} characters, {self.description_bytes}/"
            f"{DESCRIPTION_MAX_BYTES} bytes | "
            f"tags {len(self.tags)}, {self.tags_total}/{TAGS_MAX_TOTAL} by YouTube's count | "
            f"hashtags {hashtag_count} (title {len(self.hashtags_title)}, "
            f"description {len(self.hashtags_description)})"
        )
        if len(self.title) > TITLE_SAFE_PREVIEW_CHARS:
            lines.append(
                "TITLE PREVIEW (estimates; YouTube truncates by pixel width): "
                f'~{TITLE_SAFE_PREVIEW_CHARS} chars (mobile, suggested): "{_cut(self.title, TITLE_SAFE_PREVIEW_CHARS)}" | '
                f'~{TITLE_DESKTOP_PREVIEW_CHARS} chars (desktop search): "{_cut(self.title, TITLE_DESKTOP_PREVIEW_CHARS)}"'
            )
        if self.description.strip():
            opening = _cut(" ".join(self.description.split()), DESCRIPTION_FOLD_CHARS)
            lines.append(f'DESCRIPTION OPENING (about what shows before "more", estimate): "{opening}"')
        if self.chapters:
            listed = " | ".join(f"{format_clock(c.seconds)} {c.label}".strip() for c in self.chapters)
            lines.append(f"CHAPTERS PARSED ({len(self.chapters)}): {listed}")
        if self.keywords:
            lines.append("FOCUS KEYWORDS:")
            lines.extend(f"- {_describe_placement(k)}" for k in self.keywords)
        return "\n".join(lines)


# =============================================================================
# Parsing helpers
# =============================================================================


def parse_tags(value: Union[str, Sequence[str], None]) -> list[str]:
    """Tags from a comma- or newline-separated string, or a list.

    Each tag is trimmed and loses surrounding double quotes (people paste
    ``"air wars"`` the way YouTube displays a multi-word tag); empty entries
    are dropped. Order is kept and duplicates are kept (the checker reports
    them).
    """
    if value is None:
        return []
    if isinstance(value, str):
        parts: Iterable[str] = re.split(r"[,\n]", value)
    else:
        parts = (str(item) for item in value)
    tags = []
    for part in parts:
        tag = part.strip().strip('"').strip()
        if tag:
            tags.append(tag)
    return tags


def tag_cost(tag: str) -> int:
    """One tag's cost toward the 500 limit: quotes count when it has a space."""
    return len(tag) + (2 if " " in tag else 0)


def tags_total(tags: Sequence[str]) -> int:
    """Total toward the 500 limit: each tag's cost plus the commas between."""
    if not tags:
        return 0
    return sum(tag_cost(t) for t in tags) + len(tags) - 1


def find_hashtags(text: str) -> list[str]:
    """Hashtags in ``text`` as YouTube links them (without the ``#``).

    A hashtag is ``#`` followed by letters, digits, or underscores and must
    contain at least one letter, so ``#1`` (as in "#1 GUNNER") is not one.
    """
    found = []
    for match in _HASHTAG_RE.finditer(text or ""):
        tag = match.group(1)
        if any(ch.isalpha() for ch in tag):
            found.append(tag)
    return found


def parse_clock(value: str) -> Optional[int]:
    """Seconds from ``m:ss``, ``mm:ss``, or ``h:mm:ss``; None if malformed."""
    match = _CLOCK_RE.match((value or "").strip())
    if not match:
        return None
    hours = int(match.group(1) or 0)
    minutes, seconds = int(match.group(2)), int(match.group(3))
    if seconds >= 60 or (match.group(1) is not None and minutes >= 60):
        return None
    return hours * 3600 + minutes * 60 + seconds


def parse_duration(value: Union[str, int, float, None]) -> Optional[int]:
    """Seconds from a duration: plain seconds, a clock (``12:34``,
    ``1:02:03``), or ISO 8601 (``PT12M34S``, what the Data API returns)."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return int(value) if value >= 0 else None
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    clock = parse_clock(text)
    if clock is not None:
        return clock
    iso = _ISO_DURATION_RE.match(text)
    if iso and any(iso.groups()):
        days, hours, minutes, seconds = (int(g or 0) for g in iso.groups())
        return days * 86400 + hours * 3600 + minutes * 60 + seconds
    return None


def format_clock(seconds: int) -> str:
    """``m:ss`` or ``h:mm:ss`` (the form YouTube shows)."""
    hours, rest = divmod(max(int(seconds), 0), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def parse_chapters(description: str) -> list[Chapter]:
    """Lines of ``description`` that start with a timestamp, in order."""
    chapters = []
    for number, line in enumerate((description or "").splitlines(), start=1):
        match = _CHAPTER_LINE_RE.match(line)
        if not match:
            continue
        seconds = parse_clock(match.group(1))
        if seconds is None:
            continue
        chapters.append(Chapter(seconds=seconds, label=match.group(2).strip(), line=number))
    return chapters


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[:limit]
    space = head.rfind(" ")
    if space >= limit * 0.6:
        head = head[:space]
    return head.rstrip() + "..."


def _norm(text: str) -> str:
    return " ".join((text or "").casefold().split())


def _emoji_count(text: str) -> int:
    return sum(1 for ch in text if unicodedata.category(ch) == "So")


def _has_astral(text: str) -> bool:
    return any(ord(ch) > 0xFFFF for ch in text)


def _describe_placement(k: KeywordPlacement) -> str:
    if k.title_position is None:
        title = "title: missing"
    elif k.title_position + len(k.keyword) <= TITLE_SAFE_PREVIEW_CHARS:
        title = f"title: at character {k.title_position + 1} (inside the first ~{TITLE_SAFE_PREVIEW_CHARS})"
    else:
        title = (
            f"title: at character {k.title_position + 1} (past the first ~{TITLE_SAFE_PREVIEW_CHARS}, "
            "may be cut off on mobile)"
        )
    if k.in_description_opening:
        description = f"description: in the opening ~{DESCRIPTION_FOLD_CHARS} characters"
    elif k.in_description:
        description = "description: present, but not in the opening lines"
    else:
        description = "description: missing"
    tags = {"exact": "tags: an exact tag", "partial": "tags: inside a longer tag", "none": "tags: missing"}[k.tag_match]
    return f'"{k.keyword}": {title} | {description} | {tags}'


# =============================================================================
# The checker
# =============================================================================


def check_metadata(
    title: str,
    description: str = "",
    tags: Union[str, Sequence[str], None] = None,
    *,
    duration_seconds: Optional[int] = None,
    focus_keywords: Union[str, Sequence[str], None] = None,
    is_short: bool = False,
) -> MetadataReport:
    """Check one video's metadata against YouTube's rules.

    ``tags`` takes a comma/newline-separated string or a list;
    ``focus_keywords`` the same. ``duration_seconds`` (optional) lets the
    chapter check verify the last chapter. ``is_short`` adjusts the notes
    for a Short (chapters and title tests do not apply).
    """
    title = title or ""
    description = description or ""
    tag_list = parse_tags(tags)
    report = MetadataReport(title=title, description=description, tags=tag_list, is_short=is_short)
    _check_title(report)
    _check_description(report)
    _check_tags(report)
    _check_hashtags(report)
    _check_chapters(report, duration_seconds)
    keywords = parse_tags(focus_keywords)
    report.keywords = [_placement(report, keyword) for keyword in keywords]
    for placement in report.keywords:
        if placement.title_position is None:
            report.add("warning", "title", f'focus keyword "{placement.keyword}" is not in the title.')
        elif placement.title_position + len(placement.keyword) > TITLE_SAFE_PREVIEW_CHARS:
            report.add(
                "note",
                "title",
                f'focus keyword "{placement.keyword}" ends past the first ~{TITLE_SAFE_PREVIEW_CHARS} '
                "characters: YouTube advises putting the important words first.",
            )
        if description.strip() and not placement.in_description_opening:
            report.add(
                "note",
                "description",
                f'focus keyword "{placement.keyword}" is not in the opening lines of the description.',
            )
    return report


def _check_title(report: MetadataReport) -> None:
    title = report.title
    if not title.strip():
        report.add("reject", "title", "the title is empty.")
        return
    if len(title) > TITLE_MAX_CHARS:
        report.add(
            "reject",
            "title",
            f"{len(title)} characters; the limit is {TITLE_MAX_CHARS} (cut {len(title) - TITLE_MAX_CHARS}).",
        )
    elif len(title) >= _EMOJI_RISK_FROM_CHARS and _has_astral(title):
        report.add(
            "warning",
            "title",
            f"{len(title)} characters with emoji: YouTube may count an emoji as two characters "
            f"and refuse a title this close to {TITLE_MAX_CHARS}.",
        )
    if "<" in title or ">" in title:
        report.add("reject", "title", "contains < or >, which YouTube does not allow.")
    if title != title.strip():
        report.add("note", "title", "has leading or trailing spaces.")
    words = [w for w in re.findall(r"[^\W\d_]+", title) if len(w) >= 2]
    caps = [w for w in words if w.isupper()]
    if len(caps) >= 4 and len(caps) / max(len(words), 1) > 0.75:
        report.add(
            "warning",
            "title",
            f"{len(caps)} of {len(words)} words are ALL CAPS: YouTube lists 'loud' titles as a turn-off. "
            "Cap one or two hook words instead.",
        )
    if re.search(r"[!?]{3,}", title):
        report.add("warning", "title", "a run of !!! or ??? reads as a 'loud' title to YouTube and viewers.")
    emoji = _emoji_count(title)
    if emoji > 2:
        report.add("warning", "title", f"{emoji} emoji: YouTube advises limiting emoji in titles.")
    if len(title) > TITLE_SAFE_PREVIEW_CHARS:
        report.add(
            "note",
            "title",
            f"{len(title)} characters: likely cut off after about {TITLE_SAFE_PREVIEW_CHARS} on mobile and "
            "in suggestions (estimate), so the hook should come first.",
        )


def _check_description(report: MetadataReport) -> None:
    description = report.description
    if not description.strip():
        report.add(
            "note",
            "description",
            "empty: the opening lines are what viewers and search see first, so describe the video there.",
        )
        return
    size = len(description.encode("utf-8"))
    if size > DESCRIPTION_MAX_BYTES:
        report.add(
            "reject",
            "description",
            f"{size} bytes of UTF-8; YouTube's limit is {DESCRIPTION_MAX_BYTES} bytes "
            f"({len(description)} characters: emoji and accented letters take several bytes each).",
        )
    elif len(description) > DESCRIPTION_MAX_CHARS:
        report.add(
            "reject",
            "description",
            f"{len(description)} characters; the limit is {DESCRIPTION_MAX_CHARS}.",
        )
    if "<" in description or ">" in description:
        report.add("reject", "description", "contains < or >, which YouTube does not allow.")
    for number, line in enumerate(description.splitlines(), start=1):
        items = [item.strip() for item in line.split(",") if item.strip()]
        if len(items) >= 8 and all(len(item.split()) <= 4 for item in items) and not re.search(r"[.!?]\s", line):
            report.add(
                "warning",
                "description",
                f"line {number} is a list of {len(items)} comma-separated keywords: YouTube's spam policy "
                "prohibits excessive tags in the description. Put keywords in sentences instead.",
            )
            break


def _check_tags(report: MetadataReport) -> None:
    tags = report.tags
    if not tags:
        report.add(
            "note",
            "tags",
            "none: tags play a minimal role in discovery, but a few spelling variants of the main "
            "keyword (e.g. both spellings of a game name) are their one documented use.",
        )
        return
    total = tags_total(tags)
    if total > TAGS_MAX_TOTAL:
        report.add(
            "reject",
            "tags",
            f"{total} by YouTube's count; the limit is {TAGS_MAX_TOTAL} (multi-word tags cost 2 extra "
            "for their quotes, plus 1 per comma). Drop the weakest tags.",
        )
    seen: dict[str, str] = {}
    duplicates = []
    for tag in tags:
        key = _norm(tag)
        if key in seen:
            duplicates.append(tag)
        else:
            seen[key] = tag
        if "<" in tag or ">" in tag:
            report.add("reject", "tags", f'"{tag}" contains < or >.')
        if len(tag) > TAG_SOFT_MAX_CHARS:
            report.add(
                "warning",
                "tags",
                f'"{tag}" is {len(tag)} characters; tags over {TAG_SOFT_MAX_CHARS} are commonly advised '
                "against (not a YouTube limit).",
            )
    if duplicates:
        report.add("warning", "tags", "duplicates (ignoring case): " + ", ".join(f'"{d}"' for d in duplicates) + ".")


def _check_hashtags(report: MetadataReport) -> None:
    report.hashtags_title = find_hashtags(report.title)
    report.hashtags_description = find_hashtags(report.description)
    total = len(report.hashtags_title) + len(report.hashtags_description)
    if total > HASHTAGS_IGNORED_ABOVE:
        report.add(
            "broken",
            "hashtags",
            f"{total} hashtags: with more than {HASHTAGS_IGNORED_ABOVE}, YouTube ignores every hashtag "
            "on the video (and over-tagging can get it removed from search).",
        )
    elif total > HASHTAGS_SPAM_WARN_ABOVE:
        report.add(
            "warning",
            "hashtags",
            f"{total} hashtags: YouTube says the more you add, the less relevant they become, and "
            "over-tagging can remove a video from search.",
        )
    elif total > HASHTAGS_SHOWN_BY_TITLE:
        report.add(
            "note",
            "hashtags",
            f"{total} hashtags: YouTube shows at most {HASHTAGS_SHOWN_BY_TITLE} by the title (the ones it "
            "rates most engaging).",
        )
    seen: set[str] = set()
    for tag in report.hashtags_title + report.hashtags_description:
        key = tag.casefold()
        if key in seen:
            report.add("note", "hashtags", f"#{tag} appears more than once.")
        seen.add(key)


def _check_chapters(report: MetadataReport, duration_seconds: Optional[int]) -> None:
    chapters = parse_chapters(report.description)
    report.chapters = chapters
    if not chapters:
        return
    if report.is_short:
        report.add("note", "chapters", "timestamps in a Short's description do not create chapters.")
        return
    problems = []
    if len(chapters) < CHAPTERS_MIN:
        problems.append(f"only {len(chapters)} timestamp line(s); chapters need at least {CHAPTERS_MIN}")
    if chapters[0].seconds != 0:
        problems.append(f"the first timestamp is {format_clock(chapters[0].seconds)}; it must be 0:00")
    for previous, current in zip(chapters, chapters[1:]):
        if current.seconds <= previous.seconds:
            problems.append(
                f"{format_clock(current.seconds)} (line {current.line}) is not after "
                f"{format_clock(previous.seconds)}; timestamps must ascend"
            )
        elif current.seconds - previous.seconds < CHAPTER_MIN_SECONDS:
            problems.append(
                f'the chapter at {format_clock(previous.seconds)} "{previous.label}" lasts '
                f"{current.seconds - previous.seconds}s; each must be at least {CHAPTER_MIN_SECONDS}s"
            )
    if duration_seconds is not None:
        last = chapters[-1]
        if last.seconds >= duration_seconds:
            problems.append(
                f"{format_clock(last.seconds)} is at or past the end of the video ({format_clock(duration_seconds)})"
            )
        elif duration_seconds - last.seconds < CHAPTER_MIN_SECONDS:
            problems.append(
                f'the last chapter "{last.label}" lasts {duration_seconds - last.seconds}s; '
                f"each must be at least {CHAPTER_MIN_SECONDS}s"
            )
    for problem in problems:
        report.add("broken", "chapters", problem + " (YouTube will not show chapters).")
    for chapter in chapters:
        if not chapter.label:
            report.add("warning", "chapters", f"the timestamp on line {chapter.line} has no chapter title.")


def _placement(report: MetadataReport, keyword: str) -> KeywordPlacement:
    key = _norm(keyword)
    title_norm = report.title.casefold()
    position = title_norm.find(key) if key else -1
    if position < 0:
        # Fall back to a whitespace-insensitive match on the normalised title.
        normalised = _norm(report.title)
        index = normalised.find(key) if key else -1
        position = index if index >= 0 else -1
    description_norm = _norm(report.description)
    opening = _norm(report.description[: DESCRIPTION_FOLD_CHARS * 2])[:DESCRIPTION_FOLD_CHARS]
    tag_norms = [_norm(t) for t in report.tags]
    if key in tag_norms:
        tag_match = "exact"
    elif any(key in t for t in tag_norms):
        tag_match = "partial"
    else:
        tag_match = "none"
    return KeywordPlacement(
        keyword=keyword,
        title_position=position if position >= 0 else None,
        in_description_opening=bool(key) and key in opening,
        in_description=bool(key) and key in description_norm,
        tag_match=tag_match,
    )
