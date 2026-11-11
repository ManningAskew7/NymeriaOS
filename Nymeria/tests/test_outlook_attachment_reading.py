"""Outlook PDF and image attachments read on the optional background model.

A PDF goes to the background model natively when it reads PDFs, and falls back
to the PDF's text layer (with a note naming why and the fix) when background is
unset, cannot read PDFs, or the call fails. An image is transcribed by a
vision-capable background model, else skipped with a note. No Google key is
involved anywhere.
"""

from __future__ import annotations

import base64
import io
from typing import Any

import pytest
from nymeria.config.settings import Settings
from nymeria.tools import outlook_attachments as oa

BACKGROUND = "claude-haiku-4-5-20251001"


def _settings(**kwargs: Any) -> Settings:
    kwargs.setdefault("llm_provider", "anthropic")
    kwargs.setdefault("llm_model", "claude-main")
    kwargs.setdefault("llm_base_url", None)
    kwargs.setdefault("llm_background_model", None)
    kwargs.setdefault("llm_background_base_url", None)
    kwargs.setdefault("anthropic_api_key", "sk-test")
    return Settings(_env_file=None, **kwargs)


def _use_settings(monkeypatch, settings: Settings) -> None:
    import nymeria.config as config_pkg

    monkeypatch.setattr(config_pkg, "get_settings", lambda: settings)


def _text_pdf(*lines: str) -> bytes:
    """A one-page PDF whose text layer holds ``lines`` (pypdf reads it back).

    Latin-1 text maps through WinAnsiEncoding, so a line of glyph soup
    extracts as exactly that soup: the shape a font-garbled layer arrives in.
    """
    ops = " ".join(f"({line}) Tj 0 -20 Td" for line in lines)
    stream = f"BT /F1 12 Tf 20 120 Td {ops} ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out = io.BytesIO(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


