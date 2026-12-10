"""Unit tests for the per-thread attachment sandbox module."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from nymeria.core import attachment_sandbox


@pytest.fixture(autouse=True)
def _isolated_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Redirect the workspace root so tests don't write into /workspace."""
    monkeypatch.setenv("NYMERIA_WORKSPACE_DIR", str(tmp_path))
    return tmp_path


def _data_url(payload: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(payload).decode()}"


def test_resolve_unique_path_appends_friendly_suffix(tmp_path: Path):
    (tmp_path / "a.png").write_bytes(b"x")
    resolved = attachment_sandbox._resolve_unique_path(tmp_path, "a.png")
    assert resolved.name == "a_2.png"


def test_resolve_unique_path_caps_friendly_probe_then_random(tmp_path: Path):
    # Occupy the base name plus every friendly _2.._20 slot.
    (tmp_path / "a.png").write_bytes(b"x")
    for i in range(2, attachment_sandbox._MAX_FRIENDLY_SUFFIX + 1):
        (tmp_path / f"a_{i}.png").write_bytes(b"x")
    resolved = attachment_sandbox._resolve_unique_path(tmp_path, "a.png")
    # Must not run past the cap to a_21; falls back to a random suffix.
    assert resolved.name != f"a_{attachment_sandbox._MAX_FRIENDLY_SUFFIX + 1}.png"
    assert resolved.name.startswith("a_")
    assert resolved.suffix == ".png"
    assert not resolved.exists()


def test_get_thread_attachment_dir_creates_subtree(_isolated_workspace: Path):
    path = attachment_sandbox.get_thread_attachment_dir("thread-a")
    assert path.exists()
    assert path.is_dir()
    assert path.name == "attachments"
    assert path.parent.name == "thread-a"


def test_write_attachment_plain_text_round_trip(_isolated_workspace: Path):
    record = attachment_sandbox.write_attachment(
        "t1",
        {
            "file_type": "document",
            "data_url": _data_url(b"hello world\nline 2", "text/plain"),
            "mime_type": "text/plain",
            "file_name": "notes.txt",
        },
    )

    sandbox_path = Path(record.sandbox_path)
    assert sandbox_path.exists()
    assert sandbox_path.read_bytes() == b"hello world\nline 2"
    assert record.byte_size == 18
    assert record.original_name == "notes.txt"
    assert record.mime_type == "text/plain"
    assert record.extracted_text_path is not None
    assert Path(record.extracted_text_path).read_text() == "hello world\nline 2"
    meta_path = sandbox_path.with_suffix(sandbox_path.suffix + ".meta.json")
    meta = json.loads(meta_path.read_text())
    assert meta["sha256"] == record.sha256
    assert meta["original_name"] == "notes.txt"


def test_write_attachment_pdf_extracts_text(_isolated_workspace: Path):
    pypdf = pytest.importorskip("pypdf")
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pdf_path = _isolated_workspace / "src.pdf"
    with pdf_path.open("wb") as fh:
        writer.write(fh)

    pdf_bytes = pdf_path.read_bytes()
    record = attachment_sandbox.write_attachment(
        "t-pdf",
        {
            "file_type": "document",
            "data_url": _data_url(pdf_bytes, "application/pdf"),
            "mime_type": "application/pdf",
            "file_name": "blank.pdf",
        },
    )

    assert record.pages == 1
    assert record.extracted_text_path is not None
    text_path = Path(record.extracted_text_path)
    assert text_path.exists()
    # Blank page text is empty per pypdf; the extractor still writes a sibling.
    assert "Page 1" in text_path.read_text()
    _ = pypdf  # silence unused-import warning


def test_write_attachment_dedup_collision(_isolated_workspace: Path):
    file_data = {
        "file_type": "document",
        "data_url": _data_url(b"first", "text/plain"),
        "mime_type": "text/plain",
        "file_name": "dup.txt",
    }
    r1 = attachment_sandbox.write_attachment("t1", file_data)
    file_data2 = {**file_data, "data_url": _data_url(b"second", "text/plain")}
    r2 = attachment_sandbox.write_attachment("t1", file_data2)

    assert r1.sandbox_path != r2.sandbox_path
    assert Path(r1.sandbox_path).read_bytes() == b"first"
    assert Path(r2.sandbox_path).read_bytes() == b"second"
    # Second write should land at <stem>_2.<suffix> per dedup rule.
    assert Path(r2.sandbox_path).name == "dup_2.txt"


