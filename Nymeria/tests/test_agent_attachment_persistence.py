"""The chat/astream attachment hook persists images and notes their path."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest

from nymeria.core.agent import NymeriaAgent


def _data_url(payload: bytes, mime: str = "image/png") -> str:
    return f"data:{mime};base64,{base64.b64encode(payload).decode()}"


@pytest.fixture(autouse=True)
def _workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("NYMERIA_WORKSPACE_DIR", str(tmp_path))
    return tmp_path


def _sandbox(message, images):
    # The method does not use ``self``; call it unbound with a dummy receiver.
    return NymeriaAgent._sandbox_pending_attachments(
        SimpleNamespace(), "thread-x", "alice", message, None, images
    )


def test_image_attachment_is_persisted_and_noted(_workspace: Path):
    images = [{"data_url": _data_url(b"png-bytes"), "mime_type": "image/png", "file_name": "shot.png"}]

    message, image_attachments, sandbox_records, error = _sandbox("hello", images)

    assert error is None
    assert len(image_attachments) == 1  # still sent inline this turn
    assert sandbox_records == []
    # The image is persisted to the per-user images dir.
    saved = list((_workspace / "images" / "prompt-attached" / "alice").glob("shot-*.png"))
    assert len(saved) == 1
    assert saved[0].read_bytes() == b"png-bytes"
    # The path note is prepended to the message, ahead of the user's text.
    assert message.startswith("[Attached image saved to")
    assert "do NOT re-read" in message
    assert message.rstrip().endswith("hello")


def test_no_attachments_leaves_message_unchanged(_workspace: Path):
    message, image_attachments, sandbox_records, error = _sandbox("just text", None)
    assert message == "just text"
    assert image_attachments == []
    assert error is None


def _real_png(width: int, height: int) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (1, 2, 3)).save(buf, format="PNG")
    return buf.getvalue()


def test_image_attachment_stamped_with_path_and_dims(_workspace: Path):
    images = [
        {"data_url": _data_url(_real_png(64, 48)), "mime_type": "image/png", "file_name": "pic.png"}
    ]
    _message, image_attachments, _records, error = _sandbox("hi", images)

    assert error is None
    att = image_attachments[0]
    # Reference-ready rails for the image window: disk path + dimensions.
    assert att["workspace_path"].endswith(".png")
    assert Path(att["workspace_path"]).is_file()
    assert att["width"] == 64
    assert att["height"] == 48


# ---------------------------------------------------------------------------
# #674: Office documents are sandboxed and extracted, whatever the client
# declared (every surface used to refuse them before they got here)
# ---------------------------------------------------------------------------


def _xlsx_bytes() -> bytes:
    import io

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws.append(["item", "cost"])
    ws.append(["rent", 1200])
    wb.create_sheet("Notes").append(["second sheet marker"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _docx_bytes() -> bytes:
    import io

    from docx import Document

    doc = Document()
    doc.add_paragraph("Quarterly summary paragraph")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "north"
    table.rows[0].cells[1].text = "42"
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _sandbox_attachments(message, attachments):
    return NymeriaAgent._sandbox_pending_attachments(
        SimpleNamespace(), "thread-x", "alice", message, attachments, None
    )


@pytest.mark.parametrize(
    "declared_type, mime",
    [
        ("document", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        # A client that classifies nothing and sends a generic type: the
        # backend's own reading of the file name must accept it.
        ("", "application/octet-stream"),
    ],
)
def test_xlsx_attachment_is_sandboxed_with_every_sheet_extracted(declared_type, mime):
    pytest.importorskip("openpyxl")
    att = {
        "file_type": declared_type,
        "mime_type": mime,
        "file_name": "budget.xlsx",
        "data_url": _data_url(_xlsx_bytes(), mime),
    }

    message, image_attachments, records, error = _sandbox_attachments("sum the costs", [att])

    assert error is None
    assert image_attachments == []
    assert len(records) == 1
    record = records[0]
    assert Path(record.sandbox_path).read_bytes()[:2] == b"PK"  # the workbook itself
    text = Path(record.extracted_text_path).read_text(encoding="utf-8")
    assert "--- Sheet: Budget ---" in text and "rent,1200" in text
    assert "--- Sheet: Notes ---" in text and "second sheet marker" in text
    # The agent is told where both the workbook and its text are.
    assert record.sandbox_path in message and record.extracted_text_path in message
    assert message.rstrip().endswith("sum the costs")


def test_docx_attachment_is_sandboxed_with_paragraphs_and_tables_extracted():
    pytest.importorskip("docx")
    att = {
        "file_type": "",
        "mime_type": "",
        "file_name": "summary.docx",
        "data_url": _data_url(_docx_bytes(), "application/octet-stream"),
    }

    message, _images, records, error = _sandbox_attachments("review this", [att])

    assert error is None
    assert len(records) == 1
    text = Path(records[0].extracted_text_path).read_text(encoding="utf-8")
    assert "Quarterly summary paragraph" in text
    assert "north | 42" in text
    assert records[0].extracted_text_path in message


def test_unreadable_office_formats_are_refused_with_the_supported_list():
    att = {
        "file_type": "",
        "mime_type": "application/vnd.ms-excel",
        "file_name": "old.xls",
        "data_url": _data_url(b"\xd0\xcf\x11\xe0", "application/vnd.ms-excel"),
    }

    _message, _images, records, error = _sandbox_attachments("open it", [att])

    assert records == []
    assert error is not None and "old.xls" in error
    assert "DOCX, XLSX" in error


def _sandbox_thread_for(attachments):
    """Drive astream to its sandbox step; return (thread it ran on, loop thread, events)."""
    import asyncio
    import threading

    seen = {}

    def fake_sandbox(thread_id, user_id, message, atts, images):
        seen["thread"] = threading.current_thread()
        seen["args"] = (thread_id, user_id, message, atts, images)
        return message, [], [], "sandbox says no"

    receiver = SimpleNamespace(_sandbox_pending_attachments=fake_sandbox)

    async def drive():
        loop_thread = threading.current_thread()
        events = [
            event
            async for event in NymeriaAgent.astream(
                receiver, "hello", thread_id="thread-x", user_id="alice", attachments=attachments
            )
        ]
        return loop_thread, events

    loop_thread, events = asyncio.run(drive())
    return seen, loop_thread, events


def test_astream_sandboxes_a_document_off_the_event_loop():
    """Decoding, writing and extracting an upload is seconds of work for a
    large PDF or workbook. On the loop it stalled every request on the
    instance (32 s measured for a 6 MB workbook)."""
    attachment = {"file_type": "", "file_name": "a.xlsx", "mime_type": "", "data_url": "data:,"}

    seen, loop_thread, events = _sandbox_thread_for([attachment])

    assert seen["thread"] is not loop_thread
    assert seen["args"] == ("thread-x", "alice", "hello", [attachment], None)
    assert events == [{"type": "error", "content": "sandbox says no"}]


@pytest.mark.parametrize(
    "attachments",
    [
        None,
        [],
        [{"file_type": "image", "file_name": "shot.png", "mime_type": "image/png", "data_url": "data:,"}],
        [{"file_type": "", "file_name": "shot.jpg", "mime_type": "", "data_url": "data:,"}],
    ],
)
def test_astream_keeps_text_and_image_prompts_on_the_loop(attachments):
    """The hop to a thread is a suspension point before the thread lock is
    claimed. A prompt with nothing to extract must not get one: a later
    prompt could take the lock first, and a /stop sent in the gap would
    find no turn to stop."""
    seen, loop_thread, events = _sandbox_thread_for(attachments)

    assert seen["thread"] is loop_thread
    assert events == [{"type": "error", "content": "sandbox says no"}]
