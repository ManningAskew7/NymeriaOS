"""#101 entry 24: the thread notepad's cap is plannable, and hitting it names
the remedy a thread has (raising its own limit), not only "consolidate"."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from nymeria.tools import memory as memory_tools
from nymeria.tools import thread_notes

REMEDY = "`/memory limit <chars> thread`"
NUDGE = f"; nearly full: consolidate older notes, or raise this thread's limit with {REMEDY}"


@pytest.fixture
def notepad(monkeypatch, tmp_path):
    settings = SimpleNamespace(data_dir=tmp_path, thread_memory_char_limit=100)
    monkeypatch.setattr("nymeria.config.get_settings", lambda: settings)
    monkeypatch.setattr(memory_tools, "_profile_manager", None)
    monkeypatch.setattr(thread_notes, "_notes_dir", None)
    return settings


def _config() -> dict:
    return {"configurable": {"user_id": "user", "thread_id": "thread"}}


def _add(content: str) -> str:
    return memory_tools.memory_add.func(scope="thread", content=content, config=_config())


def _edit(find: str, replace: str) -> str:
    return memory_tools.memory_edit.func(scope="thread", find=find, replace=replace, config=_config())


def test_a_write_reports_how_full_the_notepad_is(notepad):
    assert _add("a" * 10) == (
        "[Saved]: Notepad updated (10 / 100 chars). This content will persist through compaction."
    )


@pytest.mark.parametrize("size, nudged", [(79, False), (80, True), (100, True)])
def test_from_80_percent_a_write_names_both_ways_forward(notepad, size, nudged):
    result = _add("a" * size)
    assert f"({size} / 100 chars{NUDGE if nudged else ''})" in result


def test_edits_report_occupancy_too(notepad):
    _add("alpha beta")
    assert _edit("beta", "gamma") == "[Saved]: Text replaced. Notepad is now 12 / 100 chars."
    assert _edit("", "x" * 90) == f"[Saved]: Notepad rewritten (91 / 100 chars{NUDGE})."


def test_the_cap_error_names_the_thread_limit_as_the_other_remedy(notepad):
    _add("a" * 60)
    result = _add("b" * 60)
    assert result.startswith("[Error]: Thread memory is full: character limit 100 exceeded")
    assert result.endswith(f"raise this thread's limit instead: {REMEDY}.")
    # Surface-neutral: the same string reaches a human's /notepad write and the
    # desktop Memory tab, so it names the command, not who should run it.
    assert "slash_command" not in result and "ask the user" not in result
    assert thread_notes.read_notepad("thread") == "a" * 60  # nothing saved

    for grown in (_edit("a" * 60, "c" * 120), _edit("", "z" * 150)):  # surgical, whole
        assert grown.startswith("[Error]: Thread memory is full") and REMEDY in grown
    assert thread_notes.read_notepad("thread") == "a" * 60


def test_a_notepad_left_over_a_lowered_cap_says_so_not_nearly_full(notepad):
    _add("a" * 90)
    notepad.thread_memory_char_limit = 50  # the cap is lowered under the notes
    assert _edit("", "a" * 60) == (
        # 61: a rewrite stores a trailing newline, and the count is the stored size.
        "[Saved]: Notepad rewritten (61 / 50 chars; over the cap, so only edits that "
        f"shrink it succeed: consolidate older notes, or raise this thread's limit with {REMEDY})."
    )
    assert _add("b").startswith("[Error]: Thread memory is full")  # any growth fails


def test_a_dream_writing_its_parents_notepad_is_not_offered_a_raise_it_cannot_make(
    notepad, monkeypatch
):
    """A dream shadow's memory tools act on the PARENT's notepad, but a dream
    binds no slash_command (and one would act on the shadow), so its results
    name consolidation only; the parent's own writes keep the remedy."""
    configs = {"shadow": SimpleNamespace(shadow_parent_id="thread", memory_char_limit=None)}
    agent = SimpleNamespace(thread_config_manager=SimpleNamespace(get_config=configs.get))
    monkeypatch.setattr("nymeria.core.agent.get_current_agent", lambda: agent)
    shadow = {"configurable": {"user_id": "user", "thread_id": "shadow"}}

    def dream_add(content: str) -> str:
        return memory_tools.memory_add.func(scope="thread", content=content, config=shadow)

    assert dream_add("a" * 85).endswith("(85 / 100 chars; nearly full: consolidate older notes). "
                                        "This content will persist through compaction.")
    assert thread_notes.read_notepad("thread") == "a" * 85  # landed on the parent
    refused = dream_add("b" * 20)
    assert refused.startswith("[Error]: Thread memory is full") and "/memory limit" not in refused
    # Its read is not offered the raise either (a read by the parent is).
    assert memory_tools.memory_read.func(scope="thread", config=shadow).startswith(
        "[Notepad: 85 / 100 chars; nearly full: consolidate older notes]\n"
    )
    rewritten = memory_tools.memory_edit.func(scope="thread", find="", replace="c" * 90, config=shadow)
    assert rewritten == "[Saved]: Notepad rewritten (91 / 100 chars; nearly full: consolidate older notes)."
    assert REMEDY in _edit("c" * 90, "d" * 90)  # the parent itself is still offered it


