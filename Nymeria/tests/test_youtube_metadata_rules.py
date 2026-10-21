"""YouTube metadata checker (core/youtube_metadata_rules.py): the YouTube SEO
pass's checker behaviours (shipped/02, 2026-10-18). Pure functions, so every assert is
on the report a caller reads back.

Edges skipped on purpose: how YouTube counts emoji toward the 100-character
title limit is undocumented, so only the warning near the limit is pinned,
not a reject; timestamps at the END of a line are not parsed as chapters
(YouTube's own parsing rules are unpublished beyond "start with 00:00").
"""

from __future__ import annotations

import pytest

from nymeria.core import youtube_metadata_rules as rules
from nymeria.core.youtube_metadata_rules import check_metadata


def _messages(report, level: str, field: str | None = None) -> list[str]:
    return [f.message for f in report.by_level(level) if field is None or f.field == field]


VALID_CHAPTERS = "Big fight tonight.\n\n0:00 Intro\n0:45 Loadout\n3:10 First fight\n12:00 Ending\n"


# ---------------------------------------------------------------------------
# Behaviour 1: title length
# ---------------------------------------------------------------------------


def test_title_over_100_is_rejected_with_the_count():
    report = check_metadata("a" * 101)
    rejects = _messages(report, "reject", "title")
    assert len(rejects) == 1 and "101" in rejects[0] and "100" in rejects[0]


def test_title_of_exactly_100_is_not_rejected():
    assert _messages(check_metadata("a" * 100), "reject") == []


@pytest.mark.parametrize("title", ["", "   "])
def test_empty_title_is_rejected(title):
    assert _messages(check_metadata(title), "reject", "title") == ["the title is empty."]


def test_emoji_title_near_the_limit_warns_but_is_not_rejected():
    title = "x" * 96 + "\U0001f681"  # 97 code points, one astral emoji
    report = check_metadata(title)
    assert _messages(report, "reject") == []
    assert any("emoji" in m for m in _messages(report, "warning", "title"))
    assert not any("emoji as two" in m for m in _messages(check_metadata("x" * 97), "warning"))


# ---------------------------------------------------------------------------
# Behaviour 2: forbidden characters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["<", ">"])
def test_angle_brackets_are_rejected_per_field(bad):
    in_title = check_metadata(f"Heli {bad} tank")
    assert any("< or >" in m for m in _messages(in_title, "reject", "title"))
    assert _messages(in_title, "reject", "description") == []
    in_description = check_metadata("Fine title", f"hp {bad} 50")
    assert any("< or >" in m for m in _messages(in_description, "reject", "description"))
    assert _messages(in_description, "reject", "title") == []


# ---------------------------------------------------------------------------
# Behaviour 3: description bytes vs characters
# ---------------------------------------------------------------------------


def test_description_under_5000_characters_but_over_5000_bytes_is_rejected_for_bytes():
    description = "\U0001f681" * 1300  # 1300 characters, 5200 bytes
    report = check_metadata("Title", description)
    rejects = _messages(report, "reject", "description")
    assert len(rejects) == 1 and "5200 bytes" in rejects[0] and "1300 characters" in rejects[0]


def test_description_at_the_limit_in_both_units_is_accepted():
    assert _messages(check_metadata("Title", "a" * 5000), "reject") == []
    over = _messages(check_metadata("Title", "a" * 5001), "reject", "description")
    assert len(over) == 1 and "5001" in over[0]


# ---------------------------------------------------------------------------
# Behaviour 4: YouTube's tag counting rule
# ---------------------------------------------------------------------------


def test_tag_cost_matches_the_documented_examples():
    assert rules.tag_cost("Foo-Baz") == 7
    assert rules.tag_cost("Foo Baz") == 9
    assert rules.tags_total(["Foo-Baz", "Foo Baz"]) == 7 + 9 + 1
    assert rules.tags_total([]) == 0
    assert rules.tags_total(["solo"]) == 4


def test_tags_over_500_by_youtubes_count_are_rejected_but_500_is_not():
    # 50 tags of 9 characters: 450 + 49 commas = 499; one more space-tag tips it.
    tags = ["abcdefghi"] * 50
    assert rules.tags_total(tags) == 499
    report = check_metadata("Title", "", [f"t{i:08d}" for i in range(50)])
    assert _messages(report, "reject") == []
    over = check_metadata("Title", "", [f"t{i:08d}" for i in range(50)] + ["a"])  # 499 + 1 + 1 comma
    rejects = _messages(over, "reject", "tags")
    assert len(rejects) == 1 and "501" in rejects[0]


def test_the_report_states_the_counted_total():
    report = check_metadata("Title", "", "wardogs, war dogs")
    assert "tags 2, 18/500 by YouTube's count" in report.render()  # 7 + (8 + 2) + 1


