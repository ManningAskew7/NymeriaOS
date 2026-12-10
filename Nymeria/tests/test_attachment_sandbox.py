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
# #674: Office extraction is bounded (a small upload can unpack into a very
# large parse) and survives the shapes real workbooks have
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


def _extract(tmp_path: Path, name: str, raw: bytes, mime: str) -> str | None:
    path = tmp_path / name
    path.write_bytes(raw)
    extracted, _pages = attachment_sandbox.extract_text(path, mime)
    return None if extracted is None else extracted.read_text(encoding="utf-8")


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
    assert b"XFD1048576" in __import__("zipfile").ZipFile(__import__("io").BytesIO(raw)).read(
        "xl/worksheets/sheet1.xml"
    )
    # Honouring the claim would read 16,384 cells per row and trip this cap.
    monkeypatch.setattr(attachment_sandbox, "_XLSX_MAX_CELLS", 100)

    text = _extract(tmp_path, "claim.xlsx", raw, _XLSX_MIME)

    assert text is not None
    assert "a,b" in text and "c,d" in text
    assert "Extraction stopped" not in text


def test_xlsx_extraction_stops_at_the_cell_cap_and_says_so(tmp_path: Path, monkeypatch):
    pytest.importorskip("openpyxl")

    def build(wb):
        for i in range(50):
            wb.active.append([f"row{i}", i])
        wb.create_sheet("Second").append(["never reached"])

    monkeypatch.setattr(attachment_sandbox, "_XLSX_MAX_CELLS", 20)

    text = _extract(tmp_path, "big.xlsx", _workbook_bytes(build), _XLSX_MIME)

    assert text is not None
    assert "row0,0" in text and "row9,9" in text
    assert "row10" not in text and "never reached" not in text
    assert text.splitlines()[-1].startswith("[Extraction stopped after 20 cells")


def test_docx_with_more_xml_than_the_limit_is_not_parsed(tmp_path: Path, monkeypatch):
    """A 95 KB .docx holding 20 MB of XML took 64 s and 390 MB to parse."""
    docx = pytest.importorskip("docx")
    import io

    doc = docx.Document()
    doc.add_paragraph("would be extracted")
    buf = io.BytesIO()
    doc.save(buf)
    opened = []
    monkeypatch.setattr(docx, "Document", lambda *a, **k: opened.append(a) or doc)
    monkeypatch.setattr(attachment_sandbox, "_DOCX_MAX_XML_BYTES", 64)

    text = _extract(tmp_path, "bomb.docx", buf.getvalue(), _DOCX_MIME)

    assert opened == []  # refused from the zip directory alone
    assert text is not None and text.startswith("[No text was extracted: the document holds")
    assert "would be extracted" not in text
    assert (tmp_path / "bomb.docx").exists()  # the original stays for the agent


def test_office_file_unpacking_past_the_ceiling_is_not_parsed(tmp_path: Path, monkeypatch):
    pytest.importorskip("openpyxl")
    monkeypatch.setattr(attachment_sandbox, "_OFFICE_MAX_UNCOMPRESSED_BYTES", 1024)

    text = _extract(
        tmp_path, "wide.xlsx", _workbook_bytes(lambda wb: wb.active.append(["x"])), _XLSX_MIME
    )

    assert text is not None and text.startswith("[No text was extracted: the file unpacks to")


def test_xlsx_extraction_releases_the_workbook_file(tmp_path: Path):
    """Read-only openpyxl keeps the file open until closed: one descriptor
    leaked per attachment until a collection happened to run."""
    pytest.importorskip("openpyxl")
    import gc
    import os

    raw = _workbook_bytes(lambda wb: wb.active.append(["x"]))
    fd_dir = "/proc/self/fd"
    if not os.path.isdir(fd_dir):
        pytest.skip("needs /proc to count open descriptors")
    gc.collect()
    gc.disable()
    try:
        before = len(os.listdir(fd_dir))
        for i in range(5):
            assert _extract(tmp_path, f"w{i}.xlsx", raw, _XLSX_MIME) is not None
        after = len(os.listdir(fd_dir))
    finally:
        gc.enable()
    assert after == before


@pytest.mark.parametrize(
    "mime, name", [("application/msword", "old.doc"), ("application/vnd.ms-excel", "old.xls")]
)
def test_legacy_office_formats_get_no_extraction_attempt(tmp_path: Path, mime, name):
    assert _extract(tmp_path, name, b"\xd0\xcf\x11\xe0legacy", mime) is None