def test_global_memory_errors_do_not_offer_the_thread_remedy(notepad):
    notepad.global_memory_char_limit = 20
    config = _config()
    memory_tools.memory_add.func(scope="global", key="a", content="1234567890", config=config)
    result = memory_tools.memory_add.func(scope="global", key="b", content="1234567890", config=config)
    assert result.startswith("[Error]: Global memory is full")
    assert "/memory limit" not in result


# --- the read-side size line (harness report 2026-11-03) ------------------------
#
# Reversed decision: on 2026-09-30 reads carried no size because the dream loop
# rewrites the notepad wholesale from what it read and could copy a size line
# in. The read now opens with the line and every writer strips it when it
# leads a write, so a copied line can never land in the notes.


def _read(**kwargs) -> str:
    return memory_tools.memory_read.func(scope="thread", config=_config(), **kwargs)


@pytest.mark.parametrize("size, nudged", [(10, False), (90, True)])
def test_a_read_opens_with_the_size_the_writes_report(notepad, size, nudged):
    receipt = _add("a" * size)
    line = f"[Notepad: {size} / 100 chars{NUDGE if nudged else ''}]"

    assert f"({size} / 100 chars{NUDGE if nudged else ''})" in receipt
    assert _read() == f"{line}\n{'a' * size}"


def test_a_rewrite_from_what_was_read_never_copies_the_size_line(notepad):
    _add("alpha\n\nbeta")
    as_read = _read()
    assert as_read.startswith("[Notepad: ")

    # The dream loop's consolidation: rewrite the whole notepad from the read.
    assert _edit("", as_read).startswith("[Saved]: Notepad rewritten")
    # An append of a copied read lands the notes only, too.
    _add(_read().replace("beta", "gamma"))

    stored = thread_notes.read_notepad("thread")
    assert "[Notepad:" not in stored
    assert stored == "alpha\n\nbeta\n\nalpha\n\ngamma"


def test_a_nearly_full_size_line_and_a_following_blank_line_are_stripped_too(notepad):
    _add("a" * 85)
    as_read = _read()
    assert NUDGE in as_read.splitlines()[0]

    _edit("", as_read.replace("\n", "\n\n", 1))  # blank line after the size line
    _add(as_read.splitlines()[0] + "\n\nb")

    assert thread_notes.read_notepad("thread") == "a" * 85 + "\n\nb"


@pytest.mark.parametrize("write", ["rewrite", "append"])
def test_a_write_of_only_the_size_line_changes_nothing_and_never_clears(notepad, write):
    _add("keep me")
    line = _read().splitlines()[0]

    result = _edit("", line) if write == "rewrite" else _add(line)

    assert result.startswith("[Info]: Nothing written: the text was only a [Notepad: N / L chars] size line")
    assert thread_notes.read_notepad("thread") == "keep me"


def test_read_and_write_report_the_threads_own_limit(notepad, monkeypatch):
    # A per-thread override (here 400, the global is 100) must reach the read
    # and the write alike: both resolve it through the same helper.
    monkeypatch.setattr(
        thread_notes, "get_effective_thread_memory_char_limit", lambda thread_id: 400
    )
    receipt = _add("a" * 150)  # over the global 100, inside the thread's 400

    assert "(150 / 400 chars)" in receipt
    assert _read().startswith("[Notepad: 150 / 400 chars]\n")


