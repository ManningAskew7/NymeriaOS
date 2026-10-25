"""Tests for arbitrary-interval TODO recurrence parsing and validation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from dateutil.relativedelta import relativedelta

from nymeria.core.todo_constants import (
    MIN_RECURRENCE_SECONDS,
    advance_recurring_done,
    calculate_next_recurrence_time,
    compute_recurrence_reschedule,
    describe_series,
    format_recurrence_for_display,
    parse_recurrence_interval,
    resolve_done_recurrence_anchor,
    validate_recurrence,
)
from nymeria.core.todo_manager import TodoList, TodoStatus


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("5m", timedelta(minutes=5)),
        ("2h", timedelta(hours=2)),
        ("3d", timedelta(days=3)),
        ("1w", timedelta(weeks=1)),
        ("90s", timedelta(seconds=90)),
    ],
)
def test_parse_recurrence_canonical_durations(raw: str, expected: timedelta):
    assert parse_recurrence_interval(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("hourly", timedelta(hours=1)),
        ("daily", timedelta(days=1)),
        ("weekly", timedelta(weeks=1)),
        ("5min", timedelta(minutes=5)),
        ("10min", timedelta(minutes=10)),
        ("15min", timedelta(minutes=15)),
        ("30min", timedelta(minutes=30)),
    ],
)
def test_parse_recurrence_legacy_aliases(raw: str, expected: timedelta):
    assert parse_recurrence_interval(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected_months"),
    [
        ("1mo", 1),
        ("2mo", 2),
        ("12mo", 12),
        ("monthly", 1),
    ],
)
def test_parse_recurrence_months_returns_relativedelta(raw: str, expected_months: int):
    delta = parse_recurrence_interval(raw)
    assert isinstance(delta, relativedelta)
    assert delta == relativedelta(months=expected_months)


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("hourly", "1h"),
        ("daily", "1d"),
        ("weekly", "1w"),
        ("monthly", "1mo"),
        ("5min", "5m"),
        ("30min", "30m"),
        ("2H", "2h"),
        ("  45m  ", "45m"),
        ("1mo", "1mo"),
        ("3mo", "3mo"),
        ("  2MO ", "2mo"),
    ],
)
def test_validate_recurrence_returns_canonical_form(raw: str, canonical: str):
    assert validate_recurrence(raw) == canonical


@pytest.mark.parametrize(
    "raw",
    ["30s", "0m", "59s"],
)
def test_validate_recurrence_rejects_below_minimum(raw: str):
    with pytest.raises(ValueError, match=str(MIN_RECURRENCE_SECONDS)):
        validate_recurrence(raw)


@pytest.mark.parametrize(
    "raw",
    ["five minutes", "", " ", "5x", "1month", "h", "abc", "0mo", "mo", "1.5mo"],
)
def test_validate_recurrence_rejects_garbage(raw: str):
    with pytest.raises(ValueError):
        validate_recurrence(raw)


def test_validate_recurrence_rejects_none_via_empty_guard():
    # validate_recurrence is documented for non-None input but should fail
    # cleanly if a caller forwards a falsy value.
    with pytest.raises(ValueError):
        validate_recurrence("")  # explicit empty
    assert parse_recurrence_interval(None) is None


@pytest.mark.parametrize(
    ("raw", "label"),
    [
        ("1h", "Hourly"),
        ("hourly", "Hourly"),
        ("1d", "Daily"),
        ("daily", "Daily"),
        ("1w", "Weekly"),
        ("weekly", "Weekly"),
        ("1mo", "Monthly"),
        ("monthly", "Monthly"),
        ("45m", "Every 45m"),
        ("2h", "Every 2h"),
        ("30d", "Every 30d"),
        ("3mo", "Every 3mo"),
    ],
)
def test_format_recurrence_for_display(raw: str, label: str):
    assert format_recurrence_for_display(raw) == label


def test_format_recurrence_for_display_unparseable_falls_back_to_raw():
    assert format_recurrence_for_display("garbage") == "garbage"
    assert format_recurrence_for_display(None) == ""


# --- calculate_next_recurrence_time: month-aware behaviour ---


def _utc(*args, **kwargs) -> datetime:
    return datetime(*args, **kwargs, tzinfo=timezone.utc)


def test_monthly_advances_one_calendar_month_not_thirty_days():
    anchor = _utc(2026, 1, 15, 11, 0)
    # baseline just after the anchor so we get the next slot, not a skip
    now = _utc(2026, 1, 15, 11, 0, 1)
    next_time = calculate_next_recurrence_time("1mo", anchor, now=now)
    assert next_time == _utc(2026, 2, 15, 11, 0)


def test_monthly_legacy_alias_uses_calendar_month():
    anchor = _utc(2026, 1, 15, 11, 0)
    now = _utc(2026, 1, 15, 11, 0, 1)
    next_time = calculate_next_recurrence_time("monthly", anchor, now=now)
    # Was: 2026-02-14 11:00 (30d drift). Now: 2026-02-15 11:00.
    assert next_time == _utc(2026, 2, 15, 11, 0)


def test_monthly_jan31_clamps_to_feb28_non_leap():
    anchor = _utc(2026, 1, 31, 11, 0)
    now = _utc(2026, 1, 31, 11, 0, 1)
    next_time = calculate_next_recurrence_time("1mo", anchor, now=now)
    assert next_time == _utc(2026, 2, 28, 11, 0)


def test_monthly_jan31_clamps_to_feb29_in_leap_year():
    anchor = _utc(2028, 1, 31, 11, 0)
    now = _utc(2028, 1, 31, 11, 0, 1)
    next_time = calculate_next_recurrence_time("1mo", anchor, now=now)
    assert next_time == _utc(2028, 2, 29, 11, 0)


def test_monthly_skips_missed_intervals_on_long_downtime():
    # Anchor in January, but the system was down through April: should land
    # on the next future slot (May 15), not on each missed month.
    anchor = _utc(2026, 1, 15, 11, 0)
    now = _utc(2026, 4, 20, 9, 0)
    next_time = calculate_next_recurrence_time("1mo", anchor, now=now)
    assert next_time == _utc(2026, 5, 15, 11, 0)


def test_three_month_interval_uses_calendar_arithmetic():
    anchor = _utc(2026, 1, 15, 11, 0)
    now = _utc(2026, 1, 15, 11, 0, 1)
    next_time = calculate_next_recurrence_time("3mo", anchor, now=now)
    assert next_time == _utc(2026, 4, 15, 11, 0)


def test_daily_skip_forward_uses_seconds_path_unchanged():
    # Regression guard: daily/weekly/etc. should keep using the timedelta
    # skip-forward path, not the relativedelta loop.
    anchor = _utc(2026, 1, 15, 11, 0)
    now = _utc(2026, 1, 20, 11, 0, 30)  # 5 days + 30s late
    next_time = calculate_next_recurrence_time("1d", anchor, now=now)
    assert next_time == _utc(2026, 1, 21, 11, 0)


# --- calculate_next_recurrence_time: stable-origin month-end anchoring ---


def test_monthly_origin_prevents_month_end_drift():
    # The drift regression: deriving each slot from the previous *clamped* slot
    # sends Jan 31 -> Feb 28 -> Mar 28 -> ... . With a stable origin the series
    # recovers the 31st in longer months.
    origin = _utc(2026, 1, 31, 11, 0)
    slot = calculate_next_recurrence_time(
        "1mo", origin, now=_utc(2026, 1, 31, 11, 0, 1), origin=origin
    )
    assert slot == _utc(2026, 2, 28, 11, 0)
    slot = calculate_next_recurrence_time(
        "1mo", slot, now=_utc(2026, 2, 28, 11, 0, 1), origin=origin
    )
    assert slot == _utc(2026, 3, 31, 11, 0)  # NOT Mar 28
    slot = calculate_next_recurrence_time(
        "1mo", slot, now=_utc(2026, 3, 31, 11, 0, 1), origin=origin
    )
    assert slot == _utc(2026, 4, 30, 11, 0)
    slot = calculate_next_recurrence_time(
        "1mo", slot, now=_utc(2026, 4, 30, 11, 0, 1), origin=origin
    )
    assert slot == _utc(2026, 5, 31, 11, 0)  # recovers the 31st


def test_monthly_origin_skips_missed_intervals_to_future_month_end():
    origin = _utc(2026, 1, 31, 11, 0)
    # Current slot is the clamped Feb 28; the box was down until Apr 20. The
    # origin series is Jan31, Feb28, Mar31, Apr30, ...; the first slot after
    # Apr 20 is Apr 30 (clamped from the Jan-31 origin, drift-free), not Mar 31.
    slot = calculate_next_recurrence_time(
        "1mo", _utc(2026, 2, 28, 11, 0), now=_utc(2026, 4, 20, 9, 0), origin=origin
    )
    assert slot == _utc(2026, 4, 30, 11, 0)


def test_three_month_origin_series_clamps_without_drift():
    origin = _utc(2026, 1, 31, 11, 0)
    slot = calculate_next_recurrence_time(
        "3mo", origin, now=_utc(2026, 1, 31, 11, 0, 1), origin=origin
    )
    assert slot == _utc(2026, 4, 30, 11, 0)
    slot = calculate_next_recurrence_time(
        "3mo", slot, now=_utc(2026, 4, 30, 11, 0, 1), origin=origin
    )
    assert slot == _utc(2026, 7, 31, 11, 0)  # NOT Jul 30


def test_origin_governs_fixed_duration_intervals():
    # #295: with a stored set time EVERY interval derives its slots from the
    # origin. The anchor (here an off-cadence snooze wake that just fired) is
    # not consulted: the series returns to its 11:00 set time.
    origin = _utc(2026, 1, 1, 11, 0)
    snooze_wake = _utc(2026, 1, 15, 10, 22)
    slot = calculate_next_recurrence_time(
        "1d", snooze_wake, now=_utc(2026, 1, 15, 10, 23), origin=origin
    )
    assert slot == _utc(2026, 1, 15, 11, 0)
    # Fired on cadence: one interval on.
    slot = calculate_next_recurrence_time(
        "1d", _utc(2026, 1, 15, 11, 0), now=_utc(2026, 1, 15, 11, 0, 30), origin=origin
    )
    assert slot == _utc(2026, 1, 16, 11, 0)
    # A long gap lands the first origin slot after now in one step.
    slot = calculate_next_recurrence_time(
        "1h", _utc(2026, 1, 1, 11, 0), now=_utc(2027, 3, 4, 5, 6), origin=origin
    )
    assert slot == _utc(2027, 3, 4, 6, 0)


def test_future_origin_is_returned_as_is():
    # #396: a series that has never fired, marked done early, keeps its armed
    # first slot (k = 0), for fixed and calendar intervals alike.
    origin = _utc(2026, 2, 1, 9, 0)
    now = _utc(2026, 1, 15, 12, 0)
    assert calculate_next_recurrence_time("1d", origin, now=now, origin=origin) == origin
    assert calculate_next_recurrence_time("1mo", origin, now=now, origin=origin) == origin
    # Without a stored origin the anchor IS the origin (lazy adoption), so a
    # future anchor is kept too.
    assert calculate_next_recurrence_time("1d", origin, now=now) == origin


def test_origin_none_preserves_anchor_relative_behavior():
    # Back-compat guard: without an origin, monthly stays anchor-relative (the
    # pre-fix behavior), so legacy callers are unaffected.
    anchor = _utc(2026, 2, 28, 11, 0)
    slot = calculate_next_recurrence_time("1mo", anchor, now=_utc(2026, 2, 28, 11, 0, 1))
    assert slot == _utc(2026, 3, 28, 11, 0)


# --- compute_recurrence_reschedule: the shared reschedule contract ---


def test_compute_recurrence_reschedule_adopts_then_pins_month_origin():
    origin_slot = _utc(2026, 1, 31, 11, 0)
    # First reschedule: no stored origin -> adopt the current slot and tell the
    # caller to persist it.
    nxt, persist = compute_recurrence_reschedule(
        "1mo", origin_slot, None, now=_utc(2026, 1, 31, 11, 0, 1)
    )
    assert nxt == _utc(2026, 2, 28, 11, 0)
    assert persist == origin_slot
    # Second: a stored origin is present -> derive from it (drift-free) and do
    # NOT ask to overwrite it.
    nxt2, persist2 = compute_recurrence_reschedule(
        "1mo", nxt, origin_slot, now=_utc(2026, 2, 28, 11, 0, 1)
    )
    assert nxt2 == _utc(2026, 3, 31, 11, 0)
    assert persist2 is None


def test_compute_recurrence_reschedule_adopts_then_pins_fixed_duration_origin():
    # #295: a legacy daily row (no stored set time) adopts the fired slot once...
    fired = _utc(2026, 1, 15, 11, 0)
    nxt, persist = compute_recurrence_reschedule(
        "1d", fired, None, now=_utc(2026, 1, 15, 11, 0, 30)
    )
    assert nxt == _utc(2026, 1, 16, 11, 0)
    assert persist == fired
    # ...and from then on the slot derives from the stored origin whatever
    # off-cadence wake (a snooze) actually fired, with nothing to persist.
    nxt2, persist2 = compute_recurrence_reschedule(
        "1d", _utc(2026, 1, 16, 13, 38), fired, now=_utc(2026, 1, 16, 13, 40)
    )
    assert nxt2 == _utc(2026, 1, 17, 11, 0)
    assert persist2 is None


def test_compute_recurrence_reschedule_returns_none_for_unparseable():
    nxt, persist = compute_recurrence_reschedule(
        "garbage", _utc(2026, 1, 15, 11, 0), None
    )
    assert nxt is None
    assert persist is None


# --- TodoList: the set-time rules (#295, #396, #399) ---


def _series(scheduled_for: datetime, recurrence: str = "1d"):
    todo_list = TodoList(user_id="owner")
    item = todo_list.add_item("ping", scheduled_for=scheduled_for, recurrence=recurrence)
    assert item is not None
    return todo_list, item


def test_add_item_with_recurrence_stores_the_set_time():
    todo_list, item = _series(_utc(2026, 3, 1, 9, 0))
    assert item.recurrence_anchor == _utc(2026, 3, 1, 9, 0)
    one_shot = todo_list.add_item("once", scheduled_for=_utc(2026, 3, 1, 9, 0))
    assert one_shot is not None and one_shot.recurrence_anchor is None
    unscheduled = todo_list.add_item("never", recurrence="1d")
    assert unscheduled is not None and unscheduled.recurrence_anchor is None


def test_scheduled_for_alone_is_a_snooze_that_keeps_the_set_time():
    # #399: a lone scheduled_for is a one-off deferral; the series stays.
    todo_list, item = _series(_utc(2026, 3, 1, 9, 0))
    assert todo_list.update_item(item.id, scheduled_for=_utc(2026, 3, 1, 13, 38))
    assert item.scheduled_for == _utc(2026, 3, 1, 13, 38)
    assert item.recurrence_anchor == _utc(2026, 3, 1, 9, 0)


def test_scheduled_for_with_recurrence_moves_the_set_time():
    # #399: an explicit move WITH the recurrence re-anchors the series.
    todo_list, item = _series(_utc(2026, 3, 1, 9, 0))
    assert todo_list.update_item(
        item.id, scheduled_for=_utc(2026, 3, 2, 14, 0), recurrence="1d"
    )
    assert item.recurrence_anchor == _utc(2026, 3, 2, 14, 0)
    assert item.recurrence == "1d"


def test_resending_the_armed_wake_with_the_recurrence_leaves_the_set_time():
    # The GUI edit forms send the armed time (at minute resolution) and the
    # recurrence on EVERY save: a notes-only edit must not re-anchor.
    set_time = _utc(2026, 3, 1, 9, 0, 17)
    todo_list, item = _series(set_time)
    assert todo_list.update_item(
        item.id, notes="more", scheduled_for=_utc(2026, 3, 1, 9, 0), recurrence="1d"
    )
    assert item.recurrence_anchor == set_time
    assert item.scheduled_for == _utc(2026, 3, 1, 9, 0)
    # A snoozed wake resent the same way is the same wake too...
    assert todo_list.update_item(item.id, scheduled_for=_utc(2026, 3, 1, 13, 38))
    assert todo_list.update_item(
        item.id, notes="again", scheduled_for=_utc(2026, 3, 1, 13, 38), recurrence="1d"
    )
    assert item.recurrence_anchor == set_time
    # ...while a real time change on that same form moves the series.
    assert todo_list.update_item(
        item.id, scheduled_for=_utc(2026, 3, 1, 14, 0), recurrence="1d"
    )
    assert item.recurrence_anchor == _utc(2026, 3, 1, 14, 0)


def test_recurrence_change_alone_re_anchors_on_the_armed_wake():
    todo_list, item = _series(_utc(2026, 3, 1, 9, 0))
    assert todo_list.update_item(item.id, scheduled_for=_utc(2026, 3, 1, 13, 38))
    assert todo_list.update_item(item.id, recurrence="2d")
    assert item.recurrence_anchor == _utc(2026, 3, 1, 13, 38)
    # The same interval again moves nothing.
    assert todo_list.update_item(item.id, recurrence="2d")
    assert item.recurrence_anchor == _utc(2026, 3, 1, 13, 38)
    # clear_recurrence drops the set time with the interval.
    assert todo_list.update_item(item.id, clear_recurrence=True)
    assert item.recurrence is None and item.recurrence_anchor is None
    # An unscheduled item given a recurrence has no wake to anchor on (lazy).
    assert todo_list.update_item(item.id, clear_schedule=True)
    assert todo_list.update_item(item.id, recurrence="1d")
    assert item.recurrence_anchor is None


def test_legacy_series_adopts_its_armed_wake_before_a_snooze_moves_it():
    todo_list, item = _series(_utc(2026, 3, 1, 9, 0))
    item.recurrence_anchor = None  # a row written before #295
    assert todo_list.update_item(item.id, scheduled_for=_utc(2026, 3, 1, 13, 38))
    assert item.recurrence_anchor == _utc(2026, 3, 1, 9, 0)
    assert item.scheduled_for == _utc(2026, 3, 1, 13, 38)


# --- advance_recurring_done: the one done-advance ---


def test_advance_recurring_done_lands_the_first_set_time_slot_after_now():
    origin = _utc(2026, 3, 1, 9, 0)
    todo_list, item = _series(origin)
    item.status = TodoStatus.DONE
    nxt = advance_recurring_done(
        todo_list, item, anchor=origin, now=_utc(2026, 3, 1, 9, 4)
    )
    assert nxt == _utc(2026, 3, 2, 9, 0)
    assert item.status == TodoStatus.PENDING
    assert item.scheduled_for == nxt
    assert item.recurrence_anchor == origin
    # The ticker's fire-start stamp is not the done's to write.
    assert item.last_execution is None


def test_advance_recurring_done_keeps_a_future_first_slot():
    # #396: an early done on a never-fired series keeps the armed slot.
    origin = _utc(2026, 3, 1, 9, 0)
    todo_list, item = _series(origin)
    nxt = advance_recurring_done(
        todo_list, item, anchor=origin, now=_utc(2026, 2, 27, 12, 0)
    )
    assert nxt == origin
    assert item.scheduled_for == origin


def test_advance_recurring_done_after_the_tickers_rearm_is_a_no_op():
    origin = _utc(2026, 3, 1, 9, 0)
    todo_list, item = _series(origin)
    assert todo_list.update_item(item.id, scheduled_for=_utc(2026, 3, 2, 9, 0))
    item.last_execution = origin
    nxt = advance_recurring_done(
        todo_list,
        item,
        anchor=resolve_done_recurrence_anchor(item),
        now=_utc(2026, 3, 1, 9, 30),
    )
    assert nxt == _utc(2026, 3, 2, 9, 0)


def test_advance_recurring_done_replaces_a_snooze_wake_with_the_series_slot():
    origin = _utc(2026, 3, 1, 9, 0)
    todo_list, item = _series(origin)
    # Snoozed past tomorrow's slot; the done means the occurrence is handled,
    # so the series resumes at its next set-time slot, not the snooze.
    assert todo_list.update_item(item.id, scheduled_for=_utc(2026, 3, 2, 15, 0))
    nxt = advance_recurring_done(
        todo_list, item, anchor=origin, now=_utc(2026, 3, 1, 10, 0)
    )
    assert nxt == _utc(2026, 3, 2, 9, 0)
    assert item.recurrence_anchor == origin


def test_advance_recurring_done_adopts_a_legacy_rows_anchor_once():
    slot = _utc(2026, 3, 1, 9, 0)
    todo_list, item = _series(slot)
    item.recurrence_anchor = None
    item.last_execution = slot
    nxt = advance_recurring_done(
        todo_list,
        item,
        anchor=resolve_done_recurrence_anchor(item),
        now=_utc(2026, 3, 1, 9, 2),
    )
    assert nxt == _utc(2026, 3, 2, 9, 0)
    assert item.recurrence_anchor == slot


def test_advance_recurring_done_leaves_a_paused_series_done():
    todo_list, item = _series(_utc(2026, 3, 1, 9, 0))
    item.schedule_paused_at = _utc(2026, 3, 1, 9, 5)
    item.status = TodoStatus.DONE
    assert (
        advance_recurring_done(
            todo_list, item, anchor=_utc(2026, 3, 1, 9, 0), now=_utc(2026, 3, 1, 9, 6)
        )
        is None
    )
    assert item.status == TodoStatus.DONE
    assert item.schedule_paused_at is not None


# --- describe_series: the reply phrase ---


def test_describe_series_names_cadence_and_set_time(monkeypatch):
    monkeypatch.setattr(
        "nymeria.core.todo_constants.get_user_tz", lambda: ZoneInfo("Australia/Sydney")
    )
    origin = _utc(2026, 1, 31, 22, 0)  # Sunday 2026-02-01 09:00 AEDT
    assert describe_series("1d", origin) == "every 1d at 09:00 AEDT"
    assert describe_series("1w", origin) == "every 1w on Sunday at 09:00 AEDT"
    assert describe_series("1mo", origin) == "every 1mo on day 1 at 09:00 AEDT"
    assert describe_series("30m", origin) == "every 30m from 2026-02-01 09:00 AEDT"
    assert describe_series("daily", None) == "every 1d"
    assert describe_series(None, origin) == ""