def test_write_attachment_sanitizes_filename(_isolated_workspace: Path):
    record = attachment_sandbox.write_attachment(
        "t1",
        {
            "file_type": "document",
            "data_url": _data_url(b"x", "text/plain"),
            "mime_type": "text/plain",
            "file_name": "../../etc/passwd",
        },
    )

    sandbox_path = Path(record.sandbox_path)
    assert sandbox_path.parent.name == "attachments"
    assert ".." not in sandbox_path.name
    assert sandbox_path.is_relative_to(_isolated_workspace)


def test_write_attachment_rejects_oversize(_isolated_workspace: Path):
    huge = b"x" * 100
    with pytest.raises(ValueError, match="exceeds sandbox ceiling"):
        attachment_sandbox.write_attachment(
            "t1",
            {
                "file_type": "document",
                "data_url": _data_url(huge, "text/plain"),
                "mime_type": "text/plain",
                "file_name": "big.txt",
            },
            max_bytes=10,
        )


def test_write_attachment_rejects_empty_payload(_isolated_workspace: Path):
    with pytest.raises(ValueError, match="Empty attachment payload"):
        attachment_sandbox.write_attachment(
            "t1",
            {
                "file_type": "document",
                "data_url": "",
                "mime_type": "text/plain",
                "file_name": "empty.txt",
            },
        )


def test_cleanup_thread_attachments_removes_subtree(_isolated_workspace: Path):
    attachment_sandbox.write_attachment(
        "t-cleanup",
        {
            "file_type": "document",
            "data_url": _data_url(b"hello", "text/plain"),
            "mime_type": "text/plain",
            "file_name": "a.txt",
        },
    )
    base = _isolated_workspace / "threads" / "t-cleanup"
    assert base.exists()
    # Original + .txt sibling + .meta.json = 3 files.
    removed = attachment_sandbox.cleanup_thread_attachments("t-cleanup")
    assert removed == 3
    assert not base.exists()


def test_cleanup_thread_attachments_idempotent(_isolated_workspace: Path):
    # Never-written thread returns 0 without raising.
    assert attachment_sandbox.cleanup_thread_attachments("never-existed") == 0


def test_build_attachment_preamble_includes_paths(_isolated_workspace: Path):
    r = attachment_sandbox.write_attachment(
        "t-preamble",
        {
            "file_type": "document",
            "data_url": _data_url(b"hello", "text/plain"),
            "mime_type": "text/plain",
            "file_name": "readme.txt",
        },
    )
    preamble = attachment_sandbox.build_attachment_preamble([r])

    assert "readme.txt" in preamble
    assert "file_read" in preamble
    assert r.sandbox_path in preamble
    assert r.extracted_text_path in preamble


def test_find_attachment_by_id_round_trips(_isolated_workspace: Path):
    record = attachment_sandbox.write_attachment(
        "t-find",
        {
            "file_type": "document",
            "data_url": _data_url(b"abc", "text/plain"),
            "mime_type": "text/plain",
            "file_name": "x.txt",
        },
    )
    found = attachment_sandbox.find_attachment_by_id("t-find", record.id)
    assert found is not None
    assert found.id == record.id
    assert found.original_name == "x.txt"
    assert found.sandbox_path == record.sandbox_path
    assert found.byte_size == 3


def test_find_attachment_by_id_returns_none_for_unknown(_isolated_workspace: Path):
    attachment_sandbox.write_attachment(
        "t-find",
        {
            "file_type": "document",
            "data_url": _data_url(b"abc", "text/plain"),
            "mime_type": "text/plain",
            "file_name": "x.txt",
        },
    )
    assert attachment_sandbox.find_attachment_by_id("t-find", "does-not-exist") is None
    # And no dir at all also returns None (idempotent).
    assert attachment_sandbox.find_attachment_by_id("never-existed", "any") is None