def test_parse_tags_accepts_commas_newlines_lists_and_quoted_tags():
    assert rules.parse_tags('wardogs, "war dogs"\nheli ,, ') == ["wardogs", "war dogs", "heli"]
    assert rules.parse_tags(["a", " b ", ""]) == ["a", "b"]
    assert rules.parse_tags(None) == []


# ---------------------------------------------------------------------------
# Behaviour 5: duplicate and long tags
# ---------------------------------------------------------------------------


def test_case_insensitive_duplicate_tags_warn():
    report = check_metadata("Title", "", "Wardogs, wardogs, WAR  DOGS, war dogs")
    dupes = _messages(report, "warning", "tags")
    assert len(dupes) == 1 and '"wardogs"' in dupes[0] and '"war dogs"' in dupes[0]


def test_a_long_tag_is_only_a_soft_warning():
    report = check_metadata("Title", "", "x" * 31)
    assert _messages(report, "reject") == []
    assert any("31 characters" in m for m in _messages(report, "warning", "tags"))
    assert _messages(check_metadata("Title", "", "x" * 30), "warning", "tags") == []


# ---------------------------------------------------------------------------
# Behaviour 6: hashtags
# ---------------------------------------------------------------------------


def test_more_than_60_hashtags_means_all_are_ignored():
    description = " ".join(f"#tag{i}" for i in range(61))
    report = check_metadata("Title", description)
    assert any("ignores every hashtag" in m for m in _messages(report, "broken", "hashtags"))
    at_limit = check_metadata("Title", " ".join(f"#tag{i}" for i in range(60)))
    assert _messages(at_limit, "broken") == []


def test_hashtag_thresholds_count_title_and_description_together():
    report = check_metadata("Heli #wardogs", " ".join(f"#t{i}x" for i in range(15)))  # 16 total
    assert any("16 hashtags" in m for m in _messages(report, "warning", "hashtags"))
    four = check_metadata("Heli #wardogs", "#a #b #c")
    notes = _messages(four, "note", "hashtags")
    assert any("at most 3 by the title" in m for m in notes)
    assert _messages(check_metadata("Heli", "#a #b #c"), "note", "hashtags") == []


def test_number_only_hash_is_not_a_hashtag():
    """Silk's titles say "#1 PILOT": that is not a hashtag on YouTube."""
    assert rules.find_hashtags("The #1 PILOT in #WARDOGS (#2 too) #s2") == ["WARDOGS", "s2"]
    report = check_metadata("POV: You Are The #1 PILOT in WARDOGS", "")
    assert report.hashtags_title == []


# ---------------------------------------------------------------------------
# Behaviour 7: chapters
# ---------------------------------------------------------------------------


def test_valid_chapters_are_parsed_and_echoed():
    report = check_metadata("Title", VALID_CHAPTERS, duration_seconds=20 * 60)
    assert report.by_level("broken") == []
    assert [(c.seconds, c.label) for c in report.chapters] == [
        (0, "Intro"),
        (45, "Loadout"),
        (190, "First fight"),
        (720, "Ending"),
    ]
    assert "CHAPTERS PARSED (4): 0:00 Intro | 0:45 Loadout | 3:10 First fight | 12:00 Ending" in report.render()


def test_hour_long_timestamps_and_bullets_parse():
    chapters = rules.parse_chapters("- 0:00 Start\n(59:30) Late\n1:02:03 - Boss fight\n")
    assert [(c.seconds, c.label) for c in chapters] == [(0, "Start"), (3570, "Late"), (3723, "Boss fight")]


@pytest.mark.parametrize(
    "description, needle",
    [
        ("0:05 Intro\n1:00 Mid\n2:00 End", "must be 0:00"),
        ("0:00 Intro\n1:00 End", "at least 3"),
        ("0:00 Intro\n2:00 Mid\n1:00 End", "must ascend"),
        ("0:00 Intro\n0:09 Mid\n1:00 End", "lasts 9s"),
    ],
)
def test_each_chapter_rule_is_reported(description, needle):
    broken = _messages(check_metadata("Title", description), "broken", "chapters")
    assert any(needle in m for m in broken), broken


def test_last_chapter_is_checked_against_the_duration():
    description = "0:00 Intro\n1:00 Mid\n9:55 Outro"
    assert any("lasts 5s" in m for m in _messages(check_metadata("T", description, duration_seconds=600), "broken"))
    assert any("past the end" in m for m in _messages(check_metadata("T", description, duration_seconds=590), "broken"))
    assert _messages(check_metadata("T", description, duration_seconds=605), "broken") == []
    assert _messages(check_metadata("T", description), "broken") == []


