"""Shared TODO formatting constants for Nymeria.

This module provides a single source of truth for TODO status icons,
recurrence parsing, and sorting orders used across the codebase.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Union

from dateutil.relativedelta import relativedelta

from .time_utils import get_user_tz, parse_duration, utc_now
from .todo_manager import TodoItem, TodoStatus

logger = logging.getLogger(__name__)


# Status icons for display
STATUS_ICONS = {
    TodoStatus.PENDING: "[ ]",
    TodoStatus.IN_PROGRESS: "[>]",
    TodoStatus.DONE: "[x]",
}

# Status ordering for sorting (lower is higher priority)
STATUS_ORDER = {
    TodoStatus.IN_PROGRESS: 0,
    TodoStatus.PENDING: 1,
    TodoStatus.DONE: 2,
}

# Legacy preset names mapped to canonical duration strings. Stored TODO data
# and the agent tool vocabulary still use these; the parser resolves them
# before delegating to parse_duration so old JSON keeps working.
LEGACY_RECURRENCE_ALIASES = {
    "5min": "5m",
    "10min": "10m",
    "15min": "15m",
    "30min": "30m",
    "hourly": "1h",
    "daily": "1d",
    "weekly": "1w",
    "monthly": "1mo",
}

MIN_RECURRENCE_SECONDS = 60

RECURRENCE_FORMAT_HINT = (
    "Format: Nm, Nh, Nd, Nw, Nmo (or Ns for seconds, min 60s). "
    "Examples: 5m, 2h, 1d, 1w, 1mo. "
    "Legacy names also accepted: hourly, daily, weekly, monthly."
)

_MONTH_PATTERN = re.compile(r"^(\d+)mo$")

RecurrenceDelta = Union[timedelta, relativedelta]


def _canonicalize_recurrence(value: str) -> str:
    """Normalize a recurrence string (lowercase, trim, resolve legacy alias)."""
    cleaned = value.strip().lower()
    return LEGACY_RECURRENCE_ALIASES.get(cleaned, cleaned)


def _parse_month_interval(canonical: str) -> Optional[relativedelta]:
    """Return a calendar-aware monthly delta for "Nmo" inputs, else None."""
    match = _MONTH_PATTERN.match(canonical)
    if not match:
        return None
    months = int(match.group(1))
    if months <= 0:
        return None
    return relativedelta(months=months)


def parse_recurrence_interval(value: Optional[str]) -> Optional[RecurrenceDelta]:
    """Parse a recurrence string to a calendar- or duration-based delta.

    Accepts canonical durations ("5m", "2h", "1d", "1w", "30s"), calendar
    months ("1mo", "3mo"), and legacy preset names ("hourly", "daily",
    "weekly", "monthly", "5min" ... "30min"). Month intervals return a
    ``dateutil.relativedelta`` so calendar arithmetic stays correct across
    months of different lengths; everything else returns a ``timedelta``.
    Returns None when the input is empty or unparseable.
    """
    if not value:
        return None
    canonical = _canonicalize_recurrence(value)
    month_delta = _parse_month_interval(canonical)
    if month_delta is not None:
        return month_delta
    seconds = parse_duration(canonical)
    if seconds is None or seconds <= 0:
        return None
    return timedelta(seconds=seconds)


def validate_recurrence(value: str) -> str:
    """Validate and return the canonical duration string.

    Raises ValueError for invalid format or sub-minute intervals. Legacy
    preset names are resolved (e.g. "5min" becomes "5m", "monthly" becomes
    "1mo"); other inputs are returned in their normalized form (lowercased,
    trimmed) without unit conversion ("300s" stays "300s"). Callers should
    store the returned value verbatim.
    """
    if not value or not value.strip():
        raise ValueError(f"recurrence is empty. {RECURRENCE_FORMAT_HINT}")
    canonical = _canonicalize_recurrence(value)
    if _parse_month_interval(canonical) is not None:
        # Month intervals are always above the 60s floor.
        return canonical
    seconds = parse_duration(canonical)
    if seconds is None or seconds <= 0:
        raise ValueError(
            f"Invalid recurrence {value!r}. {RECURRENCE_FORMAT_HINT}"
        )
    if seconds < MIN_RECURRENCE_SECONDS:
        raise ValueError(
            f"recurrence {value!r} is below the {MIN_RECURRENCE_SECONDS}s minimum. "
            f"{RECURRENCE_FORMAT_HINT}"
        )
    return canonical


def format_recurrence_for_display(value: Optional[str]) -> str:
    """Return a human-friendly label for a recurrence string.

    Returns "Hourly" / "Daily" / "Weekly" / "Monthly" for the exact
    1h / 1d / 1w / 1mo slots and "Every Nm" / "Every Nmo" / etc. otherwise.
    Unparseable input falls back to the raw value so legacy data never
    renders as an empty string.
    """
    if not value:
        return ""
    canonical = _canonicalize_recurrence(value)
    if canonical == "1h":
        return "Hourly"
    if canonical == "1d":
        return "Daily"
    if canonical == "1w":
        return "Weekly"
    if canonical == "1mo":
        return "Monthly"
    if _parse_month_interval(canonical) is not None:
        return f"Every {canonical}"
    if parse_duration(canonical) is None:
        return value
    return f"Every {canonical}"


def _ensure_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _months_between(start: datetime, end: datetime) -> int:
    """Whole calendar months from ``start`` to ``end`` (ignoring day/time)."""
    return (end.year - start.year) * 12 + (end.month - start.month)


def _next_slot_from_origin(
    origin: datetime,
    delta: RecurrenceDelta,
    baseline: datetime,
) -> datetime | None:
    """First slot of the series ``origin + k * delta`` (k >= 0) after ``baseline``.

    This is the set-time rule every re-arm and done share (backlog #295): the
    series is defined by its stored origin, and the next wake is the first
    slot of that series strictly after now. ``k`` may be 0, so an origin that
    is still in the future (a series that has never fired, marked done early)
    is returned as is: the armed first slot is kept, never consumed (#396).

    Fixed intervals use integer arithmetic (no loop, however long the gap).
    Month intervals derive each slot from the origin rather than from the
    previous, possibly clamped, slot, which is what keeps a month-end origin
    from drifting: Jan 31 -> Feb 28 -> Mar 31 -> Apr 30, never Feb 28 -> Mar 28.
    """
    if baseline < origin:
        return origin
    if isinstance(delta, timedelta):
        if delta <= timedelta(0):
            return None
        k = (baseline - origin) // delta + 1
        return origin + delta * k
    interval = delta.years * 12 + delta.months
    if interval <= 0:
        return None
    # Start at the whole-month distance, rounded down to the cadence, then
    # step until the slot is strictly after the baseline. The previous
    # cadence slot lands in an earlier calendar month, so it cannot also be
    # after the baseline: the first candidate found is the smallest.
    k = _months_between(origin, baseline)
    k -= k % interval
    candidate = origin + relativedelta(months=k)
    while candidate <= baseline:
        k += interval
        candidate = origin + relativedelta(months=k)
    return candidate


def calculate_next_recurrence_time(
    recurrence: str,
    anchor_time: datetime,
    *,
    now: datetime | None = None,
    origin: datetime | None = None,
) -> datetime | None:
    """Return the first slot of a recurring series strictly after ``now``.

    The series is ``origin + k * interval`` (k >= 0, backlog #295): ``origin``
    is the stored set time (``TodoItem.recurrence_anchor``) and, when a row
    has none yet (written before every series stored one), ``anchor_time``
    stands in for it, the lazy adoption every reschedule path makes from the
    slot it is completing or re-arming. Month intervals (``Nmo``) derive each
    slot from the origin with calendar arithmetic, so a series anchored on
    the 31st clamps to the last day of shorter months (Feb 28/29) the way
    Google Calendar handles "monthly on the 31st" and never drifts downward.
    A set time still ahead is returned as is (#396). Missed intervals are
    skipped in one step; the cadence is preserved. ``None`` for an
    unparseable recurrence.
    """
    delta = parse_recurrence_interval(recurrence)
    if delta is None:
        return None
    baseline = _ensure_aware_utc(now) if now is not None else utc_now()
    series_origin = _ensure_aware_utc(origin if origin is not None else anchor_time)
    return _next_slot_from_origin(series_origin, delta, baseline)


def count_skipped_occurrences(
    recurrence: str,
    fired_slot: datetime,
    next_slot: datetime,
    *,
    origin: datetime | None = None,
) -> int:
    """Count the cadence slots strictly between ``fired_slot`` and ``next_slot``.

    The set-time re-arm (``calculate_next_recurrence_time`` with an origin,
    shared by the ticker and every done path) lands on the first series slot
    after now, jumping over every slot that has already passed when a late
    occurrence re-arms (downtime catch-up, a run longer than its interval, a
    late release), and nothing dispatched those slots. This recounts them so
    the ticker can report the skip (#262) instead of swallowing it.

    Mirrors the slot arithmetic of the re-arm it audits. With ``origin`` (the
    series' stored ``recurrence_anchor``) the slots are ``origin + k *
    interval`` for every interval, so a fire on an off-cadence snooze wake
    counts the real series slots it passed and a slot the user deliberately
    deferred past (before the fired wake) is intent, not a skip. Without an
    origin (a legacy row before its lazy adoption) slots step from the fired
    slot, the same adoption ``compute_recurrence_reschedule`` makes.
    ``next_slot`` need not lie on the cadence (the ticker caps it at whatever
    slot is actually armed): a slot equal to it is not counted, one before it
    is. Returns 0 for an unparseable recurrence or a ``next_slot`` not after
    ``fired_slot``.
    """
    delta = parse_recurrence_interval(recurrence)
    if delta is None:
        return 0
    fired = _ensure_aware_utc(fired_slot)
    upcoming = _ensure_aware_utc(next_slot)
    if upcoming <= fired:
        return 0
    series_origin = _ensure_aware_utc(origin) if origin is not None else fired
    if isinstance(delta, timedelta):
        step_us = delta // timedelta(microseconds=1)
        if step_us <= 0:
            return 0
        # Slot indices k with origin + k*step strictly inside (fired, upcoming):
        # the first index past ``fired`` up to (excluding) the first index at
        # or past ``upcoming``. Integer microseconds keep both ends exact for
        # on-cadence and off-cadence bounds alike.
        fired_us = (fired - series_origin) // timedelta(microseconds=1)
        upcoming_us = (upcoming - series_origin) // timedelta(microseconds=1)
        k_start = fired_us // step_us + 1 if fired_us >= 0 else 0
        k_end = -(-upcoming_us // step_us) if upcoming_us > 0 else 0
        return max(0, k_end - k_start)
    interval = delta.years * 12 + delta.months
    if interval <= 0:
        return 0
    k = max(0, _months_between(series_origin, fired))
    k -= k % interval
    while series_origin + relativedelta(months=k) <= fired:
        k += interval
    skipped = 0
    # Bounded by the months between two slots of one re-arm: a few dozen
    # iterations for realistic downtime.
    while series_origin + relativedelta(months=k) < upcoming:
        skipped += 1
        k += interval
    return skipped


def resolve_done_recurrence_anchor(item: Optional[TodoItem]) -> datetime:
    """Return the occurrence a "done" should treat as the series' origin when
    the item has not stored one yet.

    Since the set-time model (backlog #295) every recurring TODO written with
    ``scheduled_for`` and ``recurrence`` together carries its origin in
    ``recurrence_anchor``, and ``compute_recurrence_reschedule`` derives the
    next slot from that origin alone: this anchor is then not consulted. It
    still matters for LEGACY rows (recurrence set, origin None), which adopt
    it as their origin on their first done, the same lazy adoption the
    ticker's re-arm makes from its fired slot. Order: ``last_execution``
    (the slot the ticker last STARTED, stamped at fire start), then
    ``scheduled_for``, then now.

    ``last_execution`` comes first because the schedule row and
    ``scheduled_for`` have TWO writers for one occurrence (the ticker's
    re-arm and the agent's done), and the armed row may already sit one
    interval ahead of the slot being completed: adopting it as the origin
    would shift a legacy series by an interval. Anchoring on the current row
    instead consumed day N+1 without dispatching it; five medication
    reminders were silently skipped in production before 2026-08-26, and a
    mid-run done anchored on the PREVIOUS slot double-fired every day before
    2026-10-07 (``shipped/06``). With a stored origin neither can happen:
    the slot is a function of the origin and now.

    Callers resolve the anchor from the item as it stood BEFORE their own
    writes: a done call that also carries ``scheduled_for`` would otherwise
    adopt the time it had just written.
    """
    if item is not None:
        if item.last_execution is not None:
            return _ensure_aware_utc(item.last_execution)
        if item.scheduled_for is not None:
            return _ensure_aware_utc(item.scheduled_for)
    return utc_now()


def compute_recurrence_reschedule(
    recurrence: str,
    anchor: datetime,
    existing_origin: datetime | None,
    *,
    now: datetime | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Resolve a recurring TODO's next slot plus the origin to persist.

    Single source of truth for the set-time rule shared by every reschedule
    path (ticker re-arm + recurring retry give-up, the ``nym_todo`` done, the
    REST complete / PATCH-to-done endpoints, the in-process command backend)
    so they cannot drift apart: the next wake is the first slot of the series
    ``origin + k * interval`` strictly after ``now`` (backlog #295).

    ``existing_origin`` is the stored ``TodoItem.recurrence_anchor``. When it
    is None (a legacy row written before every series stored its set time)
    the ``anchor`` the caller passes (the fired slot, or the done anchor from
    ``resolve_done_recurrence_anchor``) is adopted as the origin, once.

    Returns ``(next_time, origin_to_persist)``: ``next_time`` is None when the
    recurrence is unparseable (then nothing is persisted either);
    ``origin_to_persist`` is the value the caller should write to
    ``TodoItem.recurrence_anchor``, set only on that first lazy adoption and
    None otherwise so a stored origin is never overwritten by a re-arm.
    """
    origin = existing_origin if existing_origin is not None else anchor
    next_time = calculate_next_recurrence_time(
        recurrence, anchor, now=now, origin=origin
    )
    if next_time is None:
        return None, None
    origin_to_persist = origin if existing_origin is None else None
    return next_time, origin_to_persist


def advance_recurring_done(
    todo_list,
    item: TodoItem,
    *,
    anchor: datetime,
    now: datetime | None = None,
) -> datetime | None:
    """Re-arm a recurring TODO that was just marked done.

    The ONE done-advance shared by ``nym_todo``, the REST PATCH-to-done and
    complete routes, and the in-process command backend (which carried three
    copies before #295). Lands the item, PENDING, on the first set-time slot
    after now (``compute_recurrence_reschedule``), persisting the origin a
    legacy row adopts on the way. Returns the new wake, or None when the item
    has no recurrence, is auto-paused (#154: "done" must not silently resume
    a paused schedule; the reschedule would write ``scheduled_for`` and
    ``update_item``'s resume-clear would erase the pause marker and the
    failure streak, so the TODO completes as done with the pause intact and
    resume stays an explicit reschedule), or has no further slot.

    ``anchor`` is the caller's pre-write ``resolve_done_recurrence_anchor``;
    it is only consulted when the item has no stored origin. The done does
    NOT write ``last_execution``: that is the ticker's fire-start stamp of
    the slot it last started, and an early done would otherwise mark a
    future slot as started. The schedule-db sync stays caller-side (the
    callers branch differently around it).
    """
    if not item.recurrence:
        return None
    if item.schedule_paused_at is not None:
        return None
    next_time, origin_to_persist = compute_recurrence_reschedule(
        item.recurrence, anchor, item.recurrence_anchor, now=now
    )
    if next_time is None:
        return None
    # A lone scheduled_for is a snooze write in update_item and leaves the
    # origin alone, which is exactly right here: the series is unchanged.
    todo_list.update_item(
        item.id, scheduled_for=next_time, status=TodoStatus.PENDING
    )
    refreshed = todo_list.get_item(item.id) or item
    if origin_to_persist is not None:
        refreshed.recurrence_anchor = origin_to_persist
    logger.info(f"Auto-rescheduled recurring TODO {item.id} for {next_time}")
    return next_time


def describe_series(recurrence: Optional[str], origin: Optional[datetime]) -> str:
    """One phrase naming a series' cadence and set time, in the user's zone.

    ``"every 1d at 09:00 AEDT"``, ``"every 1w on Monday at 09:00 AEDT"``,
    ``"every 1mo on day 31 at 11:00 AEDT"`` (clamped in short months), or for
    sub-day intervals ``"every 30m from 2026-10-16 12:28 AEDT"``. Without an
    origin (a legacy row before its lazy adoption) just ``"every 1d"``. The
    local clock time is the user's today; a fixed interval is UTC arithmetic,
    so it moves by an hour across a DST change (backlog #487).
    """
    canonical = _canonicalize_recurrence(recurrence) if recurrence else ""
    if not canonical:
        return ""
    if origin is None:
        return f"every {canonical}"
    local = _ensure_aware_utc(origin).astimezone(get_user_tz())
    clock = local.strftime("%H:%M %Z")
    delta = parse_recurrence_interval(canonical)
    if isinstance(delta, relativedelta):
        return f"every {canonical} on day {local.day} at {clock}"
    if isinstance(delta, timedelta) and delta.total_seconds() % 86400 == 0:
        if delta.total_seconds() % (7 * 86400) == 0:
            return f"every {canonical} on {local.strftime('%A')} at {clock}"
        return f"every {canonical} at {clock}"
    return f"every {canonical} from {local.strftime('%Y-%m-%d %H:%M %Z')}"