def test_to_history_dict_excludes_bytes(_isolated_workspace: Path):
    r = attachment_sandbox.write_attachment(
        "t-history",
        {
            "file_type": "document",
            "data_url": _data_url(b"hi", "text/plain"),
            "mime_type": "text/plain",
            "file_name": "x.txt",
        },
    )
    payload = r.to_history_dict()

    assert payload["type"] == "document"
    assert payload["name"] == "x.txt"
    assert payload["size"] == 2
    assert payload["sandbox_path"] == r.sandbox_path
    assert "data_url" not in payload


# --------------------------------------------------------------------------- #
# Persistent user-attached images
# --------------------------------------------------------------------------- #

def test_prompt_attached_images_dir_layout(_isolated_workspace: Path):
    path = attachment_sandbox.prompt_attached_images_dir("alice")
    assert path.exists()
    assert path == _isolated_workspace / "images" / "prompt-attached" / "alice"


def test_persist_prompt_attached_image_writes_with_original_stem(_isolated_workspace: Path):
    saved = attachment_sandbox.persist_prompt_attached_image(
        "alice",
        data_url=_data_url(b"png-bytes-1", "image/png"),
        file_name="receipt.png",
        mime_type="image/png",
    )
    assert saved is not None
    assert saved.parent == _isolated_workspace / "images" / "prompt-attached" / "alice"
    assert saved.name.startswith("receipt-")
    assert saved.suffix == ".png"
    assert saved.read_bytes() == b"png-bytes-1"


def test_persist_prompt_attached_image_dedups_identical_bytes(_isolated_workspace: Path):
    first = attachment_sandbox.persist_prompt_attached_image(
        "bob", data_url=_data_url(b"same", "image/png"), file_name="a.png"
    )
    second = attachment_sandbox.persist_prompt_attached_image(
        "bob", data_url=_data_url(b"same", "image/png"), file_name="a.png"
    )
    different = attachment_sandbox.persist_prompt_attached_image(
        "bob", data_url=_data_url(b"other", "image/png"), file_name="a.png"
    )
    assert first == second  # same content hash -> same path
    assert different != first


def test_persist_prompt_attached_image_bad_data_url_returns_none(_isolated_workspace: Path):
    assert attachment_sandbox.persist_prompt_attached_image(
        "alice", data_url="not-a-data-url", file_name="x.png"
    ) is None


def test_build_attached_image_note_single_and_multiple():
    one = attachment_sandbox.build_attached_image_note(["/ws/images/prompt-attached/u/a-1.png"])
    assert "do NOT re-read" in one
    assert "/ws/images/prompt-attached/u/a-1.png" in one
    assert "workspace/images/" in one

    many = attachment_sandbox.build_attached_image_note(["/ws/a.png", "/ws/b.png"])
    assert "/ws/a.png" in many and "/ws/b.png" in many

    assert attachment_sandbox.build_attached_image_note([]) == ""



# --- font-garbled text layers (harness report 2026-11-03) ----------------------

_SOUP = "ô õ ö ÷ ø ÷ ù ú ûü ý þ õ ø ÿ ú - O B 3 ÷"
_ICELANDIC = (
    "Þetta er íslensk setning með þ og ð, og hún er nokkuð löng svo að hún sé raunhæf. "
    "Ég vona að þú skiljir þetta mæta vel, þó að það sé á íslensku. Þú ert æðisleg og "
    "ég á ekki orð yfir því hve vel þú stóðst þig í dag. "
)


@pytest.mark.parametrize(
    "text",
    [
        " ".join([_SOUP] * 3),
        "ACME PTY LTD Purchase Order " + " ".join([_SOUP] * 3),
        "\ue001\ue002 \ue003 \ufffd \ue004 " * 8,
        "\ufffd \ufffd\ufffd \ufffd " * 8,
        "\x01 \x02 \x03\x04 \x05 " * 6,
        # Soup that happens to hold the diameter letters is still soup: only
        # a number straight after one excuses it.
        "ø ö Ø õ ø ô Ø þ " * 4,
    ],
    ids=[
        "soup", "soup-under-a-clean-header", "private-use-and-replacement",
        "replacement-chars-alone", "control-chars-alone", "diameter-letters-in-soup",
    ],
)
def test_glyph_soup_reads_as_garbled(text):
    assert attachment_sandbox.pdf_page_looks_garbled(text)