def test_a_mid_sentence_timestamp_is_not_a_chapter():
    report = check_metadata("Title", "Skip to 4:20 for the clutch.\nCode SILK.")
    assert report.chapters == [] and report.by_level("broken") == []


def test_parse_duration_forms():
    assert rules.parse_duration("PT12M34S") == 754
    assert rules.parse_duration("PT1H2M3S") == 3723
    assert rules.parse_duration("12:34") == 754
    assert rules.parse_duration("1:02:03") == 3723
    assert rules.parse_duration("754") == 754
    assert rules.parse_duration("12:75") is None
    assert rules.parse_duration("soon") is None


# ---------------------------------------------------------------------------
# Behaviour 8: focus keyword placement
# ---------------------------------------------------------------------------


def test_keyword_placement_across_title_description_and_tags():
    report = check_metadata(
        "The ULTIMATE WARDOGS Helicopter Guide (From #1 PILOT!)",
        "Everything about the wardogs helicopter guide you need.",
        "wardogs helicopter guide, wardogs",
        focus_keywords="wardogs helicopter guide, heli loadout",
    )
    found, missing = report.keywords
    assert found.title_position == 13 and found.in_description_opening and found.tag_match == "exact"
    assert missing.title_position is None and not missing.in_description and missing.tag_match == "none"
    assert any('"heli loadout" is not in the title' in m for m in _messages(report, "warning", "title"))
    rendered = report.render()
    assert '"wardogs helicopter guide": title: at character 14 (inside the first ~55)' in rendered


def test_keyword_past_the_mobile_cut_is_flagged():
    title = "An extremely long setup before we even get to the point: wardogs heli"
    report = check_metadata(title, focus_keywords="wardogs heli")
    assert any("past the first ~55" in m for m in _messages(report, "note", "title"))


def test_keyword_only_late_in_the_description_is_noted():
    description = "x " * 200 + "wardogs heli"
    report = check_metadata("wardogs heli guide", description, focus_keywords="wardogs heli")
    (placement,) = report.keywords
    assert placement.in_description and not placement.in_description_opening
    assert any("opening lines" in m for m in _messages(report, "note", "description"))


# ---------------------------------------------------------------------------
# Behaviour 9: previews
# ---------------------------------------------------------------------------


def test_previews_cut_long_titles_and_show_the_description_opening():
    title = "Can The #1 WARDOGS Pilot Still Make Money After The Season 2 Economy Wipe Hits?"
    rendered = check_metadata(title, "First line here.\nSecond line.").render()
    assert '~55 chars (mobile, suggested): "Can The #1 WARDOGS Pilot Still Make Money After The..."' in rendered
    assert '~70 chars (desktop search): "Can The #1 WARDOGS Pilot Still Make Money After The Season 2 Economy..."' in rendered
    assert 'DESCRIPTION OPENING (about what shows before "more", estimate): "First line here. Second line."' in rendered
    assert "TITLE PREVIEW" not in check_metadata("Short title").render()


# ---------------------------------------------------------------------------
# Behaviour 10: loud titles, without flagging Silk's capped-hook style
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "WARDOGS MAX LEVEL Helicopter is UNKILLABLE...",
        "We BROKE WARDOGS With INFINITE GRENADES...",
        "POV: You Are The #1 PILOT in WARDOGS (177 Kill Game)...",
    ],
)
def test_silks_capped_hook_titles_are_not_loud(title):
    assert _messages(check_metadata(title), "warning", "title") == []


def test_all_caps_and_bang_runs_warn():
    report = check_metadata("THIS IS THE BEST WARDOGS HELI EVER!!!")
    warnings = _messages(report, "warning", "title")
    assert any("ALL CAPS" in m for m in warnings)
    assert any("!!!" in m for m in warnings)
    assert _messages(check_metadata("Is this the best heli ever?!"), "warning", "title") == []


# ---------------------------------------------------------------------------
# Description stuffing and Shorts
# ---------------------------------------------------------------------------


def test_a_keyword_dump_line_in_the_description_warns():
    dump = ", ".join(f"wardogs thing {i}" for i in range(9))
    report = check_metadata("Title", "Real sentence here.\n" + dump)
    assert any("comma-separated keywords" in m for m in _messages(report, "warning", "description"))
    prose = "I flew, fought, died, respawned, flew again, won, lost, laughed, and cried. Good times."
    assert _messages(check_metadata("Title", prose), "warning", "description") == []


def test_timestamps_in_a_short_do_not_claim_chapters():
    report = check_metadata("Short", "0:00 a\n0:05 b", is_short=True)
    assert report.by_level("broken") == []
    assert any("do not create chapters" in m for m in _messages(report, "note", "chapters"))
