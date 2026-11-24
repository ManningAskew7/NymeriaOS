from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from nymeria.tools import SEED_TOOLS, CATALOG_TOOLS
from nymeria.tools import filesystem
from nymeria.tools import execution_environment
from nymeria.tools.file_edit import file_edit
from nymeria.tools.filesystem import file_write
from nymeria.tools.metadata import SecurityLevel, get_all_tool_metadata


@pytest.fixture(autouse=True)
def workspace_root(tmp_path, monkeypatch):
    monkeypatch.setenv("NYMERIA_WORKSPACE_DIR", str(tmp_path))


def _call(path: Path, edits: list[dict], **kwargs):
    return json.loads(file_edit.func(str(path), edits, **kwargs))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_file_edit_replaces_unique_exact_text(tmp_path):
    path = tmp_path / "example.txt"
    path.write_text("alpha beta gamma\n", encoding="utf-8")

    result = _call(
        path,
        [{"operation": "replace", "old_text": "beta", "new_text": "BETA"}],
    )

    assert result["ok"] is True
    assert result["edits_applied"] == 1
    assert result["changed"] is True
    assert "+alpha BETA gamma" in result["diff"]
    assert path.read_text(encoding="utf-8") == "alpha BETA gamma\n"


def test_file_edit_requires_unique_match_without_occurrence(tmp_path):
    path = tmp_path / "example.txt"
    path.write_text("same same\n", encoding="utf-8")

    result = _call(
        path,
        [{"operation": "replace", "old_text": "same", "new_text": "changed"}],
    )

    assert result["ok"] is False
    assert result["error"]["type"] == "match_count"
    assert result["error"]["details"]["match_count"] == 2
    assert path.read_text(encoding="utf-8") == "same same\n"


def test_file_edit_can_target_explicit_occurrence(tmp_path):
    path = tmp_path / "example.txt"
    path.write_text("x x x\n", encoding="utf-8")

    result = _call(
        path,
        [
            {
                "operation": "replace",
                "old_text": "x",
                "new_text": "Y",
                "occurrence": 2,
            }
        ],
    )

    assert result["ok"] is True
    assert path.read_text(encoding="utf-8") == "x Y x\n"


def test_file_edit_delete_and_insert_operations(tmp_path):
    path = tmp_path / "example.txt"
    path.write_text("one two three\n", encoding="utf-8")

    result = _call(
        path,
        [
            {"operation": "delete", "old_text": "two "},
            {"operation": "insert_before", "old_text": "three", "new_text": "TWO "},
            {"operation": "insert_after", "old_text": "three", "new_text": " four"},
        ],
    )

    assert result["ok"] is True
    assert path.read_text(encoding="utf-8") == "one TWO three four\n"
    # Intra-line inserts are the documented contract: no advisory (#114).
    assert "notes" not in result


def test_file_edit_replace_range_requires_matching_context(tmp_path):
    path = tmp_path / "example.txt"
    original = "line 1\nline 2\nline 3\n"
    # newline="\n" pins LF bytes on Windows too: this test pushes raw line
    # context through the tool, and the platform-default translation would
    # write CRLF and break the context match (found by the first Windows
    # smoke run). The tool itself is byte-honest by design.
    path.write_text(original, encoding="utf-8", newline="\n")

    mismatch = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 2,
                "end_line": 3,
                "old_text": "line two\nline 3\n",
                "new_text": "updated\n",
            }
        ],
    )
    assert mismatch["ok"] is False
    assert mismatch["error"]["type"] == "range_context_mismatch"
    assert path.read_text(encoding="utf-8") == original

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 2,
                "end_line": 3,
                "old_text": "line 2\nline 3\n",
                "new_text": "updated\n",
            }
        ],
    )
    assert result["ok"] is True
    assert path.read_text(encoding="utf-8") == "line 1\nupdated\n"