@pytest.mark.parametrize(
    "text",
    [
        _ICELANDIC,
        "Bonjour, voici le bon de commande révisé. Quantité: 4, prix unitaire 12,50 €. "
        "Livraison prévue à Brisbane après vérification. Merci de confirmer à réception.",
        "Größe Menge Preis Ä Ö Ü ß 12 4 5,00 € Straße Übergabe ändern Prüfung " * 3,
        "Tolerance ± 0.5 mm, angle 45° × 2, ratio ½ ¼ ¾ µm ° ± × ÷ ² ³ © ® ¶ § · » « ¿ ¡",
        "5° 7° 9° 11° 13° " * 20,
        "x ± y × z ÷ 2 ° 45 ² ³ µ " * 10,
        "Vi bor på en ö i skärgården och åker båt till fastlandet varje dag. " * 4,
        "Привет, это русский текст о заказе на поставку. 日本語のテキストも含みます。" * 3,
        "1\u00a02\u00a03\u00a04 5\u00a06 \u00a0 " * 30,  # numbers split by NBSP
        "ô õ ö ÷ ø",  # too short to judge
        "",
        # The samples above are short enough for the 20-suspect floor alone to
        # clear them. These are page-sized, so each rests on the rule it names.
        _ICELANDIC * 12,  # 150+ standalone accented words, a small share of the page
        "été épée créée répété préféré décédé " * 8,  # dense accents, all inside words
        "2 × 3 ÷ 4   6 ÷ 2 × 5   " * 12,  # a worksheet: × ÷ are operators
        "Ø6 Ø8 Ø10 Ø12 Ø16 Ø20 " * 6,  # a parts table: the diameter sign
        "\n".join(f"Ø {n}" for n in range(1, 41)),  # the same, as a column
        "5 \t 7 \r\n 9 \t 11 \r\n " * 20,  # tabs and newlines are layout, not garble
    ],
    ids=[
        "icelandic", "french", "german-table", "symbol-line", "temperature-table",
        "tolerance-table", "swedish", "cyrillic-cjk", "nbsp-numbers", "short", "empty",
        "icelandic-page", "accents-inside-words-page", "arithmetic-page",
        "diameter-table", "diameter-column", "tabs-and-newlines",
    ],
)
def test_real_text_in_any_language_is_not_garbled(text):
    assert not attachment_sandbox.pdf_page_looks_garbled(text)


def test_format_pdf_pages_replaces_only_the_garbled_page():
    out = attachment_sandbox.format_pdf_pages(["PART-123 qty 4", " ".join([_SOUP] * 3), ""])

    assert out == (
        "--- Page 1 ---\nPART-123 qty 4\n\n"
        f"--- Page 2 ---\n{attachment_sandbox.GARBLED_PAGE_NOTE}\n\n"
        "--- Page 3 ---\n\n"
    )