def _scanned_pdf() -> bytes:
    """A PDF with a page and no text layer, the shape a scan arrives in."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=300, height=144)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _png(width: int = 40, height: int = 20) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _att(name: str, mime: str, data: bytes) -> dict:
    return {"name": name, "mime_type": mime, "data_b64": base64.b64encode(data).decode(), "size": len(data)}


class _Recorder:
    """Fake ``create_llm``: records each config and the messages it was sent."""

    def __init__(self, reply: Any = "TRANSCRIPT", *, metadata: dict | None = None, raises: Exception | None = None):
        self.reply = reply
        self.metadata = metadata or {}
        self.raises = raises
        self.configs: list[Any] = []
        self.messages: list[Any] = []

    def __call__(self, config):
        self.configs.append(config)
        recorder = self

        class _LLM:
            def invoke(self, messages, config=None):
                recorder.messages.append(messages)
                if recorder.raises is not None:
                    raise recorder.raises

                class _Result:
                    content = recorder.reply
                    response_metadata = recorder.metadata

                return _Result()

        return _LLM()


@pytest.fixture
def llm(monkeypatch):
    from nymeria.vendor.react_agent import providers

    recorder = _Recorder()
    monkeypatch.setattr(providers, "create_llm", recorder)
    return recorder


def _content_blocks(recorder: _Recorder) -> list[dict]:
    assert len(recorder.messages) == 1
    human = recorder.messages[0][-1]
    assert isinstance(human.content, list)
    return human.content


# --- PDFs ---------------------------------------------------------------------


def test_pdf_goes_natively_to_a_document_capable_background(monkeypatch, llm):
    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    pdf = _text_pdf("PART-123 qty 4")

    out = oa._extract_attachment(_att("quote.pdf", "application/pdf", pdf))

    assert out == f"[Transcribed by {BACKGROUND}]\n\nTRANSCRIPT"
    file_block, prompt_block = _content_blocks(llm)
    assert file_block == {
        "type": "file",
        "base64": base64.b64encode(pdf).decode(),
        "mime_type": "application/pdf",
        "filename": "quote.pdf",
    }
    assert "Extract ALL text content" in prompt_block["text"]
    config = llm.configs[0]
    assert (config.provider, config.model) == ("anthropic", BACKGROUND)
    # Sized for a whole transcript, not extraction's 1500-token answer.
    assert config.max_tokens is None
    assert config.request_timeout == oa.TRANSCRIPTION_REQUEST_TIMEOUT


def test_a_cut_transcript_is_flagged(monkeypatch, llm):
    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    llm.metadata = {"stop_reason": "max_tokens"}

    out = oa._extract_attachment(_att("long.pdf", "application/pdf", _text_pdf("x")))

    assert out.startswith(f"[Transcribed by {BACKGROUND}; the transcript hit the model's output limit")


def test_pdf_without_a_background_reads_the_text_layer_and_names_the_fix(monkeypatch, llm):
    _use_settings(monkeypatch, _settings())

    out = oa._extract_attachment(_att("quote.pdf", "application/octet-stream", _text_pdf("PART-123 qty 4")))

    assert llm.configs == []  # no model call at all
    note, body = out.split("\n\n", 1)
    assert note.startswith("[Info]: No background model is set, so this was read from the PDF's text layer")
    assert "may be garbled" in note and "/background set" in note
    assert "--- Page 1 ---" in body and "PART-123 qty 4" in body


def test_pdf_on_a_background_that_cannot_read_pdfs_uses_the_text_layer(monkeypatch, llm):
    import nymeria.config.model_capabilities as caps

    _use_settings(monkeypatch, _settings(llm_background_model="openai:text-only-model"))
    monkeypatch.setattr(caps, "supports_documents", lambda model: False)

    out = oa._extract_attachment(_att("quote.pdf", "application/pdf", _text_pdf("PART-123")))

    assert llm.configs == []
    assert out.startswith("[Info]: The background model (text-only-model) does not read PDFs")
    assert "/background set" in out and "PART-123" in out


@pytest.mark.parametrize(
    "recorder",
    [_Recorder(raises=RuntimeError("400 file blocks unsupported")), _Recorder(reply="")],
    ids=["call-fails", "empty-answer"],
)
def test_a_failed_native_read_falls_back_to_the_text_layer(monkeypatch, recorder):
    from nymeria.vendor.react_agent import providers

    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    monkeypatch.setattr(providers, "create_llm", recorder)

    out = oa._extract_attachment(_att("quote.pdf", "application/pdf", _text_pdf("PART-123")))

    assert len(recorder.configs) == 1  # one attempt, never retried on main
    assert out.startswith(f"[Info]: The background model ({BACKGROUND}) could not read this PDF (")
    assert "text layer" in out and "PART-123" in out


def test_a_scanned_pdf_without_a_capable_background_says_it_needs_one(monkeypatch, llm):
    _use_settings(monkeypatch, _settings())

    out = oa._extract_attachment(_att("scan.pdf", "application/pdf", _scanned_pdf()))

    assert llm.configs == []
    assert out.startswith("[Warning]: 'scan.pdf' has no text layer (it looks scanned)")
    assert "needs a background model that reads PDFs" in out and "/background set" in out


def test_a_scanned_pdf_after_a_failed_native_read_is_an_error(monkeypatch):
    from nymeria.vendor.react_agent import providers

    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    monkeypatch.setattr(providers, "create_llm", _Recorder(raises=RuntimeError("boom")))

    out = oa._extract_attachment(_att("scan.pdf", "application/pdf", _scanned_pdf()))

    assert out.startswith("[Error]: 'scan.pdf' has no text layer (it looks scanned), and the background model")
    assert "choose a background model that works with `/background set" in out


# Glyph soup as a font-garbled customer PO extracted (harness report 2026-11-03).
_SOUP = "ô õ ö ÷ ø ÷ ù ú ûü ý þ õ ø ÿ ú - O B 3 ÷"


def _two_page_pdf(first: bytes, second: bytes) -> bytes:
    from pypdf import PdfReader, PdfWriter

    writer = PdfWriter()
    for raw in (first, second):
        writer.add_page(PdfReader(io.BytesIO(raw)).pages[0])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def test_a_font_garbled_pdf_without_a_capable_background_is_called_unreadable(monkeypatch, llm):
    _use_settings(monkeypatch, _settings())

    out = oa._extract_attachment(_att("po.pdf", "application/pdf", _text_pdf(_SOUP, _SOUP, _SOUP)))

    assert out.startswith("[Warning]: 'po.pdf' has a text layer, but its fonts map glyphs to the wrong characters")
    assert "needs a background model that reads PDFs" in out and "/background set" in out
    assert "save_to" in out
    assert "ô õ ö" not in out  # the soup is never passed off as content


def test_a_font_garbled_pdf_after_a_failed_native_read_names_the_model_failure(monkeypatch):
    from nymeria.vendor.react_agent import providers

    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    monkeypatch.setattr(providers, "create_llm", _Recorder(raises=RuntimeError("model id not registered")))

    out = oa._extract_attachment(_att("po.pdf", "application/pdf", _text_pdf(_SOUP, _SOUP, _SOUP)))

    assert out.startswith("[Error]: 'po.pdf' has a text layer, but its fonts map glyphs")
    assert f"the background model ({BACKGROUND}) could not read this PDF" in out
    # The reporter's case: a model is set but not serving, so name the fix.
    assert "choose a background model that works with `/background set" in out
    assert "save_to" in out
    assert "ô õ ö" not in out


def test_a_pdf_with_one_garbled_page_keeps_the_readable_page_and_names_the_other(monkeypatch, llm):
    from nymeria.core.attachment_sandbox import GARBLED_PAGE_NOTE

    _use_settings(monkeypatch, _settings())
    pdf = _two_page_pdf(_text_pdf("PART-123 qty 4"), _text_pdf(_SOUP, _SOUP, _SOUP))

    out = oa._extract_attachment(_att("po.pdf", "application/pdf", pdf))

    note, body = out.split("\n\n", 1)
    assert note.startswith("[Info]: No background model is set")
    assert "Page(s) 2 have an unreadable text layer" in note
    assert "PART-123 qty 4" in body
    assert f"--- Page 2 ---\n{GARBLED_PAGE_NOTE}" in body
    assert "ô õ ö" not in out


def test_fetch_url_pdf_marks_a_garbled_page_instead_of_returning_the_soup():
    from nymeria.core.attachment_sandbox import GARBLED_PAGE_NOTE
    from nymeria.tools import web_fetch

    pdf = _two_page_pdf(_text_pdf("PART-123 qty 4"), _text_pdf(_SOUP, _SOUP, _SOUP))

    out = web_fetch._extract_pdf(pdf)

    assert out.startswith("--- Page 1 ---\nPART-123 qty 4")
    assert f"--- Page 2 ---\n{GARBLED_PAGE_NOTE}" in out
    assert "ô õ ö" not in out


# --- images -------------------------------------------------------------------


def test_image_is_transcribed_by_a_vision_capable_background(monkeypatch, llm):
    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    png = _png()

    out = oa._extract_attachment(_att("label.png", "image/png", png))

    assert out == f"[Transcribed by {BACKGROUND}]\n\nTRANSCRIPT"
    image_block, prompt_block = _content_blocks(llm)
    assert image_block["type"] == "image" and image_block["mime_type"] == "image/png"
    assert base64.b64decode(image_block["base64"]) == png  # in budget: sent as-is
    assert "Transcribe ALL text in this image" in prompt_block["text"]


def test_an_unsupported_image_format_is_converted_before_sending(monkeypatch, llm):
    from PIL import Image

    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    buf = io.BytesIO()
    Image.new("RGB", (30, 30), (0, 90, 200)).save(buf, format="BMP")

    out = oa._extract_attachment(_att("scan.bmp", "application/octet-stream", buf.getvalue()))

    assert out.startswith(f"[Transcribed by {BACKGROUND}]")
    image_block, _ = _content_blocks(llm)
    assert image_block["mime_type"] in {"image/png", "image/jpeg"}
    assert Image.open(io.BytesIO(base64.b64decode(image_block["base64"]))).size == (30, 30)


def test_image_without_a_background_is_skipped_with_the_fix(monkeypatch, llm):
    _use_settings(monkeypatch, _settings())

    out = oa._extract_attachment(_att("photo.jpg", "image/jpeg", _png()))

    assert llm.configs == []
    assert out.startswith("[Skipped]: 'photo.jpg' is an image, and no background model is set.")
    assert "/background set" in out and "save_to" in out


def test_image_on_a_background_without_vision_is_skipped(monkeypatch, llm):
    import nymeria.config.model_capabilities as caps

    _use_settings(monkeypatch, _settings(llm_background_model="openai:text-only-model"))
    monkeypatch.setattr(caps, "supports_vision", lambda model: False)

    out = oa._extract_attachment(_att("photo.png", "image/png", _png()))

    assert llm.configs == []
    assert "the background model (text-only-model) does not read images" in out


def test_a_failed_image_read_is_an_error_naming_the_model(monkeypatch):
    from nymeria.vendor.react_agent import providers

    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    monkeypatch.setattr(providers, "create_llm", _Recorder(raises=RuntimeError("boom")))

    out = oa._extract_attachment(_att("photo.png", "image/png", _png()))

    assert out.startswith(f"[Error]: The background model ({BACKGROUND}) could not read image 'photo.png'")
    assert "save_to" in out


# --- other types never touch the model ----------------------------------------


def test_text_and_spreadsheet_types_never_call_the_background(monkeypatch, llm):
    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))

    assert oa._extract_attachment(_att("parts.csv", "text/csv", b"a,b\n1,2\n")) == "a,b\n1,2\n"
    assert llm.configs == []


# --- the call's time budget ---------------------------------------------------


def test_a_failed_native_read_is_not_retried(monkeypatch):
    """A 500 is retryable elsewhere; here the text layer is the faster way on."""
    from nymeria.vendor.react_agent import providers

    class _ServerError(Exception):
        status_code = 500

    invokes: list[int] = []

    class _LLM:
        def invoke(self, messages, config=None):
            invokes.append(1)
            raise _ServerError("Error code: 500 upstream hiccup")

    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    monkeypatch.setattr(providers, "create_llm", lambda config: _LLM())

    out = oa._extract_attachment(_att("quote.pdf", "application/pdf", _text_pdf("PART-123")))

    assert invokes == [1]
    assert "PART-123" in out


def test_out_of_time_reads_take_the_no_model_path(monkeypatch, llm):
    import time

    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))
    spent = time.monotonic() + 5  # less than the minimum left

    pdf = oa._extract_attachment(_att("q.pdf", "application/pdf", _text_pdf("PART-123")), spent)
    image = oa._extract_attachment(_att("p.png", "image/png", _png()), spent)

    assert llm.configs == []
    assert pdf.startswith("[Info]: This call has no time left to read it with the background model")
    assert "skip=" in pdf and "PART-123" in pdf
    assert image.startswith("[Skipped]: 'p.png' is an image. This call has no time left")


def test_a_read_never_outlives_the_calls_budget(monkeypatch, llm):
    import time

    _use_settings(monkeypatch, _settings(llm_background_model=BACKGROUND))

    oa._extract_attachment(_att("q.pdf", "application/pdf", _text_pdf("x")), time.monotonic() + 60)

    assert 1 <= llm.configs[0].request_timeout <= 60


def test_the_deadline_follows_the_tool_timeout(monkeypatch):
    import time

    _use_settings(monkeypatch, _settings(tool_timeout=120))
    left = oa.transcription_deadline() - time.monotonic()
    assert 85 <= left <= 90  # 120 minus the margin