def test_file_edit_dry_run_returns_diff_without_writing(tmp_path):
    path = tmp_path / "example.txt"
    path.write_text("alpha\n", encoding="utf-8")

    result = _call(
        path,
        [{"operation": "replace", "old_text": "alpha", "new_text": "beta"}],
        dry_run=True,
    )

    assert result["ok"] is True
    assert result["dry_run"] is True
    assert result["bytes_written"] == 0
    assert "+beta" in result["diff"]
    assert path.read_text(encoding="utf-8") == "alpha\n"


def test_file_edit_expected_sha256_guards_against_stale_content(tmp_path):
    path = tmp_path / "example.txt"
    # newline="\n" pins LF bytes: the sha comparison below hashes the actual
    # file bytes, which Windows newline translation would otherwise change.
    path.write_text("current\n", encoding="utf-8", newline="\n")

    result = _call(
        path,
        [{"operation": "replace", "old_text": "current", "new_text": "next"}],
        expected_sha256=_sha256(b"stale\n"),
    )

    assert result["ok"] is False
    assert result["error"]["type"] == "hash_mismatch"
    assert result["original_sha256"] == _sha256(b"current\n")
    assert path.read_text(encoding="utf-8") == "current\n"


def test_file_edit_is_all_or_nothing(tmp_path):
    path = tmp_path / "example.txt"
    path.write_text("alpha beta\n", encoding="utf-8")

    result = _call(
        path,
        [
            {"operation": "replace", "old_text": "alpha", "new_text": "ALPHA"},
            {"operation": "replace", "old_text": "missing", "new_text": "MISSING"},
        ],
    )

    assert result["ok"] is False
    assert result["error"]["edit_index"] == 1
    assert path.read_text(encoding="utf-8") == "alpha beta\n"


def test_file_edit_preserves_crlf_for_inserted_text(tmp_path):
    path = tmp_path / "example.txt"
    path.write_bytes(b"alpha\r\nomega\r\n")

    result = _call(
        path,
        [
            {
                "operation": "insert_after",
                "old_text": "alpha\r\n",
                "new_text": "beta\n",
            }
        ],
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"alpha\r\nbeta\r\nomega\r\n"


def test_file_edit_rejects_protected_nymeria_paths(monkeypatch):
    project_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("NYMERIA_WORKSPACE_DIR", str(project_root))
    protected_path = project_root / "nymeria" / "core" / "agent.py"

    result = _call(
        protected_path,
        [{"operation": "replace", "old_text": "Agent", "new_text": "Agent"}],
        dry_run=True,
    )

    assert result["ok"] is False
    assert result["error"]["type"] == "protected_path"


def test_file_write_rejects_protected_nymeria_paths(monkeypatch):
    # file_write and file_edit must enforce the same protected-dir policy via the
    # shared filesystem.protected_path_error helper.
    project_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("NYMERIA_WORKSPACE_DIR", str(project_root))
    protected_path = project_root / "nymeria" / "core" / "agent.py"

    result = file_write.func(str(protected_path), "should not be written")

    assert result.startswith("[Error]:")
    assert "Cannot modify protected system file" in result
    assert "nymeria/core/agent.py" in result


def test_file_edit_rejects_paths_outside_workspace_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(
        filesystem,
        "get_settings",
        lambda: type("Settings", (), {"nymeria_confine_file_to_workspace": True})(),
    )
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")

    result = _call(
        outside,
        [{"operation": "replace", "old_text": "outside", "new_text": "changed"}],
        dry_run=True,
    )

    assert result["ok"] is False
    assert result["error"]["type"] == "path_outside_workspace"
    assert outside.read_text(encoding="utf-8") == "outside\n"


def test_file_write_is_confined_to_workspace_when_enabled(tmp_path, monkeypatch):
    project_root = tmp_path.parent / f"{tmp_path.name}-project"
    project_root.mkdir()
    monkeypatch.setattr(
        filesystem,
        "get_settings",
        lambda: type("Settings", (), {"nymeria_confine_file_to_workspace": True})(),
    )
    monkeypatch.setattr(
        execution_environment,
        "get_settings",
        lambda: type("Settings", (), {"project_root": project_root})(),
    )
    ok = file_write.func(str(tmp_path / "reports" / "result.txt"), "hello")
    relative_denied = file_write.func("reports/relative-result.txt", "nope")
    denied = file_write.func(str(tmp_path.parent / "outside-write.txt"), "nope")

    assert ok.startswith("[Success]")
    assert (tmp_path / "reports" / "result.txt").read_text(encoding="utf-8") == "hello"
    assert relative_denied.startswith("[Error]: Path outside workspace")
    assert denied.startswith("[Error]: Path outside workspace")


def test_file_edit_is_seed_default_and_has_metadata():
    assert "file_edit" in {tool.name for tool in SEED_TOOLS}
    assert "file_edit" not in CATALOG_TOOLS

    meta = get_all_tool_metadata("file_edit")
    assert meta is not None
    assert meta.security_level == SecurityLevel.MODERATE
    assert meta.default_enabled is True


# --- Line-convention alignment with file_read windows (plan addendum 15-17,
#     tmp/file-read-offset-plan.md) ---


def test_replace_range_accepts_lf_old_text_on_crlf_file(tmp_path):
    path = tmp_path / "dos.txt"
    path.write_bytes(b"one\r\ntwo\r\nthree\r\nfour\r\n")

    # old_text as lifted from a file_read window (LF-normalized).
    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 2,
                "end_line": 3,
                "old_text": "two\nthree\n",
                "new_text": "TWO\nTHREE\n",
            }
        ],
    )

    assert result["ok"] is True
    # Splice is byte-honest and new_text lands in the file's newline style.
    assert path.read_bytes() == b"one\r\nTWO\r\nTHREE\r\nfour\r\n"


