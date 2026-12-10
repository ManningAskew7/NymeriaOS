"""A harness banner never costs a TODO its notes (#524).

The harness prepends banners to a TODO's notes: the auto-pause reason, the
iteration-limit backoff, the retry give-up. Banner plus notes used to be
sliced back to the 1000-char notes cap, so on notes near the cap the banner
cut the user's tail off, silently, and stripping the banner later could not
bring it back. Stored notes now have room for banners on top of the cap.

The three live writers are covered where their own tests live
(``test_scheduled_failure_policy.py``, ``test_todo_execution_guard.py``,
``test_todo_delivery_report.py``); this file pins the shared rules.
"""

from __future__ import annotations

import pytest

from nymeria.core.todo_manager import (
    BACKOFF_NOTE_PREFIX,
    GIVEUP_NOTE_PREFIX,
    PAUSE_NOTE_PREFIX,
    TODO_NOTES_MAX_CHARS,
    TODO_NOTES_STORED_MAX_CHARS,
    TodoList,
    fit_todo_text,
    format_note_banner,
    notes_with_banner,
    prepend_note_banner,
    strip_leading_note_banner,
    todo_text_error,
)

# Notes exactly at the caller's cap, with a recognisable tail: the part the
# old slice dropped.
AT_CAP = ("n" * (TODO_NOTES_MAX_CHARS - 9)) + " THE-TAIL"
assert len(AT_CAP) == TODO_NOTES_MAX_CHARS

PAUSE = format_note_banner(PAUSE_NOTE_PREFIX, "3 consecutive failed runs: " + "e" * 100)
BACKOFF = format_note_banner(
    BACKOFF_NOTE_PREFIX,
    "hit iteration limit twice, rescheduled for 2026-12-10T10:00:00+00:00",
)
GIVEUP = format_note_banner(GIVEUP_NOTE_PREFIX, "3 retries: " + "e" * 100)


@pytest.mark.parametrize("banner", [PAUSE, BACKOFF, GIVEUP])
def test_notes_at_the_cap_survive_a_banner_and_its_strip_byte_for_byte(banner):
    stored = notes_with_banner(AT_CAP, banner)

    assert stored == f"{banner} {AT_CAP}"
    prefix = banner.split(" ")[0] + " " + banner.split(" ")[1]
    assert strip_leading_note_banner(stored, (prefix,)) == AT_CAP


def test_a_pause_in_front_of_a_transient_banner_still_cuts_nothing():
    # The deepest stack the harness builds: a pause prepends in front of a
    # transient banner, and the resume strip exposes the transient again.
    with_backoff = prepend_note_banner(AT_CAP, BACKOFF)
    paused = notes_with_banner(with_backoff, PAUSE)

    assert paused == f"{PAUSE} {BACKOFF} {AT_CAP}"
    assert len(paused) <= TODO_NOTES_STORED_MAX_CHARS


def test_a_new_transient_banner_replaces_the_old_one_and_keeps_the_notes():
    first = prepend_note_banner(AT_CAP, BACKOFF)

    second = prepend_note_banner(first, GIVEUP)

    assert second == f"{GIVEUP} {AT_CAP}"


def test_a_cut_marker_at_the_cap_survives_a_banner():
    # A trigger render cut WITH a marker lands exactly on the cap; the old
    # slice then cut the marker itself, so the cut read as complete again.
    fitted = fit_todo_text("x" * 5000, TODO_NOTES_MAX_CHARS)
    assert len(fitted) == TODO_NOTES_MAX_CHARS

    stored = notes_with_banner(fitted, PAUSE)

    assert stored.endswith(fitted)
    assert "more chars did not fit" in stored


def test_the_stored_notes_round_trip_through_the_todo_list():
    todo_list = TodoList(user_id="owner")
    item = todo_list.add_item("task", notes=AT_CAP)
    assert item is not None

    assert todo_list.update_item(item.id, notes=notes_with_banner(AT_CAP, PAUSE))

    reloaded = TodoList.model_validate_json(todo_list.model_dump_json())
    assert reloaded.get_item(item.id).notes == f"{PAUSE} {AT_CAP}"


def test_the_legacy_blocked_migration_keeps_the_notes_tail():
    # An old list with a ``blocked`` TODO: the load rewrites it to pending
    # and puts the reason in front of the notes. It cut the joined text at
    # the caller's cap, so notes near the limit lost their tail right here.
    todo_list = TodoList(user_id="owner")
    item = todo_list.add_item("task", notes=AT_CAP)
    assert item is not None
    raw = todo_list.model_dump(mode="json")
    raw["items"][0].update(status="blocked", blocked_reason="waiting on the vendor")

    migrated = TodoList.model_validate(raw).get_item(item.id)

    assert migrated.status.value == "pending"
    assert migrated.notes == f"[was blocked: waiting on the vendor] {AT_CAP}"


def test_when_there_is_no_room_the_banner_gives_way_not_the_notes():
    # Not reachable through the harness's own writers (the allowance fits
    # its deepest stack); the net for notes that already carry more banner
    # text than foreseen.
    crowded = "b" * (TODO_NOTES_STORED_MAX_CHARS - 60)

    stored = notes_with_banner(crowded, PAUSE)

    assert stored.endswith(" " + crowded)
    assert len(stored) <= TODO_NOTES_STORED_MAX_CHARS
    banner = stored[: -len(crowded) - 1]
    assert banner.startswith(PAUSE_NOTE_PREFIX) and banner.endswith("...]")
    assert strip_leading_note_banner(stored, (PAUSE_NOTE_PREFIX,)) == crowded


def test_with_no_room_for_even_a_stub_the_notes_are_left_alone():
    full = "b" * TODO_NOTES_STORED_MAX_CHARS

    assert notes_with_banner(full, PAUSE) == full


def test_a_banner_on_empty_notes_is_just_the_banner():
    assert notes_with_banner(None, PAUSE) == PAUSE
    assert notes_with_banner("   ", PAUSE) == PAUSE


# -- The caller-facing cap is on the caller's own text ----------------------


def test_writing_back_banner_plus_notes_at_the_cap_is_accepted():
    assert todo_text_error(notes=f"{PAUSE} {AT_CAP}") is None
    assert todo_text_error(notes=f"{PAUSE} {BACKOFF} {AT_CAP}") is None


def test_one_char_over_the_cap_behind_a_banner_is_refused_for_the_right_length():
    problem = todo_text_error(notes=f"{PAUSE} {AT_CAP}x")

    assert problem is not None
    assert f"notes is {TODO_NOTES_MAX_CHARS + 1} chars" in problem
    assert "not counting the harness banner" in problem
    assert f"the limit is {TODO_NOTES_MAX_CHARS}" in problem


def test_plain_notes_over_the_cap_are_refused_without_the_banner_wording():
    problem = todo_text_error(notes="n" * (TODO_NOTES_MAX_CHARS + 1))

    assert problem is not None
    assert f"notes is {TODO_NOTES_MAX_CHARS + 1} chars;" in problem
    assert "banner" not in problem


def test_banner_shaped_padding_cannot_pass_the_stored_maximum():
    # A caller's own "[auto-paused after ...]" text is not charged to the
    # cap, so the stored maximum is what bounds it.
    padded = format_note_banner(PAUSE_NOTE_PREFIX, "p" * 600) + " " + AT_CAP
    assert len(padded) > TODO_NOTES_STORED_MAX_CHARS

    problem = todo_text_error(notes=padded)

    assert problem is not None
    assert str(TODO_NOTES_STORED_MAX_CHARS) in problem