@pytest.mark.parametrize(
    "text",
    [
        "reminder: memory_read shows\n[Notepad: 5 / 10 chars] as its first line",
        # A whole size line on a line of its own, but not the FIRST line.
        "sizes seen today:\n[Notepad: 5 / 10 chars]\nend of log",
    ],
    ids=["inside-a-line", "own-line-mid-text"],
)
def test_notes_that_mention_the_line_mid_text_are_kept(notepad, text):
    _add(text)
    assert thread_notes.read_notepad("thread") == text
    assert _edit("", text).startswith("[Saved]: Notepad rewritten")
    assert thread_notes.read_notepad("thread") == text


def test_a_read_counts_what_is_stored_exactly_as_the_write_did(notepad):
    # A rewrite stores a trailing newline and counts it; the read that follows
    # must report the same number, not the stripped text's.
    assert _edit("", "x" * 90) == f"[Saved]: Notepad rewritten (91 / 100 chars{NUDGE})."
    assert _read().startswith("[Notepad: 91 / 100 chars")


def test_a_find_copied_from_the_top_of_a_read_still_matches(notepad):
    _add("alpha beta")
    as_read = _read()
    assert as_read == "[Notepad: 10 / 100 chars]\nalpha beta"

    # 6: an edit stores a trailing newline, and the count is the stored size.
    assert _edit(as_read, "gamma") == "[Saved]: Text replaced. Notepad is now 6 / 100 chars."
    assert thread_notes.read_notepad("thread") == "gamma"


def test_a_find_that_matches_as_written_is_used_as_written(notepad):
    # Notes can hold a size-line-shaped line of their own. A find that begins
    # with it and matches exactly must replace exactly that span, not the
    # shorter one left after dropping its first line.
    _add("sizes seen today:\n[Notepad: 5 / 10 chars]\nend of log")

    assert _edit("[Notepad: 5 / 10 chars]\nend of log", "done").startswith("[Saved]: Text replaced")
    assert thread_notes.read_notepad("thread") == "sizes seen today:\ndone"


def test_a_find_of_only_the_size_line_matches_nothing_and_never_the_whole_notepad(notepad):
    # An EMPTY find means "the whole notepad": stripping the line down to
    # nothing would turn a harmless miss into a full rewrite.
    _add("keep me")
    line = _read().splitlines()[0]

    assert _edit(line, "replacement").startswith("[Error]: Could not find the specified text")
    assert _edit(line, "").startswith("[Error]: Could not find the specified text")
    assert thread_notes.read_notepad("thread") == "keep me"


def test_query_reads_carry_the_size_line_and_an_empty_notepad_is_unchanged(notepad):
    assert _read().startswith("[empty] No notes for this thread yet")
    _add("alpha\nbeta")

    assert _read(query="beta") == "[Notepad: 10 / 100 chars]\nbeta"
    assert _read(query="zeta") == "[Info]: No notepad lines match 'zeta'. [Notepad: 10 / 100 chars]"


def test_the_read_description_names_the_size_line_and_the_copy_rule():
    doc = " ".join(memory_tools.memory_read.description.split())
    assert '"[Notepad: N / L chars]"' in doc
    assert "never copy it into a rewrite" in doc


@pytest.mark.parametrize("tool", [memory_tools.memory_add, memory_tools.memory_edit])
def test_the_tool_descriptions_state_the_cap_and_the_remedy(tool):
    # A tool binds without any kit text: its own description must carry this.
    assert REMEDY in tool.description
    assert "N / L chars" in tool.description


def test_the_add_description_prices_the_remedy_and_names_the_real_default():
    from nymeria.core.memory_limits import DEFAULT_THREAD_MEMORY_CHAR_LIMIT

    # Raising the cap is not free: the whole notepad re-seeds after every compaction.
    description = " ".join(memory_tools.memory_add.description.split())
    assert "Raise it modestly" in description and "reloaded after every compaction" in description
    # The schema text states the default as a literal: pin it to the constant.
    assert f"({DEFAULT_THREAD_MEMORY_CHAR_LIMIT} unless configured)" in description