def test_replace_range_still_accepts_byte_exact_crlf_old_text(tmp_path):
    path = tmp_path / "dos.txt"
    path.write_bytes(b"one\r\ntwo\r\nthree\r\n")

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 2,
                "end_line": 2,
                "old_text": "two\r\n",
                "new_text": "TWO\n",
            }
        ],
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"one\r\nTWO\r\nthree\r\n"


def test_replace_range_content_mismatch_still_rejected_on_crlf(tmp_path):
    path = tmp_path / "dos.txt"
    original = b"one\r\ntwo\r\nthree\r\n"
    path.write_bytes(original)

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 2,
                "end_line": 2,
                "old_text": "not two\n",
                "new_text": "X\n",
            }
        ],
    )

    assert result["ok"] is False
    assert result["error"]["type"] == "range_context_mismatch"
    assert path.read_bytes() == original


def test_replace_range_line_numbers_split_on_lf_only(tmp_path):
    # A form feed is NOT a line break for grep -n, editors, or file_read's
    # windows; splitlines() treats it as one. Line 2 must be "b\x0cc".
    path = tmp_path / "feed.txt"
    path.write_bytes(b"a\nb\x0cc\nd\n")

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 2,
                "end_line": 2,
                "old_text": "b\x0cc\n",
                "new_text": "B\n",
            }
        ],
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"a\nB\nd\n"


def test_replace_range_edits_last_line_of_file_without_trailing_newline(tmp_path):
    path = tmp_path / "tail.txt"
    path.write_bytes(b"one\ntwo\nthree")

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 3,
                "end_line": 3,
                "old_text": "three",
                "new_text": "THREE",
            }
        ],
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"one\ntwo\nTHREE"


def test_replace_range_first_line_edit_preserves_untailed_last_line(tmp_path):
    path = tmp_path / "tail.txt"
    path.write_bytes(b"one\ntwo\nthree")

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 1,
                "end_line": 1,
                "old_text": "one\n",
                "new_text": "ONE\n",
            }
        ],
    )

    assert result["ok"] is True
    # The tail line, which has no trailing newline, must survive intact.
    assert path.read_bytes() == b"ONE\ntwo\nthree"