# ---------------------------------------------------------------------------
# #674: Office extraction runs in a limited child process, and the
# extractors themselves stay bounded on the shapes real and hostile files have
# ---------------------------------------------------------------------------

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _workbook_bytes(build) -> bytes:
    import io

    from openpyxl import Workbook

    wb = Workbook()
    build(wb)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _document_bytes(build) -> bytes:
    import io

    from docx import Document

    doc = Document()
    build(doc)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _rewrite_zip_member(raw: bytes, name: str, rewrite) -> bytes:
    import io
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(
        out, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == name:
                data = rewrite(data)
            dst.writestr(item.filename, data)
    return out.getvalue()


def _sheet_xml(raw: bytes) -> bytes:
    import io
    import zipfile

    return zipfile.ZipFile(io.BytesIO(raw)).read("xl/worksheets/sheet1.xml")


def _extract(tmp_path: Path, name: str, raw: bytes, mime: str) -> str | None:
    """Through the real door: ``extract_text``, child process included."""
    path = tmp_path / name
    path.write_bytes(raw)
    extracted, _pages = attachment_sandbox.extract_text(path, mime)
    return None if extracted is None else extracted.read_text(encoding="utf-8")


def _extract_in_process(tmp_path: Path, name: str, raw: bytes, mime: str) -> str:
    """The extractor itself, in this process, so a test can shrink its limits."""
    path = tmp_path / name
    path.write_bytes(raw)
    out = tmp_path / (name + ".txt")
    attachment_sandbox._OFFICE_EXTRACTORS[mime](path, out)
    return out.read_text(encoding="utf-8")


# --- the child process -------------------------------------------------------


def test_office_files_are_extracted_through_the_child_process(tmp_path: Path, monkeypatch):
    pytest.importorskip("openpyxl")
    pytest.importorskip("docx")
    # Prove the parse did not happen in THIS process: its extractors are gone.
    def never(*_args):
        raise AssertionError("an Office file was parsed inside the server process")

    monkeypatch.setattr(attachment_sandbox, "_extract_xlsx", never)
    monkeypatch.setattr(attachment_sandbox, "_extract_docx", never)
    monkeypatch.setattr(
        attachment_sandbox, "_OFFICE_EXTRACTORS", {_XLSX_MIME: never, _DOCX_MIME: never}
    )

    sheet = _extract(
        tmp_path, "b.xlsx", _workbook_bytes(lambda wb: wb.active.append(["rent", 1200])), _XLSX_MIME
    )
    letter = _extract(
        tmp_path,
        "l.docx",
        _document_bytes(lambda doc: doc.add_paragraph("Quarterly summary")),
        _DOCX_MIME,
    )

    assert sheet is not None and "rent,1200" in sheet
    assert letter is not None and "Quarterly summary" in letter


def test_an_extraction_that_outruns_its_time_leaves_a_note_and_no_partial_text(
    tmp_path: Path, monkeypatch
):
    pytest.importorskip("openpyxl")
    monkeypatch.setattr(attachment_sandbox, "_EXTRACT_CHILD_WALL_SECONDS", 0.001)

    text = _extract(
        tmp_path, "slow.xlsx", _workbook_bytes(lambda wb: wb.active.append(["x"])), _XLSX_MIME
    )

    assert text is not None
    assert text.startswith("[No text was extracted: reading it needed more time or memory")
    assert (tmp_path / "slow.xlsx").exists()  # the original stays for the agent


def test_the_child_caps_its_own_cpu_memory_and_output(tmp_path: Path):
    """The limits are what bound a parser on a hostile file; a child that
    starts without them is the server's memory and a worker thread, gone."""
    resource = pytest.importorskip("resource")
    import subprocess
    import sys

    probe = (
        "import importlib.util, resource, sys\n"
        "spec = importlib.util.spec_from_file_location('sandbox_child', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "sys.modules['sandbox_child'] = module\n"
        "spec.loader.exec_module(module)\n"
        "module._apply_extraction_child_limits()\n"
        "print(resource.getrlimit(resource.RLIMIT_CPU)[0],"
        " resource.getrlimit(resource.RLIMIT_AS)[0],"
        " resource.getrlimit(resource.RLIMIT_FSIZE)[0])\n"
    )
    result = subprocess.run(  # env-gate: full-copy - a test probe of our own module, no secrets in the suite env
        [sys.executable, "-P", "-c", probe, attachment_sandbox.__file__],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert [int(value) for value in result.stdout.split()] == [
        attachment_sandbox._EXTRACT_CHILD_CPU_SECONDS,
        attachment_sandbox._EXTRACT_CHILD_MEMORY_BYTES,
        attachment_sandbox._EXTRACT_CHILD_OUTPUT_BYTES,
    ]
    _ = resource


@pytest.mark.parametrize("mime, name", [(_XLSX_MIME, "locked.xlsx"), (_DOCX_MIME, "locked.docx")])
def test_a_file_that_is_not_a_zip_package_gets_a_note_saying_so(tmp_path: Path, mime, name):
    """A password-protected workbook is an OLE file, not a zip: common, and
    it used to end with no text and no reason."""
    text = _extract(tmp_path, name, b"\xd0\xcf\x11\xe0 encrypted package", mime)

    assert text is not None
    assert text.startswith("[No text was extracted: it is not a readable")
    assert "password-protected" in text


@pytest.mark.parametrize(
    "mime, name", [("application/msword", "old.doc"), ("application/vnd.ms-excel", "old.xls")]
)
def test_legacy_office_formats_are_never_handed_to_an_extractor(
    tmp_path: Path, monkeypatch, mime, name
):
    started = []
    monkeypatch.setattr(
        attachment_sandbox, "_extract_office_isolated", lambda *a: started.append(a) or (None, None)
    )

    assert _extract(tmp_path, name, b"\xd0\xcf\x11\xe0legacy", mime) is None
    assert started == []


# --- the workbook extractor ---------------------------------------------------


def test_xlsx_with_a_chart_sheet_still_extracts_its_worksheets(tmp_path: Path):
    """A chart sheet has no rows; reaching it by name raised and cost the
    whole workbook its text."""
    pytest.importorskip("openpyxl")

    def build(wb):
        ws = wb.active
        ws.title = "Budget"
        ws.append(["rent", 1200])
        from openpyxl.chart import BarChart, Reference

        chart = BarChart()
        chart.add_data(Reference(ws, min_col=2, min_row=1, max_row=1))
        wb.create_chartsheet("Chart1").add_chart(chart)
        wb.create_sheet("After").append(["after the chart"])

    text = _extract(tmp_path, "c.xlsx", _workbook_bytes(build), _XLSX_MIME)

    assert text is not None
    assert "--- Sheet: Budget ---" in text and "rent,1200" in text
    assert "--- Sheet: After ---" in text and "after the chart" in text


def test_xlsx_declaring_a_huge_range_reads_only_the_cells_it_has(tmp_path: Path, monkeypatch):
    """The declared dimensions are a claim: a tiny file can say
    A1:XFD1048576, and read-only openpyxl then pads every row to 16,384
    cells. With the claim ignored the two real rows are the whole read."""
    pytest.importorskip("openpyxl")

    def build(wb):
        wb.active.append(["a", "b"])
        wb.active.append(["c", "d"])

    raw = _rewrite_zip_member(
        _workbook_bytes(build),
        "xl/worksheets/sheet1.xml",
        lambda xml: xml.replace(b'<dimension ref="A1:B2"', b'<dimension ref="A1:XFD1048576"'),
    )
    assert b"XFD1048576" in _sheet_xml(raw)
    # Honouring the claim would read 16,384 cells per row and trip this cap.
    monkeypatch.setattr(attachment_sandbox, "_XLSX_MAX_CELLS", 100)

    text = _extract_in_process(tmp_path, "claim.xlsx", raw, _XLSX_MIME)

    assert "a,b" in text and "c,d" in text
    assert "Extraction stopped" not in text


def test_xlsx_extraction_stops_at_the_cell_cap_and_says_so(tmp_path: Path, monkeypatch):
    pytest.importorskip("openpyxl")

    def build(wb):
        for i in range(50):
            wb.active.append([f"row{i}", i])
        wb.create_sheet("Second").append(["never reached"])

    monkeypatch.setattr(attachment_sandbox, "_XLSX_MAX_CELLS", 20)

    text = _extract_in_process(tmp_path, "big.xlsx", _workbook_bytes(build), _XLSX_MIME)

    assert "row0,0" in text and "row9,9" in text
    assert "row10" not in text and "never reached" not in text
    assert text.splitlines()[-1].startswith("[Extraction stopped after 20 cells")


def test_xlsx_row_numbered_far_down_the_sheet_counts_against_the_cap(
    tmp_path: Path, monkeypatch
):
    """openpyxl yields an EMPTY row for every row number a sheet skips. A
    single row numbered two billion was twenty minutes of steps holding no
    cell, none of which the cell cap counted."""
    pytest.importorskip("openpyxl")
    raw = _rewrite_zip_member(
        _workbook_bytes(lambda wb: wb.active.append(["far"])),
        "xl/worksheets/sheet1.xml",
        lambda xml: xml.replace(b'<row r="1"', b'<row r="900000"').replace(b'r="A1"', b'r="A900000"'),
    )
    assert b'<row r="900000"' in _sheet_xml(raw)
    monkeypatch.setattr(attachment_sandbox, "_XLSX_MAX_CELLS", 1000)

    text = _extract_in_process(tmp_path, "gap.xlsx", raw, _XLSX_MIME)

    assert "far" not in text  # 899,999 skipped rows spent the budget first
    assert text.splitlines()[-1].startswith("[Extraction stopped after 1,000 cells")


def test_office_text_stops_at_its_character_budget(tmp_path: Path, monkeypatch):
    """One long shared string referenced by thousands of cells turned a 2 KB
    workbook into 500 MB of text and 1.4 GB of memory."""
    pytest.importorskip("openpyxl")

    def build(wb):
        for _ in range(40):
            wb.active.append(["A" * 100])

    monkeypatch.setattr(attachment_sandbox, "_OFFICE_MAX_TEXT_CHARS", 1000)

    text = _extract_in_process(tmp_path, "fat.xlsx", _workbook_bytes(build), _XLSX_MIME)

    assert len(text) < 1300
    assert text.splitlines()[-1].startswith("[Extraction stopped after 1,000 characters")


def test_xlsx_cell_text_is_clipped_to_excels_own_cell_limit(tmp_path: Path, monkeypatch):
    pytest.importorskip("openpyxl")
    monkeypatch.setattr(attachment_sandbox, "_XLSX_MAX_CELL_CHARS", 10)

    text = _extract_in_process(
        tmp_path,
        "long.xlsx",
        _workbook_bytes(lambda wb: wb.active.append(["B" * 50, "ok"])),
        _XLSX_MIME,
    )

    assert "B" * 10 + ",ok" in text and "B" * 11 not in text


def test_xlsx_extraction_releases_the_workbook_file(tmp_path: Path):
    """Read-only openpyxl keeps the file open until closed: one descriptor
    leaked per attachment until a collection happened to run."""
    pytest.importorskip("openpyxl")
    import gc
    import os

    fd_dir = "/proc/self/fd"
    if not os.path.isdir(fd_dir):
        pytest.skip("needs /proc to see open descriptors")
    raw = _workbook_bytes(lambda wb: wb.active.append(["x"]))

    def open_workbooks() -> list[str]:
        targets = []
        for fd in os.listdir(fd_dir):
            try:
                targets.append(os.readlink(os.path.join(fd_dir, fd)))
            except OSError:
                continue
        return [t for t in targets if str(tmp_path) in t and t.endswith(".xlsx")]

    gc.collect()
    gc.disable()
    try:
        for i in range(3):
            _extract_in_process(tmp_path, f"w{i}.xlsx", raw, _XLSX_MIME)
        still_open = open_workbooks()
    finally:
        gc.enable()
    assert still_open == []


def test_workbook_over_the_shared_string_limit_is_not_parsed(tmp_path: Path, monkeypatch):
    pytest.importorskip("openpyxl")
    import io
    import zipfile

    buf = io.BytesIO(_workbook_bytes(lambda wb: wb.active.append(["x"])))
    with zipfile.ZipFile(buf, "a", zipfile.ZIP_DEFLATED) as package:
        package.writestr("xl/sharedStrings.xml", b"<sst>" + b"A" * 200 + b"</sst>")
    monkeypatch.setattr(attachment_sandbox, "_XLSX_MAX_SHARED_STRINGS_BYTES", 16)

    text = _extract_in_process(tmp_path, "strings.xlsx", buf.getvalue(), _XLSX_MIME)

    assert text.startswith("[No text was extracted: the workbook's text table is")


def test_office_file_unpacking_past_the_ceiling_is_not_parsed(tmp_path: Path, monkeypatch):
    pytest.importorskip("openpyxl")
    monkeypatch.setattr(attachment_sandbox, "_OFFICE_MAX_UNCOMPRESSED_BYTES", 1024)

    text = _extract_in_process(
        tmp_path, "wide.xlsx", _workbook_bytes(lambda wb: wb.active.append(["x"])), _XLSX_MIME
    )

    assert text.startswith("[No text was extracted: the file unpacks to")


# --- the Word extractor ---------------------------------------------------------


def test_docx_with_more_xml_than_the_limit_is_not_parsed(tmp_path: Path, monkeypatch):
    """A 95 KB .docx holding 20 MB of XML took 64 s and 390 MB to parse."""
    docx = pytest.importorskip("docx")
    raw = _document_bytes(lambda doc: doc.add_paragraph("would be extracted"))
    opened = []
    monkeypatch.setattr(docx, "Document", lambda *a, **k: opened.append(a))
    monkeypatch.setattr(attachment_sandbox, "_DOCX_MAX_XML_BYTES", 64)

    text = _extract_in_process(tmp_path, "bomb.docx", raw, _DOCX_MIME)

    assert opened == []  # refused from the zip directory alone
    assert text.startswith("[No text was extracted: the document holds")
    assert "would be extracted" not in text


def test_docx_text_keeps_document_order_and_reads_tables(tmp_path: Path):
    pytest.importorskip("docx")

    def build(doc):
        doc.add_paragraph("before the table")
        table = doc.add_table(rows=2, cols=2)
        table.rows[0].cells[0].text = "north"
        table.rows[0].cells[1].text = "42"
        table.rows[1].cells[0].text = "south"
        table.rows[1].cells[1].text = "17"
        doc.add_paragraph("after the table")

    text = _extract_in_process(tmp_path, "t.docx", _document_bytes(build), _DOCX_MIME)

    assert text.splitlines() == ["before the table", "north | 42", "south | 17", "after the table"]


def test_docx_cell_spanning_a_million_columns_is_read_once(tmp_path: Path):
    """python-docx's ``row.cells`` repeats a cell once per column it claims
    to span: a 34 KB file with gridSpan=1000000 took 69 s."""
    pytest.importorskip("docx")
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    def build(doc):
        table = doc.add_table(rows=1, cols=2)
        table.rows[0].cells[0].text = "wide"
        table.rows[0].cells[1].text = "narrow"
        span = OxmlElement("w:gridSpan")
        span.set(qn("w:val"), "1000000")
        table.rows[0].cells[0]._tc.get_or_add_tcPr().append(span)

    text = _extract_in_process(tmp_path, "span.docx", _document_bytes(build), _DOCX_MIME)

    assert text.splitlines() == ["wide | narrow"]


def test_docx_tall_vertical_merge_keeps_its_text(tmp_path: Path):
    """Vertical merges were resolved recursively: a merged column 1,200 rows
    tall, which honest documents have, hit RecursionError and lost every
    word of the document."""
    pytest.importorskip("docx")
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    rows = 1300

    def build(doc):
        table = doc.add_table(rows=rows, cols=2)
        for index, row in enumerate(table.rows):
            first, second = row._tr.tc_lst
            merge = OxmlElement("w:vMerge")
            if index == 0:
                merge.set(qn("w:val"), "restart")
            first.get_or_add_tcPr().append(merge)
            if index in (0, rows - 1):
                second.add_p().add_r().add_t(f"label-{index}")

    text = _extract_in_process(tmp_path, "tall.docx", _document_bytes(build), _DOCX_MIME)

    assert "label-0" in text and f"label-{rows - 1}" in text


# --- concurrent uploads of one name --------------------------------------------


def test_two_uploads_of_one_name_never_share_a_file(_isolated_workspace: Path, monkeypatch):
    """Both prompts resolved the same free name and the second write replaced
    the first prompt's bytes under it (the work now runs in worker threads)."""
    real_resolve = attachment_sandbox._resolve_unique_path
    raced = []

    def resolve_then_lose_the_race(directory, filename):
        target = real_resolve(directory, filename)
        if not raced:
            raced.append(target)
            target.write_bytes(b"the other prompt's file")  # it got there first
        return target

    monkeypatch.setattr(attachment_sandbox, "_resolve_unique_path", resolve_then_lose_the_race)

    record = attachment_sandbox.write_attachment(
        "t-race",
        {
            "file_type": "document",
            "data_url": _data_url(b"mine", "text/plain"),
            "mime_type": "text/plain",
            "file_name": "report.txt",
        },
    )

    assert raced[0].read_bytes() == b"the other prompt's file"
    assert Path(record.sandbox_path) != raced[0]
    assert Path(record.sandbox_path).read_bytes() == b"mine"