def test_replace_range_forgives_missing_eof_newline_only_at_eof(tmp_path):
    path = tmp_path / "tail.txt"
    path.write_bytes(b"one\ntwo\nthree")

    # The natural reconstruction from a numbered window appends "\n"; at EOF
    # that single difference is forgiven.
    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 3,
                "end_line": 3,
                "old_text": "three\n",
                "new_text": "THREE\n",
            }
        ],
    )
    assert result["ok"] is True
    assert path.read_bytes() == b"one\ntwo\nTHREE\n"

    # The same phantom newline on a NON-final range is still a mismatch.
    path.write_bytes(b"one\ntwo\nthree")
    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 1,
                "end_line": 1,
                "old_text": "one\n\n",
                "new_text": "X\n",
            }
        ],
    )
    assert result["ok"] is False
    assert result["error"]["type"] == "range_context_mismatch"


def test_replace_range_rejects_line_count_mismatch_on_bare_cr_content(tmp_path):
    # A bare \r is line CONTENT (not a break); old_text claiming it as a
    # break has the wrong line count and must not match (tolerance is
    # CRLF-vs-LF only).
    path = tmp_path / "cr.txt"
    original = b"a\rb\nsecond\n"
    path.write_bytes(original)

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 1,
                "end_line": 1,
                "old_text": "a\nb\n",
                "new_text": "Z\n",
            }
        ],
    )

    assert result["ok"] is False
    assert result["error"]["type"] == "range_context_mismatch"
    assert path.read_bytes() == original


def test_file_read_window_to_replace_range_round_trip_without_trailing_newline(
    tmp_path,
):
    from nymeria.tools.filesystem import file_read

    path = tmp_path / "tail.txt"
    path.write_bytes(b"alpha\nbeta\ngamma")

    shown, _ = file_read.func(str(path), offset=3)
    rows = [line.split("\t", 1) for line in shown.splitlines() if "\t" in line]
    old_text = "".join(f"{text}\n" for _, text in rows)  # natural reconstruction

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": int(rows[0][0]),
                "end_line": int(rows[-1][0]),
                "old_text": old_text,
                "new_text": "GAMMA\n",
            }
        ],
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"alpha\nbeta\nGAMMA\n"


def test_file_read_window_to_replace_range_round_trip_on_crlf(tmp_path):
    from nymeria.tools.filesystem import file_read

    path = tmp_path / "dos.txt"
    path.write_bytes(b"".join(b"line %d\r\n" % i for i in range(1, 6)))

    shown, _ = file_read.func(str(path), max_lines=2, offset=3)
    rows = [line.split("\t", 1) for line in shown.splitlines() if "\t" in line]
    old_text = "".join(f"{text}\n" for _, text in rows)

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": int(rows[0][0]),
                "end_line": int(rows[-1][0]),
                "old_text": old_text,
                "new_text": "REPLACED\n",
            }
        ],
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"line 1\r\nline 2\r\nREPLACED\r\nline 5\r\n"



# --- #114: a whole-line insert that lands on an existing line says so -------


def test_line_shaped_insert_after_without_the_newline_fuses_and_notes(tmp_path):
    """The splice is character-exact (unchanged), but the silent `ok: true`
    was the bug: the result now carries a fused_line note naming the recipe."""
    path = tmp_path / "lines.txt"
    path.write_text("line A\nline B\nline C\n", encoding="utf-8")

    result = _call(
        path, [{"operation": "insert_after", "old_text": "line B", "new_text": "line B2\n"}]
    )

    assert result["ok"] is True
    assert path.read_text(encoding="utf-8") == "line A\nline Bline B2\n\nline C\n"
    assert [n["edit_index"] for n in result["notes"]] == [0]
    note = result["notes"][0]
    assert note["type"] == "fused_line"
    assert note["message"].startswith("insert_after spliced new_text onto the end of the line before")
    assert "start new_text with a newline" in note["message"]


def test_insert_before_with_the_newline_at_the_wrong_end_fuses_and_notes(tmp_path):
    path = tmp_path / "lines.txt"
    path.write_text("line A\nline B\nline C\n", encoding="utf-8")

    result = _call(
        path, [{"operation": "insert_before", "old_text": "line B", "new_text": "\nline A2"}]
    )

    assert result["ok"] is True
    assert path.read_text(encoding="utf-8") == "line A\n\nline A2line B\nline C\n"
    note = result["notes"][0]
    assert note["type"] == "fused_line"
    assert note["message"].startswith("insert_before spliced new_text onto the start of the line after")
    assert "end new_text with a newline" in note["message"]


def test_the_recipe_forms_insert_whole_lines_silently(tmp_path):
    """Every documented whole-line form, including both file edges."""
    path = tmp_path / "lines.txt"
    path.write_text("line A\nline B\nline C\n", encoding="utf-8")

    result = _call(
        path,
        [
            {"operation": "insert_after", "old_text": "line B", "new_text": "\nline B2"},
            {"operation": "insert_before", "old_text": "line B\n", "new_text": "line A2\n"},
            {"operation": "insert_after", "old_text": "line C\n", "new_text": "line D\n"},
            {"operation": "insert_before", "old_text": "line A\n", "new_text": "line Z\n"},
            {"operation": "insert_after", "old_text": "line D", "new_text": "\nline E\n"},
        ],
    )

    assert result["ok"] is True
    assert path.read_text(encoding="utf-8") == (
        "line Z\nline A\nline A2\nline B\nline B2\nline C\nline D\nline E\n\n"
    )
    assert "notes" not in result


def test_inserts_that_continue_a_line_on_purpose_stay_silent(tmp_path):
    """Interior newlines are the normal append-then-continue shape (a JSON
    member, a block opener, a trailing comma or a comment marker against a
    multi-line anchor): correct edits, so no note that would invite a repair."""
    json_path = tmp_path / "data.json"
    json_path.write_text('{\n  "a": 1\n}\n', encoding="utf-8")
    code_path = tmp_path / "code.txt"
    code_path.write_text('if (x)\nnext\nxs = [\n    "a"\n]\nfoo()\nbar()\n', encoding="utf-8")

    json_result = _call(
        json_path, [{"operation": "insert_after", "old_text": '"a": 1', "new_text": ',\n  "b": 2'}]
    )
    code_result = _call(
        code_path,
        [
            {"operation": "insert_after", "old_text": "if (x)", "new_text": " {\n  go();\n}"},
            {"operation": "insert_after", "old_text": 'xs = [\n    "a"', "new_text": ","},
            {"operation": "insert_before", "old_text": "foo()\nbar()", "new_text": "# "},
        ],
    )

    assert json_result["ok"] is True and "notes" not in json_result
    assert json_path.read_text(encoding="utf-8") == '{\n  "a": 1,\n  "b": 2\n}\n'
    assert code_result["ok"] is True and "notes" not in code_result
    assert code_path.read_text(encoding="utf-8") == (
        'if (x) {\n  go();\n}\nnext\nxs = [\n    "a",\n]\n# foo()\nbar()\n'
    )


def test_mid_line_insert_that_splits_a_line_stays_silent(tmp_path):
    """A newline in new_text spliced MID-line is a deliberate line split, not
    a fused line: the note keys on the splice sitting at a line boundary."""
    path = tmp_path / "lines.txt"
    path.write_text("line A\nline B end\nline C more\nline D\n", encoding="utf-8")

    result = _call(
        path,
        [
            {"operation": "insert_after", "old_text": "line B", "new_text": ", split\n"},
            {"operation": "insert_before", "old_text": " more", "new_text": "\nnext"},
        ],
    )

    assert result["ok"] is True
    assert path.read_text(encoding="utf-8") == (
        "line A\nline B, split\n end\nline C\nnext more\nline D\n"
    )
    assert "notes" not in result


def test_insert_at_end_of_a_file_without_a_trailing_newline(tmp_path):
    """EOF counts as a line boundary: the recipe form appends a line silently
    and the wrong-end form fuses with a note (and neither indexes past the end)."""
    path = tmp_path / "lines.txt"
    path.write_text("line A\nline B", encoding="utf-8")

    silent = _call(
        path, [{"operation": "insert_after", "old_text": "line B", "new_text": "\nline C"}]
    )
    assert silent["ok"] is True and "notes" not in silent
    assert path.read_text(encoding="utf-8") == "line A\nline B\nline C"

    path.write_text("line A\nline B", encoding="utf-8")
    fused = _call(
        path, [{"operation": "insert_after", "old_text": "line B", "new_text": "line C\n"}]
    )
    assert fused["ok"] is True
    assert fused["notes"][0]["type"] == "fused_line"
    assert path.read_text(encoding="utf-8") == "line A\nline Bline C\n"

    # A blank line before an appended line is not a fuse (the left seam is a
    # newline, the right seam is EOF): silent.
    path.write_text("line A\nline B\n", encoding="utf-8")
    blank = _call(
        path, [{"operation": "insert_after", "old_text": "line B\n", "new_text": "\nline C"}]
    )
    assert blank["ok"] is True and "notes" not in blank
    assert path.read_text(encoding="utf-8") == "line A\nline B\n\nline C"

    # BOF is a line boundary too, even when the file's LAST character is not a
    # newline (a wrapped index must not read it as the left neighbour).
    path.write_text("line A\nline B", encoding="utf-8")
    bof = _call(
        path, [{"operation": "insert_before", "old_text": "line A", "new_text": "\nline Z"}]
    )
    assert bof["ok"] is True and bof["notes"][0]["type"] == "fused_line"
    assert path.read_text(encoding="utf-8") == "\nline Zline A\nline B"


def test_fused_line_note_follows_the_file_line_ending(tmp_path):
    """new_text newlines are normalized to the file's ending (CRLF, CR), so the
    recipe needs no knowledge of it, and the note fires on those files too."""
    path = tmp_path / "lines.txt"
    path.write_bytes(b"line A\r\nline B\r\nline C\r\n")

    fused = _call(
        path, [{"operation": "insert_after", "old_text": "line B", "new_text": "line B2\n"}]
    )
    assert fused["ok"] is True and fused["notes"][0]["type"] == "fused_line"
    assert path.read_bytes() == b"line A\r\nline Bline B2\r\n\r\nline C\r\n"

    path.write_bytes(b"line A\r\nline B\r\nline C\r\n")
    silent = _call(
        path, [{"operation": "insert_after", "old_text": "line B", "new_text": "\nline B2"}]
    )
    assert silent["ok"] is True and "notes" not in silent
    assert path.read_bytes() == b"line A\r\nline B\r\nline B2\r\nline C\r\n"

    cr_path = tmp_path / "classic_mac.txt"
    cr_path.write_bytes(b"a\rb\rc\r")
    cr_fused = _call(
        cr_path, [{"operation": "insert_after", "old_text": "b", "new_text": "b2\n"}]
    )
    assert cr_fused["ok"] is True and cr_fused["notes"][0]["type"] == "fused_line"
    assert cr_path.read_bytes() == b"a\rbb2\r\rc\r"


def test_dry_run_reports_the_fused_line_note_with_its_edit_index(tmp_path):
    path = tmp_path / "lines.txt"
    original = "line A\nline B\nline C\n"
    path.write_text(original, encoding="utf-8")

    result = _call(
        path,
        [
            {"operation": "replace", "old_text": "line A", "new_text": "line a"},
            {"operation": "insert_after", "old_text": "line C", "new_text": "line D\n"},
        ],
        dry_run=True,
    )

    assert result["ok"] is True and result["dry_run"] is True
    assert path.read_text(encoding="utf-8") == original
    assert [n["edit_index"] for n in result["notes"]] == [1]


def test_insert_descriptions_state_the_character_exact_splice():
    """The model-facing surfaces are the dev-chosen fix (option 1): every
    thread that binds file_edit reads them, kit or not. The recipe is per
    operation because the two splice at opposite ends of the match."""
    from nymeria.tools.file_edit import FileEditOperation

    fields = FileEditOperation.model_fields
    operation_desc = fields["operation"].description or ""
    new_text_desc = fields["new_text"].description or ""
    assert "exact match boundary" in operation_desc
    assert "start new_text with a newline" in operation_desc
    assert "end new_text with one" in operation_desc
    assert "no newline is added" in new_text_desc
    assert "fused_line" in file_edit.description
    assert "start new_text with a newline" in file_edit.description


# --- Line-ending lenient exact match (harness report 04) and the
#     replace_range final-break forgiveness (harness report 03) ---


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (
            {"operation": "replace", "old_text": "one\ntwo", "new_text": "ONE\nTWO"},
            b"ONE\r\nTWO\r\nthree\r\n",
        ),
        ({"operation": "delete", "old_text": "one\ntwo\n"}, b"three\r\n"),
        (
            {"operation": "insert_after", "old_text": "one\ntwo\n", "new_text": "1.5\n"},
            b"one\r\ntwo\r\n1.5\r\nthree\r\n",
        ),
        (
            {"operation": "insert_before", "old_text": "two\nthree", "new_text": "1.5\n"},
            b"one\r\n1.5\r\ntwo\r\nthree\r\n",
        ),
    ],
)
def test_multiline_lf_old_text_matches_a_crlf_file(tmp_path, edit, expected):
    path = tmp_path / "dos.txt"
    path.write_bytes(b"one\r\ntwo\r\nthree\r\n")

    result = _call(path, [edit])

    assert result["ok"] is True, result
    assert path.read_bytes() == expected


def test_crlf_old_text_matches_an_lf_file(tmp_path):
    path = tmp_path / "unix.txt"
    path.write_bytes(b"one\ntwo\nthree\n")

    result = _call(
        path, [{"operation": "replace", "old_text": "one\r\ntwo", "new_text": "X"}]
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"X\nthree\n"


def test_a_mixed_file_with_both_spellings_is_ambiguous(tmp_path):
    # The model cannot tell "a\r\nb" from "a\nb" in a file_read window, so
    # both count as matches and occurrence picks between them.
    path = tmp_path / "mixed.txt"
    path.write_bytes(b"a\r\nb\r\nc\r\na\nb\n")

    ambiguous = _call(
        path, [{"operation": "replace", "old_text": "a\nb", "new_text": "Z"}]
    )
    assert ambiguous["ok"] is False
    assert ambiguous["error"]["details"]["match_count"] == 2

    result = _call(
        path,
        [{"operation": "replace", "old_text": "a\nb", "new_text": "Z", "occurrence": 2}],
    )
    assert result["ok"] is True
    assert path.read_bytes() == b"a\r\nb\r\nc\r\nZ\n"


@pytest.mark.parametrize(
    ("edit", "expected"),
    [
        (
            {"operation": "replace", "old_text": "\ntwo", "new_text": "\nTWO"},
            b"one\r\nTWO\r\nthree\r\n",
        ),
        ({"operation": "delete", "old_text": "\ntwo"}, b"one\r\nthree\r\n"),
        (
            {"operation": "insert_before", "old_text": "\nthree", "new_text": "\n2.5"},
            b"one\r\ntwo\r\n2.5\r\nthree\r\n",
        ),
    ],
)
def test_an_anchor_starting_with_a_line_break_keeps_the_crlf_pair_whole(
    tmp_path, edit, expected
):
    path = tmp_path / "dos.txt"
    path.write_bytes(b"one\r\ntwo\r\nthree\r\n")

    result = _call(path, [edit])

    assert result["ok"] is True, result
    assert path.read_bytes() == expected


def test_crlf_region_of_an_lf_dominant_file_matches(tmp_path):
    path = tmp_path / "mixed.txt"
    path.write_bytes(b"a\nb\nc\nd\nx\r\ny\r\n")

    result = _call(
        path, [{"operation": "replace", "old_text": "x\ny", "new_text": "X\nY"}]
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"a\nb\nc\nd\nX\nY\r\n"


def test_a_span_with_mixed_breaks_matches(tmp_path):
    path = tmp_path / "mixed.txt"
    path.write_bytes(b"a\r\nb\nc\n")

    result = _call(path, [{"operation": "delete", "old_text": "a\nb\nc"}])

    assert result["ok"] is True
    assert path.read_bytes() == b"\n"


@pytest.mark.parametrize(
    ("original", "old_text"),
    [
        # A bare \r in the file is content: "a\nb" must not match "a\rb".
        (b"a\rb\r\nc\r\n", "a\nb"),
        # A bare \r in old_text is content: "a\rb" must not match "a\r\nb".
        (b"a\r\nb\r\n", "a\rb"),
        # ...nor borrow a CRLF's CR: "b\r" + break must not match "b\r\nc".
        (b"b\r\nc\r\n", "b\r\r\nc"),
    ],
)
def test_a_bare_cr_is_never_a_line_break(tmp_path, original, old_text):
    path = tmp_path / "cr.txt"
    path.write_bytes(original)

    result = _call(
        path, [{"operation": "replace", "old_text": old_text, "new_text": "x"}]
    )

    assert result["ok"] is False
    assert result["error"]["details"]["match_count"] == 0
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("original", "new_text", "expected"),
    [
        (b"line one\nline two\n", "line ONE", b"line ONE\nline two\n"),
        (b"line one\r\nline two\r\n", "line ONE", b"line ONE\r\nline two\r\n"),
        # new_text already carrying its break is not given a second one.
        (b"line one\nline two\n", "line ONE\n", b"line ONE\nline two\n"),
        # An empty new_text still deletes the whole line.
        (b"line one\nline two\n", "", b"line two\n"),
    ],
)
def test_replace_range_forgives_old_text_without_the_final_break(
    tmp_path, original, new_text, expected
):
    path = tmp_path / "range.txt"
    path.write_bytes(original)

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 1,
                "end_line": 1,
                "old_text": "line one",
                "new_text": new_text,
            }
        ],
    )

    assert result["ok"] is True, result
    assert path.read_bytes() == expected


def test_replace_range_multiline_without_final_break_keeps_it(tmp_path):
    path = tmp_path / "range.txt"
    path.write_bytes(b"a\nb\nc\nd\n")

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 2,
                "end_line": 3,
                "old_text": "b\nc",
                "new_text": "B\nC",
            }
        ],
    )

    assert result["ok"] is True
    assert path.read_bytes() == b"a\nB\nC\nd\n"


def test_replace_range_mismatch_reports_what_the_range_holds(tmp_path):
    path = tmp_path / "range.txt"
    original = b"line one\nline two\n"
    path.write_bytes(original)

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 1,
                "end_line": 1,
                "old_text": "line 1\n",
                "new_text": "x\n",
            }
        ],
    )

    assert result["ok"] is False
    assert result["error"]["type"] == "range_context_mismatch"
    assert result["error"]["details"]["range_text"] == "line one\n"
    assert path.read_bytes() == original


@pytest.mark.parametrize(
    ("original", "start", "end", "old_text"),
    [
        # Off-by-one range ending on a blank line: old_text already ends with
        # its break, so the missing one is NOT forgiven (the blank line would
        # have been deleted).
        (b"def f():\n    return 1\n\ndef g():\n", 2, 3, "    return 1\n"),
        (b"a\n\nb\n", 1, 2, "a\n"),
    ],
)
def test_replace_range_does_not_forgive_a_range_one_blank_line_too_long(
    tmp_path, original, start, end, old_text
):
    path = tmp_path / "range.txt"
    path.write_bytes(original)

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": start,
                "end_line": end,
                "old_text": old_text,
                "new_text": "changed\n",
            }
        ],
    )

    assert result["ok"] is False
    assert result["error"]["type"] == "range_context_mismatch"
    assert path.read_bytes() == original


def test_replace_range_mismatch_marks_a_truncated_range_text(tmp_path):
    from nymeria.tools.file_edit import _RANGE_TEXT_PREVIEW_CHARS

    path = tmp_path / "long.txt"
    long_line = "x" * (_RANGE_TEXT_PREVIEW_CHARS + 50)
    path.write_text(long_line + "\n", encoding="utf-8", newline="\n")

    result = _call(
        path,
        [
            {
                "operation": "replace_range",
                "start_line": 1,
                "end_line": 1,
                "old_text": "y\n",
                "new_text": "z\n",
            }
        ],
    )

    details = result["error"]["details"]
    assert len(details["range_text"]) == _RANGE_TEXT_PREVIEW_CHARS
    assert details["range_text_truncated"] is True

